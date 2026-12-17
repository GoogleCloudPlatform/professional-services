# Confluence to GCS Distributed Ingestion with Apache Spark

A distributed, two-stage PySpark connector for ingesting unstructured content
(pages, blogposts, binary attachments, cross-space hyperlink graphs, and
read-restriction ACLs) from **Atlassian Confluence Cloud (REST API v2)** and
**Atlassian Confluence Data Center / Server (REST API v1)** into **Google Cloud
Storage (GCS)**, with optional **Apache Iceberg v2** governance tables via the
Google Cloud Lakehouse REST Catalog.

Built for **Serverless for Apache Spark 3.0 (Apache Spark 4.0+ Python DataSource
V2)** with an automatic RDD fallback for Spark 3.x runtimes, and structured with a
pure-Python `core/` layer decoupled from `spark/` so the same ingestion
primitives can be reused in other distributed runtimes (such as Apache Beam /
Dataflow).

## Features

- **Dual Confluence API support**:
  - **Confluence Cloud (`api_version: "v2"`)**: Uses REST API v2 with Basic Auth
    (`email:api_token`), hydrates Atlassian Document Format (`atlas_doc_format`)
    ASTs, and converts pages into clean Markdown (`.md`).
  - **Confluence Data Center / Server (`api_version: "v1"`)**: Uses REST API v1
    (`/rest/api/...`) with Personal Access Token (`auth_type: "bearer"`) or
    Basic Auth, hydrates rendered `body.view` or `body.storage` HTML (`.html`),
    and handles custom reverse-proxy context paths without URL duplication.
- **O(1) driver-memory CQL time-slice planning**: Probes per-space earliest and
  latest timestamps (`limit=1`) and partitions discovery into parallel
  `(Space x Calendar-Day)` CQL windows instead of collecting pages on the
  driver.
- **Curated index multi-hop BFS link crawling**: Given `seed_page_ids` and
  `max_link_hops`, discovers linked pages across disparate spaces (resolving
  `/spaces/.../pages/<id>`, `?pageId=`, `/display/<SPACE>/<Title>`, and
  `<ri:page>` tags) plus cross-page `/download/attachments/...` references,
  with cycle protection and `max_discovered_pages` bounds.
- **Zero-local-disk attachment streaming**: Streams binary attachments directly
  from Confluence HTTP responses into 256 KiB-aligned GCS resumable uploads,
  skipping unchanged attachment versions for idempotent re-runs.
- **Effective read-restriction ACL extraction (opt-in)**: Computes effective
  read principals via ancestor-to-page set intersection
  (`inherited_ancestors & explicit_page`) with per-worker ancestor caching and
  `SPACE:<key>:readers` fallback.
- **Incremental high-water mark with monotonic guard**: Persists state in
  `gs://<bucket>/<prefix>/_state/watermark.json` with configurable clock-skew
  lookback (`lookback_minutes`), only advancing on zero-failure batches, and
  sweeps trashed pages into `DELETED` audit events.
- **Rate-limited, fault-isolated execution**: Per-partition QPS token pacing,
  `429` / `5xx` exponential backoff honoring `Retry-After`, and per-document
  error isolation so one malformed page never aborts a batch.
- **Optional Lakehouse Iceberg governance**: Syncs `ingestion_run_summary`,
  `ingestion_file_audit`, and `document_acls` tables to the BigLake Iceberg REST
  Catalog with optimistic concurrency control (OCC) retries.

## Architecture

```mermaid
flowchart LR
    SM[Secret Manager] --> Driver
    WM[GCS Watermark State] --> Driver

    subgraph Driver["Spark Driver (Stage 0)"]
        Plan["Discover Spaces & Plan O(1) CQL Slices\n(or Multi-Hop BFS Seed Graph)"]
    end

    subgraph Stage1["Spark Executors (Stage 1 - DataSource V2 Read)"]
        S1["Stream Modified CQL Stubs\n(confluence_py Reader)"]
    end

    subgraph Shuffle["AQE-Safe Repartition"]
        Dedup["dropDuplicates(document_id)\n-> repartition(N)"]
    end

    subgraph Stage2["Spark Executors (Stage 2 - DataSource V2 Write)"]
        Hydrate["Hydrate ADF/HTML + Ancestors + ACLs\nRateLimitedHttpClient"]
        Convert["ADF -> Markdown (.md)\nor Native HTML (.html)"]
        Stream["Stream Attachments\n& Write JSON Sidecars"]
    end

    subgraph Targets["Google Cloud Targets"]
        GCS["GCS Bucket\npages/ | metadata/ | attachments/\n_audit/ | _state/"]
        Iceberg["Optional: Lakehouse Iceberg\ningestion_run_summary\ningestion_file_audit\ndocument_acls"]
    end

    Plan --> S1 --> Dedup --> Hydrate --> Convert --> Stream --> GCS
    GCS --> Iceberg
```

For a deeper walkthrough of module dependencies, runtime call sequencing, design
decisions, and how to reuse the engine-agnostic `core/` layer in Apache Beam /
Cloud Dataflow, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repository Structure

