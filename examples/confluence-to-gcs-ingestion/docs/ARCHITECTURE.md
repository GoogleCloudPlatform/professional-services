# Architecture and Module Design

This document describes the internal module layout, dependency boundaries,
runtime execution lifecycle, and key engineering design decisions behind
`examples/confluence-to-gcs-ingestion`.

## 1. Design Goals and Layer Boundaries

The codebase is split into two strict layers inside `src/confluence_ingestion/`:

1. **`core/` (pure Python, engine-agnostic)**: Contains all Atlassian Confluence
   REST API logic (Cloud v2 and Data Center v1), ADF-to-Markdown conversion,
   multi-hop BFS link resolution, read-restriction ACL intersection,
   rate-limited HTTP retries, Secret Manager auth, GCS multipart/resumable
   streaming, audit JSONL writing, and GCS watermark persistence.
   - **Strict boundary**: Nothing under `core/` imports `pyspark` or
     `confluence_ingestion.spark`. Every core module can be unit-tested without
     a JVM and reused directly by other distributed engines (such as an Apache
     Beam / Cloud Dataflow Flex Template).
2. **`spark/` (Apache Spark runtime adapter)**: Adapts `core/` primitives to
   distributed Spark execution via the Spark 4.0+ Python DataSource V2 API
   (`confluence_py` / `confluence`), with an automatic RDD fallback on Spark 3.x
   and an optional BigLake Iceberg REST Catalog governance synchronizer.

## 2. Module Dependency Graph

```mermaid
flowchart TB
    Entry["run_confluence_ingestion.py"] --> CLI["cli.py"]
    CLI --> Config["core/config.py"]
    CLI --> Runner["spark/runner.py"]
    CLI --> IcebergGov["spark/iceberg_governance.py"]

    subgraph SparkAdapter["spark/ (Apache Spark Runtime Adapter)"]
        Runner --> DS["spark/datasource.py"]
        Runner --> IcebergGov
    end

    subgraph CoreDomain["core/ (Pure-Python Confluence Domain)"]
        Connector["core/connector.py"]
        LinkRes["core/link_resolver.py"]
        ACL["core/acl_extractor.py"]
        ADF["core/adf_markdown.py"]
        DocWriter["core/document_writer.py"]
    end

    subgraph CoreInfra["core/ (Pure-Python GCP & HTTP Primitives)"]
        Config
        HTTP["core/http_client.py"]
        Creds["core/credentials.py"]
        Storage["core/storage_sink.py"]
        Watermark["core/watermark_store.py"]
        Audit["core/audit_logger.py"]
        Excl["core/exclusion_policy.py"]
    end

    Runner --> Connector
    Runner --> Watermark
    Runner --> Audit
    Runner --> Creds
    Runner --> Storage

    DS --> Connector
    DS --> ACL
    DS --> ADF
    DS --> DocWriter
    DS --> Excl
    DS --> Audit
    DS --> Creds
    DS --> Storage

    IcebergGov --> Audit
    IcebergGov --> Creds
    IcebergGov --> HTTP

    Connector --> LinkRes
    Connector --> ACL
    Connector --> HTTP
    Connector --> Watermark
    Connector --> Config

    DocWriter --> Storage
    DocWriter --> Excl
    DocWriter --> Config

    ACL --> HTTP
    ACL --> Config
    Watermark --> Storage
    Watermark --> Creds
    Watermark --> HTTP
    Audit --> Storage
    Creds --> HTTP
    Storage --> HTTP
```

## 3. Module Reference

