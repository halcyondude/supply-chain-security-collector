"""End-to-end snapshot steps against a fake BOMHort (httpx.MockTransport)."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import httpx
import pytest

from sbom_corpus import http, snapshot
from sbom_corpus.config import BOMHORT_API, HttpSettings

FAST: HttpSettings = HttpSettings(max_requests_per_s=1000.0, max_concurrency=3, max_retries=0)
IDS: list[str] = [f"00000000-0000-5000-8000-{i:012d}" for i in range(7)]
FAIL_ID: str = IDS[-1]


def _row(i: int, sid: str) -> dict:
    return {
        "sbom_id": sid, "project": f"proj-{i % 3}", "document_name": f"o/r{i} v1.{i}",
        "document_version": f"1.{i}", "spdx_version": "SPDX-2.3", "package_count": i, "vuln_count": 0,
        "ingested_at": "2026-12-01T00:00:00Z", "source_repo": f"https://github.com/o/r{i % 3}",
        "source_ref": f"v1.{i}", "source_file": f"s3://cncf-project-sboms/proj-{i % 3}/1.{i}/x_spdx.json",
    }


def _doc(sid: str) -> bytes:
    return json.dumps({"spdxVersion": "SPDX-2.3", "name": sid, "packages": [{"SPDXID": "p"}] * 50}).encode()


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix(httpx.URL(BOMHORT_API).path)
    page = int(request.url.params.get("page", "1"))
    size = int(request.url.params.get("page_size", "50"))
    if path == "/sboms":
        rows = [_row(i, s) for i, s in enumerate(IDS)][(page - 1) * size: page * size]
        return httpx.Response(200, json={"data": rows, "total": len(IDS), "page": page, "page_size": size})
    if path == "/projects":
        rows = [{"project_name": f"proj-{i}", "sbom_count": 1, "tags": ["t"]} for i in range(3)]
        return httpx.Response(200, json={"data": rows if page == 1 else [], "total": 3})
    sid = path.split("/")[2]
    if sid == FAIL_ID:
        return httpx.Response(404, text="gone")
    return httpx.Response(200, content=_doc(sid), headers={"content-disposition": f'attachment; filename="{sid}.json"'})


@pytest.fixture(autouse=True)
def fake_bomhort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http, "_base_transport", lambda: httpx.MockTransport(_handler))
    monkeypatch.setattr(snapshot, "PAGE_SIZE", 3)  # force pagination
    monkeypatch.setattr(snapshot, "POLITE", FAST)


def test_snapshot_round_trip(tmp_path: Path) -> None:
    snapshot.list_corpus(tmp_path)
    assert snapshot.download(tmp_path, settings=FAST) == len(IDS) - 1
    failed = [json.loads(x)["sbom_id"] for x in (tmp_path / snapshot.FAILED_LOG).read_text().splitlines()]
    assert failed == [FAIL_ID]

    # Idempotent: a second run fetches nothing new except the retried failure.
    assert snapshot.download(tmp_path, settings=FAST) == 0

    snapshot.manifest(tmp_path)
    meta = json.loads((tmp_path / snapshot.SNAPSHOT_JSON).read_text())
    assert meta["sboms_listed"] == len(IDS)
    assert meta["sboms_downloaded"] == len(IDS) - 1
    assert meta["projects"] == 3
    assert snapshot.verify(tmp_path) == 0
    assert len((tmp_path / snapshot.SHA256SUMS).read_text().splitlines()) == len(IDS) - 1

    out = snapshot.pack(tmp_path, max_bytes=2_500)
    shards = sorted(out.glob("*-objects-*.tar"))
    assert len(shards) > 1
    members: list[str] = []
    for shard in shards:
        with tarfile.open(shard) as t:
            members += t.getnames()
    assert len(members) == len(set(members)) == len(IDS) - 1


def test_resume_recovers_unlogged_file(tmp_path: Path) -> None:
    snapshot.list_corpus(tmp_path)
    snapshot.download(tmp_path, limit=2, settings=FAST)
    logf = tmp_path / snapshot.DOWNLOAD_LOG
    first, second = logf.read_text().splitlines()
    logf.write_text(first + "\n")  # simulate a crash after rename, before the log append
    snapshot.download(tmp_path, limit=1, settings=FAST)
    recs = [json.loads(line) for line in logf.read_text().splitlines()]
    assert recs[-1]["sbom_id"] == json.loads(second)["sbom_id"]
    assert recs[-1]["recovered"] is True
    assert recs[-1]["sha256"] == json.loads(second)["sha256"]


def test_verify_detects_corruption(tmp_path: Path) -> None:
    snapshot.list_corpus(tmp_path)
    snapshot.download(tmp_path, limit=1, settings=FAST)
    snapshot.manifest(tmp_path)
    obj = next((tmp_path / snapshot.OBJECTS_DIR).rglob(f"*{snapshot.OBJECT_SUFFIX}"))
    obj.unlink()
    assert snapshot.verify(tmp_path) == 1