```text
examples/confluence-to-gcs-ingestion/
├── README.md
├── pyproject.toml
├── requirements.txt
├── requirements-dev.txt
├── run_confluence_ingestion.py             # Thin PySpark driver entrypoint
├── config/
│   └── confluence_to_gcs.example.yaml      # Sample pipeline YAML config
├── docs/
│   └── ARCHITECTURE.md                     # Module dependency graph & design notes
├── orchestration/
│   └── airflow/
│       └── confluence_to_gcs_dag.py        # Standalone Cloud Composer DAG
├── scripts/
│   └── submit_serverless_spark.sh          # Package, upload, and submit batch
├── src/
│   └── confluence_ingestion/
│       ├── cli.py                          # YAML loader, --set overrides, --dry-run
│       ├── core/                           # Pure-Python engine-agnostic layer
│       │   ├── acl_extractor.py            # Ancestor-intersection ACL extractor
│       │   ├── adf_markdown.py             # ADF JSON AST -> Markdown converter
│       │   ├── audit_logger.py             # GCS JSONL audit & run summary writer
│       │   ├── config.py                   # Typed configs & YAML validation
│       │   ├── connector.py                # Cloud v2 & Data Center v1 connectors
│       │   ├── credentials.py              # Metadata token & Secret Manager client
│       │   ├── document_writer.py          # Path-safe GCS page/attachment/sidecar writer
│       │   ├── exclusion_policy.py         # Exact, glob, and regex filter policy
│       │   ├── http_client.py              # Rate-limited pooled HTTP client
│       │   ├── link_resolver.py            # Multi-hop cycle-safe BFS link resolver
│       │   ├── storage_sink.py             # GCS multipart & resumable streaming sink
│       │   └── watermark_store.py          # Atomic GCS watermark with monotonic guard
│       └── spark/                          # Apache Spark runtime adapter
│           ├── datasource.py               # Spark 4.0 DataSource V2 + 3.x RDD fallback
│           ├── iceberg_governance.py       # Optional BigLake Iceberg REST Catalog sink
│           └── runner.py                   # Two-stage ConfluenceSparkRunner
└── tests/                                  # Unit tests (pytest)
```

## Cloud v2 vs. Data Center v1 Matrix

| Capability | Confluence Cloud (`api_version: v2`) | Confluence Data Center (`api_version: v1`) |
| --- | --- | --- |
| Auth methods | `basic` (`email:api_token`) | `bearer` (PAT) or `basic` |
| Space discovery | `GET /wiki/api/v2/spaces` | `GET /rest/api/space` |
| CQL stub search | `GET /wiki/rest/api/content/search` | `GET /rest/api/content/search` |
| Content hydration | `GET /wiki/api/v2/pages/{id}?body-format=atlas_doc_format` | `GET /rest/api/content/{id}?expand=body.view,body.storage,...` |
| Output page format | Markdown (`.md`) via `AdfToMarkdownConverter` | Native HTML (`.html`) from `body.view` or `body.storage` |
| Attachments API | `GET /wiki/api/v2/pages/{id}/attachments` | `GET /rest/api/content/{id}/child/attachment` |
| Read-restriction ACLs | `GET /wiki/rest/api/content/{id}/restriction/byOperation/read` | `GET /rest/api/content/{id}/restriction/byOperation/read` |

## GCS Output Layout

Every ingested space mirrors its Confluence page ancestor hierarchy inside the
configured `sink.gcs.prefix` (for example `raw/confluence`):

```text
gs://<YOUR_GCS_BUCKET>/<prefix>/
├── pages/<SPACE>/<Ancestor_Folder>/<page_id>_v<version>_<title>.{md,html}
├── metadata/<SPACE>/<Ancestor_Folder>/<page_id>_v<version>_<title>.json
├── attachments/<SPACE>/<Ancestor_Folder>/<page_id>/<att_id>_v<ver>_<filename>
├── _state/
│   └── watermark.json
└── _audit/
    ├── commits/batch=<batch_run_id>.json
    ├── files/batch=<batch_run_id>/part-00000.jsonl
    ├── acls/batch=<batch_run_id>/part-00000.jsonl
    └── runs/<batch_run_id>.json
```

Each companion `.json` metadata sidecar includes `page_id`, `space_key`,
`folder_path`, `title`, `version_number`, `ancestor_ids`, `ancestor_titles`,
`labels`, `acl_principals`, `attachment_gcs_uris`, `outbound_links`,
`document_gcs_uri`, `source_webui_url`, `created_at`, and `last_modified_at`.

## Prerequisites

1. **Google Cloud APIs enabled**:
   - `dataproc.googleapis.com`
   - `storage.googleapis.com`
   - `secretmanager.googleapis.com`
   - `biglake.googleapis.com` (only if `sync_governance_tables: true`)