| Module | Primary Symbols | Responsibility |
| --- | --- | --- |
| `run_confluence_ingestion.py` | Entrypoint script | Thin PySpark driver script submitted to Serverless Spark; avoids `__main__` pickling conflicts when Spark 4.0 workers unpickle `ConfluencePythonDataSource`. |
| `cli.py` | `main`, `parse_args`, `build_spark_conf` | Parses `--config`, `--set`, `--dry-run`, builds the `SparkSession` with optional Iceberg REST Catalog properties, and invokes `ConfluenceSparkRunner`. |
| `core/config.py` | `PipelineConfig`, `ConfluenceSourceConfig`, `GcsSinkConfig`, `IcebergGovernanceConfig`, `load_pipeline_config`, `validate_sql_identifier` | Frozen configuration dataclasses, `${ENV_VAR}` expansion, `--set` dot-path overrides, cross-version Cloud v2 vs. Data Center v1 validation, ASCII-numeric ID checks, and SQL identifier validation. |
| `core/credentials.py` | `GcpMetadataTokenProvider`, `GcpSecretManagerProvider` | Thread-safe cached OAuth2 token fetching (GCE metadata server with ADC / `GCP_ACCESS_TOKEN` fallback) and per-process cached Secret Manager payload resolution. |
| `core/http_client.py` | `RateLimitedHttpClient`, `HttpAuthContext`, `HttpResponsePayload` | Pooled `requests.Session` wrapper with per-partition token-bucket QPS pacing, exponential backoff with jitter on HTTP `429`/`5xx` honoring `Retry-After`, and single-shot `401` token refresh. |
| `core/connector.py` | `ConfluenceSourceConnector`, `ConfluenceCloudConnector`, `ConfluenceDataCenterConnector`, `ConfluenceConnectorFactory` | Space discovery, O(1) driver-memory CQL time-slice planning, streaming CQL stub discovery, page/blogpost hydration, attachment listing/streaming, and chunked trashed-page discovery across Cloud v2 and Data Center v1. |
| `core/link_resolver.py` | `HtmlAndStorageLinkExtractor`, `ConfluenceLinkGraphResolver` | Extracts Confluence page and attachment links from HTML (`body.view`), Storage XHTML (`body.storage`), and ADF JSON; runs cycle-safe multi-hop BFS from `seed_page_ids` across spaces. |
| `core/acl_extractor.py` | `AclExtractorFactory`, `NoOpAclExtractor`, `ConfluenceRestrictionAclExtractor` | Opt-in strategy computing effective read permissions via ancestor-to-page set intersection (`inherited & explicit`) with per-worker ancestor caching and `SPACE:<key>:readers` fallback. |
| `core/adf_markdown.py` | `AdfToMarkdownConverter` | Stateless converter turning Atlassian Document Format JSON ASTs into Markdown with a recursion depth guard (`MAX_ADF_DEPTH = 64`). |
| `core/exclusion_policy.py` | `GlobRegexExclusionPolicy` | Evaluates comma-separated exact names, glob wildcards (`*.tmp`), and `regex:` rules against page titles and attachment filenames. |
| `core/storage_sink.py` | `GcsMultipartStorageSink` | GCS JSON API writer supporting `multipart/related` uploads for small objects and 256 KiB-aligned `uploadType=resumable` streaming for binary attachments with zero local disk buffering. |
| `core/document_writer.py` | `ConfluenceGcsDocumentWriter` | Sanitizes untrusted space/folder/title/attachment segments against path traversal, streams attachments (skipping existing versions), writes `.md`/`.html` pages, and writes companion `.json` metadata sidecars. |
| `core/watermark_store.py` | `GcsWatermarkStateStore`, `parse_watermark_instant`, `apply_lookback_margin` | Reads and atomically commits `<prefix>/_state/watermark.json` with configurable clock-skew lookback and a monotonic regression guard. |
| `core/audit_logger.py` | `GcsAuditLogger`, `build_batch_run_summary_record` | Writes per-partition file audit and ACL JSONL shards plus driver-level run summary JSON under `<prefix>/_audit/`. |
| `spark/datasource.py` | `ConfluencePythonDataSource`, `ConfluencePythonDataSourceReader`, `ConfluenceGcsDataSourceWriter`, `execute_confluence_hydration_partition` | Spark 4.0+ Python DataSource V2 (`confluence_py` / `confluence`) reader and writer with automatic Spark 3.x RDD fallback and driver/GCS commit summary persistence. |
| `spark/runner.py` | `ConfluenceSparkRunner`, `BatchExecutionMetrics` | Orchestrates Stage 0 planning, Stage 1 stub discovery, deduplication and AQE-safe repartitioning, Stage 2 hydration, trashed-page sweep, watermark commit, and governance sync. |
| `spark/iceberg_governance.py` | `IcebergGovernanceSink` | Optional BigLake Iceberg REST Catalog synchronizer maintaining `ingestion_run_summary`, `ingestion_file_audit`, and `document_acls` with OCC retry handling. |

