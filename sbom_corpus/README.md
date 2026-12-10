# sbom_corpus: the cncf/sbom corpus in DuckDB and LadybugDB

Prototype for the [cncf/sbom pivot](../docs/background/cncf-sbom-pivot.md). It reads CNCF's own
from-source SBOMs ([cncf/sbom](https://github.com/cncf/sbom), served by [BOMHort](https://bomhort.cncf.io)),
normalizes them into DuckDB `base_sbom_*` tables, and builds a LadybugDB property graph with the
collector's release-asset and CI-tool signals as overlays.

```mermaid
flowchart LR
    B[(public OCI bucket<br/>frozen Mar–May 2026)] -->|inventory + fetch| M[objects/]
    H[BOMHort REST API<br/>live corpus] -->|bomhort| M
    X[release-attached SBOMs] -->|--extra| L
    M --> L[load: DuckDB<br/>base_sbom_*]
    Y[cncf/sbom repo lists] --> L
    C[(collector Parquet<br/>site/public/data)] -->|--collector-db| L
    L --> G[graph: LadybugDB<br/>graph.lbug]
    G --> Q[query: named Cypher]
```

## Run

```bash
uv sync                                    # or: pip install duckdb httpx pydantic pyyaml real-ladybug opentelemetry-sdk
python -m sbom_corpus inventory            # list both public buckets -> inventory.parquet (11k objects)
python -m sbom_corpus fetch                # newest SBOM per project from the public bucket (~0.7 GB)
python -m sbom_corpus bomhort              # newest SBOM per project from BOMHort (~0.6 GB, polite rate)
python -m sbom_corpus load --collector-db site/public/data   # DuckDB, ~2 min for ~460 SBOMs
python -m sbom_corpus graph                # LadybugDB, seconds
python -m sbom_corpus query list
python -m sbom_corpus query blast-radius --param package=pkg:golang/golang.org/x/net
```

Everything lands in `output/sbom-corpus/` (git-ignored). `--help` on every command lists its options.

## Design notes

- **Bounded memory.** Documents are read in batches of 25 with `read_json_objects`; DuckDB spills to
  `output/sbom-corpus/duckdb-tmp`. Downloads stream to disk. Corpus size only changes run time.
- **Generator-agnostic.** The loader handles every generator in the corpus (Waybill, mikebom,
  `sigs.k8s.io/bom`, syft and trivy imports). Owner/repo and tag come from the post-processed root purl
  when present, and fall back to older fields, then to the bucket key plus cncf/sbom's repo lists.
- **Identity.** `Release = owner/repo@version` (leading `v` dropped, so bucket folders join GitHub tags).
  `Package = purl without version`. `PackageVersion` is shared across releases, except unresolved
  versions (`v0.0.0-unknown`, `NOASSERTION`), which stay local to their release so they cannot bridge
  unrelated SBOMs.
- **Edges stay in their SBOM.** `DEPENDS_ON` carries the release that asserts it, and traversals filter on
  it, so a path never mixes two SBOMs. `INCLUDES` (release to package) answers presence questions even
  for flat SBOMs. `DEPENDS_ON_REPO` rolls everything up to a small repo-to-repo graph for views.
- **HTTP.** One `httpx` transport adds rate limiting, jittered retries and OpenTelemetry spans.
  BOMHort is a shared production service: the client stays at 4 requests/s.
- **Telemetry.** OpenTelemetry traces and metrics; OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set,
  console with `--verbose`.

## Full corpus snapshot

`snapshot` mirrors **every** SBOM BOMHort serves (23,612 on 2026-12-10), not just the newest per project.
It is resumable and idempotent: kill it, run it again, and it picks up where it stopped.

```mermaid
flowchart LR
    A[BOMHort /sboms<br/>/projects] -->|list| L[listing.parquet<br/>projects.parquet]
    L -->|download, 4 req/s| O[objects/&lt;project&gt;/&lt;sbom_id&gt;.json.zst]
    O --> D[downloads.jsonl<br/>append-only log]
    D -->|manifest| M[manifest.parquet<br/>SHA256SUMS<br/>snapshot.json]
    L --> M
    M -->|verify| V{re-hash}
    M -->|pack| S[shards/*.tar &lt; 2 GiB<br/>+ metadata.tar.gz]
```

```bash
python -m sbom_corpus snapshot all        # list -> download -> manifest, into output/sbom-corpus/snapshot/
python -m sbom_corpus snapshot download   # resume, or retry anything in failed.jsonl
python -m sbom_corpus snapshot verify     # re-hash every object against manifest.parquet
python -m sbom_corpus snapshot pack       # tar shards for a release; GitHub caps assets at 2 GiB
python -m sbom_corpus snapshot pack --shard-max-bytes 480000000   # for stores with a 500 MiB file cap
```

- **Objects** are the documents exactly as `/sboms/{id}/download` serves them, zstd-compressed (about 20x).
  Nearly all are SPDX 2.3; a few dozen are SPDX 2.2, SPDX 3.0.1 or CycloneDX (`manifest.spdx_version`).
  The loader keeps only SPDX 2.x.
  `sha256` and `bytes` in the manifest are of the decompressed document.
- **Resume.** A download streams to `*.part`, is renamed when complete, then logged to `downloads.jsonl`.
  An id is done when it is logged and its file exists; a file that exists but was never logged is re-hashed
  and logged, so a crash between rename and log costs nothing. Failures go to `failed.jsonl` and are retried
  on the next run.
- **Listing** is re-paged until the distinct id count matches the server's `total`, since BOMHort keeps
  ingesting during a crawl.
- **Manifest** (`manifest.parquet`): `sbom_id, project, owner, repo, source_repo, source_ref, version,
  document_name, spdx_version, package_count, vuln_count, ingested_at, listed_at, downloaded_at, sha256,
  bytes, stored_bytes, path, filename, source_url, source_file, bucket, object_key`.
- **Release.** [`sbom-snapshot.yml`](../.github/workflows/sbom-snapshot.yml) (manual dispatch) runs the
  whole crawl in Actions and publishes the shards as a `sbom-corpus-<date>` pre-release.

Load a snapshot without unpacking more than you need. DuckDB reads `.zst` directly:

```sql
-- the index
SELECT project, count(*) AS sboms, sum(package_count) AS packages
FROM 'snapshot/manifest.parquet' GROUP BY ALL ORDER BY sboms DESC;

-- one project's documents
SELECT json->>'name' AS name, json_array_length(json->'packages') AS packages
FROM read_json_objects('snapshot/objects/kubernetes/*.json.zst',
                       format='auto', maximum_object_size=268435456);
```

To normalize a snapshot into the `base_sbom_*` tables, pass its objects directory to the loader:
`python -m sbom_corpus load --extra snapshot/objects` (the loader reads `.json.zst` as well as
plain JSON).

## Tables

| DuckDB table | Grain |
|---|---|
| `base_sbom_documents` | one SBOM document (bucket key, generator, root purl, owner/repo, tag, quality annotations) |
| `base_sbom_packages` | one package in one document (purl, package key, licenses, checksum, scope, source repo) |
| `base_sbom_relationships` | one SPDX relationship, as written |
| `base_sbom_dependencies` | dependency relationships normalized to dependent to dependency, with scope |
| `base_sbom_annotations` | document and package annotations, with Waybill `field`/`value` parsed |
| `base_sbom_releases` | the preferred SBOM per `owner/repo@version` |
| `ref_sbom_repos` | cncf/sbom's `cncf-projects.yaml`, `repositories.yaml`, `discovered-repos.yaml` |
| `collector_*` | collector overlay tables, copied in when `--collector-db` is given |

Graph tables are defined in [`graph.py`](graph.py) (`GRAPH_TABLES`); queries in [`queries.py`](queries.py).

## Tests

```bash
python -m pytest sbom_corpus/tests
```