2. **Workload Service Account IAM roles**:
   - `roles/dataproc.worker`
   - `roles/storage.objectUser` (on target and staging buckets)
   - `roles/secretmanager.secretAccessor` (on the Confluence token secret)
   - `roles/biglake.admin` (only if syncing Iceberg governance tables)
3. **Secret Manager payload**:
   Store your Confluence credentials in Secret Manager as JSON (or `email:token`
   plain text):

   ```bash
   # Confluence Cloud (Basic Auth)
   printf '{"email":"svc@example.com","api_token":"<API_TOKEN>"}' | \
     gcloud secrets create confluence-api-token --data-file=-

   # Confluence Data Center (Personal Access Token)
   printf '{"pat":"<PERSONAL_ACCESS_TOKEN>"}' | \
     gcloud secrets create confluence-api-token --data-file=-
   ```

4. **Networking**:
   - Subnetwork must have **Private Google Access** enabled (required by
     Serverless for Apache Spark).
   - Egress to Confluence Cloud (`*.atlassian.net:443`) via Cloud NAT or
     corporate proxy (`source.http.proxy_url`), or private connectivity (Cloud
     VPN / Interconnect) to self-hosted Confluence Data Center.

## Quickstart on Serverless for Apache Spark

### 1. Create and validate your configuration

Copy the example configuration and fill in your organization's Confluence URL,
GCP project ID, Secret Manager resource, and destination GCS bucket:

```bash
cd examples/confluence-to-gcs-ingestion
cp config/confluence_to_gcs.example.yaml config/confluence_to_gcs.yaml
```

Validate configuration locally without launching Spark:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
PYTHONPATH=src .venv/bin/python run_confluence_ingestion.py \
  --config config/confluence_to_gcs.yaml \
  --dry-run
```

### 2. Submit a Serverless for Apache Spark 3.0 (Spark 4.0) batch

```bash
./scripts/submit_serverless_spark.sh \
  --project "<YOUR_GCP_PROJECT_ID>" \
  --region "us-central1" \
  --staging-bucket "<YOUR_GCS_BUCKET>" \
  --config "config/confluence_to_gcs.yaml" \
  --service-account "sa-confluence-ingest@<YOUR_GCP_PROJECT_ID>.iam.gserviceaccount.com" \
  --subnet "projects/<YOUR_GCP_PROJECT_ID>/regions/us-central1/subnetworks/<YOUR_SUBNET>"
```

Pass `--enable-iceberg` if you enabled `source.governance.sync_governance_tables:
true`, and pass any runtime overrides after `--` (for example,
`-- --set source.full_refresh=true --set source.max_docs_per_run=50`).

### 3. Schedule with Cloud Composer (Optional)

Upload `orchestration/airflow/confluence_to_gcs_dag.py` to your Cloud Composer
`dags/` bucket and set environment variables (`CONFLUENCE_STAGING_BUCKET`,
`CONFLUENCE_SPARK_SUBNET`, `CONFLUENCE_SPARK_SA`, and optionally
`CONFLUENCE_STAGING_PREFIX` and `CONFLUENCE_SPARK_RUNTIME`) on the Composer
environment.

### 4. Query Optional Iceberg Governance Tables in BigQuery

When `source.governance.sync_governance_tables: true` is configured with a
Lakehouse Iceberg REST Catalog bucket, you can query ingestion audit metrics and
effective document ACLs directly in BigQuery:

```sql
SELECT
  container_key AS space_key,
  status,
  COUNT(*) AS documents_synced,
  SUM(attachments_uploaded) AS total_attachments
FROM `<YOUR_GCP_PROJECT_ID>`.`<YOUR_ICEBERG_CATALOG_NAME>`.`governance`.`ingestion_file_audit`
GROUP BY space_key, status
ORDER BY documents_synced DESC;
```

## Security Notes

- **Secret hygiene**: Credentials are fetched per executor from Secret Manager
  and cached in memory. Fallback plaintext secrets are redacted in dataclass
  `__repr__` outputs and are stripped when `secret_id` is configured.
- **Path-traversal protection**: Untrusted Confluence space keys, ancestor page
  titles, document titles, and attachment filenames are sanitized with
  `os.path.basename` and strict character/traversal filtering before forming GCS
  object keys.
- **CQL and SQL safety**: Numeric Confluence IDs (`ancestor_page_id`,
  `page_ids`, `seed_page_ids`) and Iceberg SQL identifiers (`catalog_name`,
  `governance_namespace`) are strictly validated before query construction, and
  CQL space strings are escaped.
- **TLS verification**: Enabled by default (`verify=True`). For self-hosted
  Confluence Data Center using a private CA, configure
  `source.http.ssl_cert_path` rather than setting `skip_ssl_verify: true`.

## Local Testing and Formatting

```bash
cd examples/confluence-to-gcs-ingestion
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/flake8 --exclude=.git,__pycache__,.venv,venv --select=E9,F,C .
.venv/bin/python -m yapf --diff -r --style google src tests orchestration run_confluence_ingestion.py
shellcheck -x scripts/submit_serverless_spark.sh
```