## 4. Runtime Execution Sequence

```mermaid
sequenceDiagram
    participant Driver as Spark Driver (ConfluenceSparkRunner)
    participant SM as Secret Manager
    participant GCS as Google Cloud Storage
    participant Conf as Confluence REST API
    participant Exec1 as Executors (Stage 1 Reader)
    participant Exec2 as Executors (Stage 2 Writer)
    participant LRC as Optional: Iceberg REST Catalog

    Driver->>GCS: Read _state/watermark.json (with lookback margin)
    Driver->>SM: Fetch Confluence credentials
    Driver->>Conf: Stage 0: Discover spaces + O(1) min/max CQL bounds (or BFS seed graph)
    Note over Driver: Plan N (Space x DayWindow) or id IN (...) slices

    Driver->>Exec1: Stage 1: spark.read.format("confluence_py").options(...)
    par Parallel CQL Partition Scans
        Exec1->>SM: Fetch & cache credentials per executor
        Exec1->>Conf: Stream modified stubs (limit=cql_page_size)
    end
    Exec1-->>Driver: Deduplicated stubs DataFrame -> repartition(stage2_partitions)

    Driver->>Exec2: Stage 2: df.write.format("confluence_py").mode("append").save()
    par Parallel Document Hydration
        Exec2->>Conf: Hydrate ADF/HTML + ancestors + attachments + optional ACLs
        Exec2->>GCS: Stream attachments (resumable), write .md/.html + .json sidecars
        Exec2->>GCS: Flush _audit/files/ and _audit/acls/ JSONL shards
    end
    Exec2-->>Driver: PartitionWriteCommitMessage -> _audit/commits/batch=<id>.json

    Driver->>Conf: Sweep trashed pages (status = trashed)
    Driver->>GCS: Flush DELETED audit shard (if any)
    alt Zero failed documents (failed_count == 0)
        Driver->>GCS: Monotonic commit to _state/watermark.json
    end
    Driver->>GCS: Write _audit/runs/<batch_run_id>.json
    opt sync_governance_tables == true
        Driver->>LRC: Sync ingestion_run_summary, ingestion_file_audit, document_acls
    end
```

## 5. Key Design Decisions

### O(1) Driver-Memory CQL Planning (`core/connector.py`)
Confluence CQL search pagination becomes slow and memory-heavy when scanned
serially on a single node. Instead of collecting all page stubs on the Spark
driver, `plan_cql_slices()` issues two `limit=1` boundary queries per space
(`ORDER BY lastModified ASC` and `ORDER BY lastModified DESC`) to find the exact
active date span, then subdivides that span into calendar-day CQL windows
distributed across Stage 1 executors. When `seed_page_ids` or `page_ids` are
configured, Stage 0 resolves the target page IDs via cycle-safe BFS and emits
chunked `id IN (...)` slices (up to 100 IDs per CQL clause).

### AQE-Safe Repartition Between Stage 1 and Stage 2 (`spark/runner.py`)
Stage 1 returns tiny stub rows (typically a few hundred bytes each), so Spark
Adaptive Query Execution (AQE) would normally coalesce all stubs down into a
single partition before Stage 2, collapsing HTTP concurrency to one worker.
`ConfluenceSparkRunner.configure_cluster_parallelism()` explicitly disables
`spark.sql.adaptive.coalescePartitions.enabled` and sets
`spark.sql.shuffle.partitions` to at least `max(executor_cores,
defaultParallelism, stage1_partitions)`, guaranteeing even round-robin
hydration across executors.

