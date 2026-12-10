"""Full, resumable snapshot of BOMHort's SBOM corpus.

Three steps, each safe to re-run:

1. ``list``      page through ``/sboms`` and ``/projects`` into ``listing.parquet`` / ``projects.parquet``.
2. ``download``  stream every listed SBOM to ``objects/<project>/<sbom_id>.spdx.json.zst``.
                 Each finished file appends one line to ``downloads.jsonl`` (sha256 of the raw
                 document, sizes, time). Re-runs skip ids already logged with a file on disk.
3. ``manifest``  join listing and download log into ``manifest.parquet`` (+ ``SHA256SUMS``).
   ``verify``    re-hash every object against the manifest.
   ``pack``      split objects into tar shards under a size cap for release upload.

Nothing holds the corpus in memory: documents stream through a hash and a zstd
compressor, and every table is built by DuckDB from files on disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx
import zstandard

from . import http, telemetry
from .config import BOMHORT_API, HttpSettings

log = logging.getLogger(__name__)

PAGE_SIZE: int = 500  # server-side maximum for /sboms
POLITE: HttpSettings = HttpSettings(max_requests_per_s=4.0, max_concurrency=4)
ZSTD_LEVEL: int = 10
CHUNK_BYTES: int = 1 << 20
OBJECT_SUFFIX: str = ".spdx.json.zst"
SHARD_MAX_BYTES: int = 1_900_000_000  # GitHub release assets must be < 2 GiB
LIST_ATTEMPTS: int = 3

LISTING_JSONL: str = "listing.jsonl"
LISTING_PARQUET: str = "listing.parquet"
PROJECTS_PARQUET: str = "projects.parquet"
DOWNLOAD_LOG: str = "downloads.jsonl"
FAILED_LOG: str = "failed.jsonl"
MANIFEST_PARQUET: str = "manifest.parquet"
SHA256SUMS: str = "SHA256SUMS"
SNAPSHOT_JSON: str = "snapshot.json"
OBJECTS_DIR: str = "objects"
SHARDS_DIR: str = "shards"

_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def _con() -> duckdb.DuckDBPyConnection:
    """A fresh in-memory connection; every table here is read from and written to files."""
    return duckdb.connect()


def _q(sql: str) -> duckdb.DuckDBPyConnection:
    """Run sql on a fresh connection and return its cursor (fetchone / fetchmany / fetchall)."""
    return _con().execute(sql)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def download_url(sbom_id: str, api: str = BOMHORT_API) -> str:
    return f"{api}/sboms/{sbom_id}/download"


def object_path(root: Path, project: str | None, sbom_id: str) -> Path:
    """objects/<project>/<sbom_id>.spdx.json.zst; ids are UUIDs, so names never collide."""
    return root / OBJECTS_DIR / _SAFE.sub("_", project or "_unknown") / f"{_SAFE.sub('_', sbom_id)}{OBJECT_SUFFIX}"


# --------------------------------------------------------------------------- list


async def _list_once(c: httpx.AsyncClient, out: Path, api: str) -> tuple[int, int]:
    """Write every /sboms row to out; return (rows written, server total at start)."""
    n, page, total = 0, 1, 0
    with out.open("w") as f:
        while True:
            r = await c.get(f"{api}/sboms", params={"page": page, "page_size": PAGE_SIZE})
            r.raise_for_status()
            body = r.json()
            total = total or int(body.get("total", 0))
            rows = body.get("data") or []
            for row in rows:
                f.write(json.dumps(row) + "\n")
            n += len(rows)
            if not rows or page * PAGE_SIZE >= int(body.get("total", 0)):
                return n, total
            page += 1


async def _list_projects(c: httpx.AsyncClient, out: Path, api: str) -> int:
    n, page = 0, 1
    with out.open("w") as f:
        while True:
            r = await c.get(f"{api}/projects", params={"page": page, "page_size": PAGE_SIZE})
            r.raise_for_status()
            body = r.json()
            rows = body.get("data") or []
            for row in rows:
                f.write(json.dumps(row) + "\n")
            n += len(rows)
            if not rows or page * PAGE_SIZE >= int(body.get("total", 0)):
                return n
            page += 1


def list_corpus(data_dir: Path, api: str = BOMHORT_API) -> Path:
    """List the corpus. Pages can shift while BOMHort ingests, so re-list until ids == total."""
    data_dir.mkdir(parents=True, exist_ok=True)
    raw = data_dir / LISTING_JSONL
    proj = data_dir / "projects.jsonl"
    listed_at = _now()

    async def _run() -> tuple[int, int, int]:
        async with http.client(POLITE) as c:
            np = await _list_projects(c, proj, api)
            for attempt in range(1, LIST_ATTEMPTS + 1):
                n, total = await _list_once(c, raw, api)
                distinct = _q(
                    f"SELECT count(DISTINCT sbom_id) FROM read_json('{raw}', format='newline_delimited')"
                ).fetchone()[0]
                log.info("listing attempt %d: %d rows, %d distinct, server total %d", attempt, n, distinct, total)
                if distinct >= total:
                    return distinct, total, np
            log.warning("listing never matched total; keeping %d of %d", distinct, total)
            return distinct, total, np

    with telemetry.tracer(__name__).start_as_current_span("snapshot.list") as span:
        distinct, total, np = asyncio.run(_run())
        span.set_attribute("sboms", distinct)
        span.set_attribute("server_total", total)
    out = data_dir / LISTING_PARQUET
    _q(
        f"""COPY (
              SELECT * EXCLUDE (rn) REPLACE (sbom_id::VARCHAR AS sbom_id) FROM (
                SELECT *, row_number() OVER (PARTITION BY sbom_id ORDER BY ingested_at DESC) rn,
                       regexp_extract(source_file, '^s3://([^/]+)/', 1) AS bucket,
                       regexp_extract(source_file, '^s3://[^/]+/(.*)$', 1) AS object_key,
                       regexp_extract(source_repo, 'github\\.com/([^/]+)/([^/]+?)(?:\\.git)?/?$', 1) AS owner,
                       regexp_extract(source_repo, 'github\\.com/([^/]+)/([^/]+?)(?:\\.git)?/?$', 2) AS repo,
                       TIMESTAMPTZ '{listed_at}' AS listed_at
                FROM read_json('{raw}', format='newline_delimited')
              ) WHERE rn = 1 ORDER BY project, sbom_id)
            TO '{out}' (FORMAT parquet, COMPRESSION zstd)"""
    )
    _q(
        f"""COPY (SELECT *, TIMESTAMPTZ '{listed_at}' AS listed_at
                  FROM read_json('{proj}', format='newline_delimited') ORDER BY project_name)
            TO '{data_dir / PROJECTS_PARQUET}' (FORMAT parquet, COMPRESSION zstd)"""
    )
    log.info("listed %d SBOMs (server total %d) over %d projects -> %s", distinct, total, np, out)
    return out


# ----------------------------------------------------------------------- download


@dataclass(frozen=True)
class Pick:
    sbom_id: str
    project: str | None


def _done_ids(data_dir: Path) -> set[str]:
    """Ids whose download is logged and whose file still exists (resume point)."""
    logf = data_dir / DOWNLOAD_LOG
    if not logf.exists() or logf.stat().st_size == 0:
        return set()
    rows = _q(
        f"SELECT DISTINCT sbom_id, path FROM read_json('{logf}', format='newline_delimited', "
        "columns={'sbom_id': 'VARCHAR', 'path': 'VARCHAR'})"
    ).fetchall()
    return {sid for sid, p in rows if (data_dir / p).exists()}


def _todo(data_dir: Path, limit: int | None) -> Iterator[Pick]:
    done = _done_ids(data_dir)
    rel = _q(
        f"SELECT sbom_id, project FROM read_parquet('{data_dir / LISTING_PARQUET}') ORDER BY project, sbom_id"
    )
    n = 0
    while batch := rel.fetchmany(10_000):
        for sid, project in batch:
            if sid in done:
                continue
            if limit is not None and n >= limit:
                return
            n += 1
            yield Pick(sid, project)


def _hash_file(path: Path) -> tuple[str, int]:
    """sha256 and size of the decompressed document inside a .zst object."""
    h, size = hashlib.sha256(), 0
    with path.open("rb") as f, zstandard.ZstdDecompressor().stream_reader(f) as r:
        while chunk := r.read(CHUNK_BYTES):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


async def _fetch_one(c: httpx.AsyncClient, data_dir: Path, pick: Pick, api: str) -> dict:
    dest = object_path(data_dir, pick.project, pick.sbom_id)
    rel = dest.relative_to(data_dir).as_posix()
    url = download_url(pick.sbom_id, api)
    if dest.exists() and dest.stat().st_size > 0:
        # File finished but the log line was lost (crash between rename and append).
        sha, size = await asyncio.to_thread(_hash_file, dest)
        return {"sbom_id": pick.sbom_id, "path": rel, "source_url": url, "sha256": sha, "bytes": size,
                "stored_bytes": dest.stat().st_size, "http_status": None, "filename": None,
                "downloaded_at": datetime.fromtimestamp(dest.stat().st_mtime, UTC).isoformat(timespec="seconds"),
                "recovered": True}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    h, size = hashlib.sha256(), 0
    cctx = zstandard.ZstdCompressor(level=ZSTD_LEVEL, write_checksum=True)
    async with c.stream("GET", url) as r:
        if r.status_code != 200:
            return {"sbom_id": pick.sbom_id, "source_url": url, "http_status": r.status_code, "error": f"HTTP {r.status_code}"}
        filename = None
        if m := re.search(r'filename="?([^";]+)"?', r.headers.get("content-disposition", "")):
            filename = m.group(1)
        with tmp.open("wb") as f, cctx.stream_writer(f, closefd=False) as z:
            async for chunk in r.aiter_bytes(CHUNK_BYTES):
                h.update(chunk)
                size += len(chunk)
                z.write(chunk)
    if size == 0:
        tmp.unlink(missing_ok=True)
        return {"sbom_id": pick.sbom_id, "source_url": url, "http_status": 200, "error": "empty body"}
    tmp.replace(dest)
    return {"sbom_id": pick.sbom_id, "path": rel, "source_url": url, "sha256": h.hexdigest(), "bytes": size,
            "stored_bytes": dest.stat().st_size, "http_status": 200, "filename": filename,
            "downloaded_at": _now(), "recovered": False}


def download(data_dir: Path, limit: int | None = None, api: str = BOMHORT_API,
             settings: HttpSettings = POLITE) -> int:
    """Download every listed SBOM not yet logged. Returns the number fetched this run."""
    if not (data_dir / LISTING_PARQUET).exists():
        raise FileNotFoundError(f"{data_dir / LISTING_PARQUET} missing; run 'snapshot list' first")
    m = telemetry.meter(__name__)
    ok_ctr, fail_ctr = m.create_counter("snapshot.downloads"), m.create_counter("snapshot.failures")

    async def _run() -> tuple[int, int]:
        ok = failed = 0
        q: asyncio.Queue[Pick | None] = asyncio.Queue(maxsize=settings.max_concurrency * 4)
        with (data_dir / DOWNLOAD_LOG).open("a") as good, (data_dir / FAILED_LOG).open("a") as bad:
            async with http.client(settings) as c:

                async def worker() -> None:
                    nonlocal ok, failed
                    while (p := await q.get()) is not None:
                        try:
                            rec = await _fetch_one(c, data_dir, p, api)
                        except (httpx.HTTPError, zstandard.ZstdError, OSError) as exc:
                            rec = {"sbom_id": p.sbom_id, "source_url": download_url(p.sbom_id, api), "error": repr(exc)}
                        if "error" in rec:
                            rec["at"] = _now()
                            bad.write(json.dumps(rec) + "\n")
                            bad.flush()
                            failed += 1
                            fail_ctr.add(1)
                            log.warning("failed %s: %s", p.sbom_id, rec["error"])
                        else:
                            good.write(json.dumps(rec) + "\n")
                            good.flush()
                            ok += 1
                            ok_ctr.add(1)
                            if ok % 250 == 0:
                                log.info("downloaded %d (failed %d)", ok, failed)

                workers = [asyncio.create_task(worker()) for _ in range(settings.max_concurrency)]
                for p in _todo(data_dir, limit):
                    await q.put(p)
                for _ in workers:
                    await q.put(None)
                await asyncio.gather(*workers)
        return ok, failed

    with telemetry.tracer(__name__).start_as_current_span("snapshot.download") as span:
        ok, failed = asyncio.run(_run())
        span.set_attribute("downloaded", ok)
        span.set_attribute("failed", failed)
    log.info("downloaded %d this run, %d failed (see %s)", ok, failed, FAILED_LOG)
    return ok


# ----------------------------------------------------------------------- manifest

_MANIFEST_SQL: str = """
COPY (
  WITH dl AS (
    SELECT * EXCLUDE (rn) FROM (
      SELECT *, row_number() OVER (PARTITION BY sbom_id ORDER BY downloaded_at DESC) rn
      FROM read_json('{log}', format='newline_delimited', columns={{
        'sbom_id': 'VARCHAR', 'path': 'VARCHAR', 'source_url': 'VARCHAR', 'sha256': 'VARCHAR',
        'bytes': 'BIGINT', 'stored_bytes': 'BIGINT', 'http_status': 'INTEGER', 'filename': 'VARCHAR',
        'downloaded_at': 'TIMESTAMPTZ', 'recovered': 'BOOLEAN'}})
    ) WHERE rn = 1
  )
  SELECT l.sbom_id, l.project, l.owner, l.repo, l.source_repo, l.source_ref,
         l.document_name, l.document_version AS version, l.spdx_version,
         l.package_count, l.vuln_count, l.ingested_at, l.listed_at, dl.downloaded_at,
         dl.sha256, dl.bytes, dl.stored_bytes, dl.path, dl.filename,
         dl.source_url, l.source_file, l.bucket, l.object_key
  FROM read_parquet('{listing}') l JOIN dl USING (sbom_id)
  ORDER BY l.project, l.sbom_id
) TO '{out}' (FORMAT parquet, COMPRESSION zstd)
"""


def manifest(data_dir: Path, api: str = BOMHORT_API) -> Path:
    """Write manifest.parquet, SHA256SUMS and snapshot.json; report anything missing."""
    out = data_dir / MANIFEST_PARQUET
    _q(_MANIFEST_SQL.format(log=data_dir / DOWNLOAD_LOG, listing=data_dir / LISTING_PARQUET, out=out))
    con = _con()
    n, raw, stored, projects, repos = con.execute(
        f"SELECT count(*), sum(bytes), sum(stored_bytes), count(DISTINCT project), "
        f"count(DISTINCT source_repo) FROM read_parquet('{out}')").fetchone()
    listed = con.execute(f"SELECT count(*) FROM read_parquet('{data_dir / LISTING_PARQUET}')").fetchone()[0]
    first, last = con.execute(f"SELECT min(downloaded_at)::VARCHAR, max(downloaded_at)::VARCHAR FROM read_parquet('{out}')").fetchone()
    listed_at = con.execute(f"SELECT max(listed_at)::VARCHAR FROM read_parquet('{data_dir / LISTING_PARQUET}')").fetchone()[0]
    with (data_dir / SHA256SUMS).open("w") as f:
        rel = con.execute(f"SELECT sha256, path FROM read_parquet('{out}') ORDER BY path")
        while batch := rel.fetchmany(10_000):
            f.writelines(f"{sha}  {p}\n" for sha, p in batch)
    meta = {
        "source": api, "listed_at": listed_at, "downloads_first": first, "downloads_last": last,
        "sboms_listed": listed, "sboms_downloaded": n, "missing": listed - n,
        "projects": projects, "source_repos": repos, "raw_bytes": raw, "stored_bytes": stored,
        "object_layout": f"{OBJECTS_DIR}/<project>/<sbom_id>{OBJECT_SUFFIX}",
        "sha256_of": "decompressed SPDX JSON as served by /sboms/{id}/download",
    }
    (data_dir / SNAPSHOT_JSON).write_text(json.dumps(meta, indent=2) + "\n")
    log.info("manifest: %d of %d listed SBOMs, %.2f GB raw, %.2f GB stored", n, listed, (raw or 0) / 1e9, (stored or 0) / 1e9)
    return out


def verify(data_dir: Path) -> int:
    """Re-hash every object against manifest.parquet; return the number of mismatches."""
    bad = 0
    rel = _q(f"SELECT path, sha256, bytes FROM read_parquet('{data_dir / MANIFEST_PARQUET}')")
    while batch := rel.fetchmany(1_000):
        for p, sha, size in batch:
            path = data_dir / p
            if not path.exists():
                log.error("missing %s", p)
                bad += 1
                continue
            got, n = _hash_file(path)
            if got != sha or n != size:
                log.error("mismatch %s", p)
                bad += 1
    log.info("verify: %d problems", bad)
    return bad


# --------------------------------------------------------------------------- pack


def pack(data_dir: Path, out_dir: Path | None = None, max_bytes: int = SHARD_MAX_BYTES, prefix: str = "cncf-sbom-corpus") -> Path:
    """Tar objects/ into shards under max_bytes (objects are already zstd, so tar is uncompressed)."""
    out = out_dir or data_dir / SHARDS_DIR
    out.mkdir(parents=True, exist_ok=True)
    rel = _q(f"SELECT path, stored_bytes FROM read_parquet('{data_dir / MANIFEST_PARQUET}') ORDER BY path")
    shard, used, tf = 0, 0, None
    overhead = 1024  # tar header + padding per member, rounded up

    def _open(i: int) -> tarfile.TarFile:
        return tarfile.open(out / f"{prefix}-objects-{i:03d}.tar", "w", format=tarfile.PAX_FORMAT)

    while batch := rel.fetchmany(10_000):
        for p, size in batch:
            if tf is None or used + size + overhead > max_bytes:
                if tf is not None:
                    tf.close()
                shard += 1
                tf, used = _open(shard), 0
            tf.add(data_dir / p, arcname=p)
            used += size + overhead
    if tf is not None:
        tf.close()
    meta = [data_dir / n for n in (MANIFEST_PARQUET, LISTING_PARQUET, PROJECTS_PARQUET, SHA256SUMS, SNAPSHOT_JSON)]
    with tarfile.open(out / f"{prefix}-metadata.tar.gz", "w:gz") as t:
        for m in meta:
            if m.exists():
                t.add(m, arcname=m.name)
    log.info("packed %d object shards into %s", shard, out)
    return out