### Cloud v2 Base + Data Center v1 Subclass (`core/connector.py`)
`ConfluenceSourceConnector` implements Confluence Cloud REST API v2 and
dispatches to `ConfluenceDataCenterConnector` in `__new__` when `api_version` is
`v1` (`datacenter`/`dc`/`server`). Both share CQL planning, incremental
filtering, attachment streaming, and multi-hop BFS orchestration, while Data
Center v1 overrides only the endpoint prefixes (`/rest/api/...`), single-call
HTML hydration (`body.view`/`body.storage`), child attachment lookup, and PAT
Bearer authentication.

### Ancestor-Intersection ACL Extraction (`core/acl_extractor.py`)
Confluence read restrictions inherit down the page ancestor chain, and a child
page can only narrow (never broaden) its inherited access set. When
`include_acls=true`, `ConfluenceRestrictionAclExtractor` intersects non-empty
ancestor principal sets with the page's explicit restriction set
(`inherited & explicit`), caching ancestor lookups per executor partition to
eliminate redundant API calls across sibling pages. Unrestricted pages fall back
to `SPACE:<space_key>:readers`.

### Zero-Local-Disk Attachment Streaming (`core/storage_sink.py`)
Attachments are opened with `requests.get(..., stream=True)` and written directly
to GCS. Small attachments (< 1 aligned chunk) use single-request
`multipart/related` uploads; larger attachments initiate a GCS resumable session
and stream 256 KiB-aligned buffers (`HTTP 308` -> `HTTP 200`) straight from the
HTTP socket to GCS without touching executor scratch disks.

### Monotonic Watermark and Failure Isolation (`core/watermark_store.py`, `spark/datasource.py`)
Each document in Stage 2 is hydrated inside an isolated `try/except` block so a
single broken page or transient 403 is logged as `FAILED` in `_audit/files/`
without aborting the rest of the batch. On the driver, `ConfluenceSparkRunner`
advances `_state/watermark.json` **only** when `failed_count == 0`, and
`GcsWatermarkStateStore.commit_watermark()` enforces a monotonic guard so an
out-of-order backfill can never regress a newer stored watermark.

### Defense-in-Depth Input Validation
- **Path traversal**: `ConfluenceGcsDocumentWriter` normalizes untrusted space
  keys, ancestor titles, page titles, and attachment filenames through
  `os.path.basename` and strict character/dot-dot filtering before building GCS
  object keys.
- **CQL safety**: `ConfluenceSourceConfig`, `resolve_page_id_by_title()`, and
  `_build_id_in_cql_clause()` enforce ASCII-numeric page IDs (`isascii() and
  isdigit()`), and space keys are escaped via `_escape_cql_string()`.
- **Iceberg SQL safety**: `validate_sql_identifier()` validates catalog,
  namespace, and table names before any Spark SQL DDL/DML statement.

## 6. Reusing `core/` in Apache Beam / Cloud Dataflow

Because `core/` has zero Spark dependencies, adding an Apache Beam / Dataflow
Flex Template adapter requires only thin runner glue:

1. **Stage 0 (Driver / pipeline construction)**: Call
   `GcsWatermarkStateStore.read_watermark_iso()`,
   `GcpSecretManagerProvider.fetch_secret_payload()`, and
   `ConfluenceSourceConnector.plan_cql_slices()` to produce `planned_slices`.
2. **Stage 1 (`ParDo`)**: Feed `beam.Create(planned_slices)` into a `DoFn` that
   calls `ConfluenceSourceConnector.stream_modified_stubs()` per slice, followed
   by key-based deduplication on `document_id` and `beam.Reshuffle()`.
3. **Stage 2 (`ParDo`)**: Hydrate each stub via `hydrate_document()`, convert
   ADF via `AdfToMarkdownConverter.convert()`, persist via
   `ConfluenceGcsDocumentWriter.persist_confluence_document()`, and flush audit
   shards via `GcsAuditLogger`.
4. **Finalization**: Commit the watermark on zero-failure completion via
   `GcsWatermarkStateStore.commit_watermark()` and write the run summary.
