# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Spark 4.0+ Python DataSource V2 (`confluence_py`) with Spark 3.x fallback."""

from __future__ import annotations

from dataclasses import dataclass, replace
import datetime
import json
import logging
from pathlib import Path
import socket
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
import urllib.parse

try:
    from pyspark import TaskContext
    from pyspark.sql import DataFrame, Row, SparkSession
    from pyspark.sql.types import (
        LongType,
        StringType,
        StructField,
        StructType,
    )
except ImportError:
    TaskContext = Any  # type: ignore[assignment,misc]
    DataFrame = Any  # type: ignore[assignment,misc]
    SparkSession = Any  # type: ignore[assignment,misc]

    class Row(dict):  # type: ignore[no-redef]
        """Lightweight Row fallback when PySpark is not installed locally."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.__dict__.update(kwargs)

    class _MockType:

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs

    LongType = StringType = StructField = StructType = _MockType  # type: ignore[assignment,misc]

try:
    from pyspark.sql.datasource import (
        DataSource,
        DataSourceReader,
        DataSourceWriter,
        InputPartition,
        WriterCommitMessage,
    )

    _HAS_SPARK4_DATASOURCE = True
except ImportError:
    DataSource = object  # type: ignore[assignment,misc]
    DataSourceReader = object  # type: ignore[assignment,misc]
    DataSourceWriter = object  # type: ignore[assignment,misc]
    WriterCommitMessage = object  # type: ignore[assignment,misc]

    class InputPartition:  # type: ignore[no-redef]
        """Fallback InputPartition wrapper when Spark < 4.0 is installed."""

        def __init__(self, value: Any = None) -> None:
            self.value = value

    _HAS_SPARK4_DATASOURCE = False

from confluence_ingestion.core.acl_extractor import AclExtractorFactory
from confluence_ingestion.core.adf_markdown import AdfToMarkdownConverter
from confluence_ingestion.core.audit_logger import GcsAuditLogger
from confluence_ingestion.core.config import (
    AclGrantRecord,
    AuditEventRecord,
    ConfluenceSourceConfig,
    CredentialConfig,
    DiscoveredDocumentStub,
    FilterTuningConfig,
    GcsSinkConfig,
    HttpRateLimitConfig,
)
from confluence_ingestion.core.connector import ConfluenceSourceConnector
from confluence_ingestion.core.credentials import (
    GcpMetadataTokenProvider,
    GcpSecretManagerProvider,
)
from confluence_ingestion.core.document_writer import (
    ConfluenceGcsDocumentWriter,)
from confluence_ingestion.core.exclusion_policy import GlobRegexExclusionPolicy
from confluence_ingestion.core.http_client import RateLimitedHttpClient
from confluence_ingestion.core.storage_sink import GcsMultipartStorageSink

logger = logging.getLogger(__name__)

CONFLUENCE_STUB_SCHEMA = StructType([
    StructField("document_id", StringType(), nullable=False),
    StructField("container_key", StringType(), nullable=True),
    StructField("content_type", StringType(), nullable=True),
    StructField("status", StringType(), nullable=True),
    StructField("version_number", LongType(), nullable=False),
    StructField("stub_modified_at", StringType(), nullable=True),
])

PARTITION_SUMMARY_SCHEMA = StructType([
    StructField("copied_count", LongType(), nullable=False),
    StructField("excluded_count", LongType(), nullable=False),
    StructField("failed_count", LongType(), nullable=False),
    StructField("attachments_count", LongType(), nullable=False),
    StructField("max_mod_str", StringType(), nullable=False),
])


@dataclass
class PartitionWriteCommitMessage(WriterCommitMessage):
    """Per-partition execution summary returned to the Spark Driver."""

    copied_count: int = 0
    excluded_count: int = 0
    failed_count: int = 0
    attachments_count: int = 0
    max_mod_str: str = ""

    def to_row(self) -> Row:
        """Converts commit message metrics into a Spark `Row`."""
        return Row(
            copied_count=int(self.copied_count),
            excluded_count=int(self.excluded_count),
            failed_count=int(self.failed_count),
            attachments_count=int(self.attachments_count),
            max_mod_str=str(self.max_mod_str),
        )


_COMMITTED_BATCH_SUMMARIES: Dict[str, List[Dict[str, Any]]] = {}


def _commit_ipc_path(batch_run_id: str) -> Path:
    safe_id = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in batch_run_id)
    return (Path(tempfile.gettempdir()) /
            f"confluence_spark_commit_{safe_id}.json")


def record_committed_batch_summary(
    batch_run_id: str,
    messages: Sequence[Optional[WriterCommitMessage]],
    gcs_config: Optional[GcsSinkConfig] = None,
) -> None:
    """Persists committed partition summaries on the driver node and GCS."""
    records: List[Dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, PartitionWriteCommitMessage):
            records.append({
                "copied_count": int(msg.copied_count),
                "excluded_count": int(msg.excluded_count),
                "failed_count": int(msg.failed_count),
                "attachments_count": int(msg.attachments_count),
                "max_mod_str": str(msg.max_mod_str),
            })
    payload_str = json.dumps(records)
    _COMMITTED_BATCH_SUMMARIES[batch_run_id] = records
    try:
        _commit_ipc_path(batch_run_id).write_text(payload_str, encoding="utf-8")
    except Exception as exc:
        logger.warning(
            "Unable to write IPC commit file for batch=%s: %s",
            batch_run_id,
            exc,
        )
    if gcs_config is not None and gcs_config.bucket_name:
        try:
            tok = GcpMetadataTokenProvider().fetch_access_token()
            obj_key = (f"{gcs_config.normalized_prefix}/_audit/commits/"
                       f"batch={batch_run_id}.json")
            GcsMultipartStorageSink().upload_bytes(
                bucket=gcs_config.bucket_name,
                object_key=obj_key,
                raw_bytes=payload_str.encode("utf-8"),
                content_type="application/json; charset=UTF-8",
                gcp_token=tok,
            )
        except Exception as exc:
            logger.warning(
                "Unable to persist GCS commit manifest for batch=%s: %s",
                batch_run_id,
                exc,
            )


def read_committed_batch_summary(
    batch_run_id: str,
    gcs_config: Optional[GcsSinkConfig] = None,
) -> List[Row]:
    """Reads committed `PartitionWriteCommitMessage` rows on the driver."""
    records = _COMMITTED_BATCH_SUMMARIES.pop(batch_run_id, None)
    ipc_file = _commit_ipc_path(batch_run_id)
    if records is None and ipc_file.exists():
        try:
            records = json.loads(ipc_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading IPC commit file %s: %s", ipc_file,
                           exc)
    try:
        if ipc_file.exists():
            ipc_file.unlink()
    except Exception:
        pass

    if records is None and gcs_config is not None and gcs_config.bucket_name:
        try:
            tok = GcpMetadataTokenProvider().fetch_access_token()
            obj_key = (f"{gcs_config.normalized_prefix}/_audit/commits/"
                       f"batch={batch_run_id}.json")
            enc_key = urllib.parse.quote(obj_key, safe="")
            url = ("https://storage.googleapis.com/storage/v1/b/"
                   f"{gcs_config.bucket_name}/o/{enc_key}?alt=media")
            resp = RateLimitedHttpClient.for_gcp_api(
            ).execute_request_with_retry(
                method="GET",
                url=url,
                headers={"Authorization": f"Bearer {tok}"},
                timeout=(10, 30),
            )
            if resp.status_code == 200:
                records = resp.json()
        except Exception as exc:
            logger.warning(
                "Failed reading GCS commit manifest for batch=%s: %s",
                batch_run_id,
                exc,
            )

    if not records:
        return []
    return [
        Row(
            copied_count=int(item.get("copied_count", 0)),
            excluded_count=int(item.get("excluded_count", 0)),
            failed_count=int(item.get("failed_count", 0)),
            attachments_count=int(item.get("attachments_count", 0)),
            max_mod_str=str(item.get("max_mod_str", "")),
        ) for item in records
    ]


def is_spark4_python_datasource_available(spark: SparkSession) -> bool:
    """Returns True when running on Spark 4.0+ with `spark.dataSource`."""
    return _HAS_SPARK4_DATASOURCE and hasattr(spark, "dataSource")


def _parse_source_and_http_configs(
    options: Dict[str, str],
) -> Tuple[ConfluenceSourceConfig, HttpRateLimitConfig, CredentialConfig]:
    opts = {str(k).lower(): str(v) for k, v in options.items()}

    def _opt(key: str, default: str = "") -> str:
        return opts.get(key.lower(), default)

    src_cfg = ConfluenceSourceConfig(
        base_url=_opt("baseUrl", ""),
        explicit_email=_opt("userEmail", ""),
        space_key_filter=_opt("spaceKey", ""),
        ancestor_page_id=_opt("ancestorPageId", ""),
        page_ids=_opt("pageIds", ""),
        seed_page_ids=_opt("seedPageIds", ""),
        max_link_hops=int(_opt("maxLinkHops", "0") or "0"),
        max_discovered_pages=int(_opt("maxDiscoveredPages", "5000") or "5000"),
        max_http_partitions=int(_opt("maxHttpPartitions", "8") or "8"),
        max_stubs_per_partition=int(
            _opt("maxStubsPerPartition", "250") or "250"),
        cql_page_size=int(_opt("cqlPageSize", "100") or "100"),
        include_trashed=_opt("includeTrashed", "true").lower() == "true",
        include_acls=_opt("includeAcls", "false").lower() == "true",
        api_version=_opt("apiVersion", "v2") or "v2",
        auth_type=_opt("authType", "basic") or "basic",
        body_format=_opt("bodyFormat", ""),
    )
    http_cfg = HttpRateLimitConfig(
        requests_per_sec_per_partition=float(
            _opt("requestsPerSecPerPartition", "2.0") or "2.0"),
        max_retries=int(_opt("maxRetries", "5") or "5"),
        connect_timeout_seconds=int(_opt("connectTimeoutSec", "20") or "20"),
        read_timeout_seconds=int(_opt("readTimeoutSec", "120") or "120"),
        proxy_url=_opt("proxyUrl", ""),
        ssl_cert_path=_opt("sslCertPath", ""),
        skip_ssl_verify=_opt("skipSslVerify", "false").lower() == "true",
        stream_chunk_bytes=int(
            _opt("streamChunkBytes", str(8 * 1024 * 1024)) or
            str(8 * 1024 * 1024)),
    )
    cred_cfg = CredentialConfig(
        secret_id=_opt("secretId", ""),
        fallback_payload=_opt("fallbackPayload", ""),
    )
    return src_cfg, http_cfg, cred_cfg


def execute_confluence_hydration_partition(
    rows: Iterator[Row],
    source_cfg: ConfluenceSourceConfig,
    http_tuning: HttpRateLimitConfig,
    safe_cred_cfg: CredentialConfig,
    filter_cfg: FilterTuningConfig,
    gcs_cfg: GcsSinkConfig,
    batch_run_id: str,
) -> PartitionWriteCommitMessage:
    """Hydrates Confluence stubs, streams attachments, and flushes audit."""
    token_provider = GcpMetadataTokenProvider()
    cred_provider = GcpSecretManagerProvider(token_provider)
    client = RateLimitedHttpClient(http_tuning)
    conn = ConfluenceSourceConnector(source_cfg, client)
    acl_ext = AclExtractorFactory.create(source_cfg, client)
    excl = GlobRegexExclusionPolicy(filter_cfg)
    sink = GcsMultipartStorageSink()
    writer = ConfluenceGcsDocumentWriter(gcs_cfg, sink)
    p_audit = GcsAuditLogger(gcs_cfg, sink)

    secret_payload = cred_provider.fetch_secret_payload(safe_cred_cfg)
    auth_hdr = conn.parse_confluence_basic_auth(secret_payload)
    ctx = TaskContext.get() if hasattr(TaskContext, "get") else None
    part_id = ctx.partitionId() if ctx else -1
    host = socket.gethostname()

    copied_count = 0
    excluded_count = 0
    failed_count = 0
    attachments_count = 0
    max_mod_str = ""
    acl_grants_buf: List[AclGrantRecord] = []
    audit_events: List[AuditEventRecord] = []

    for stub_row in rows:
        stub = DiscoveredDocumentStub(
            document_id=stub_row.document_id,
            container_key=stub_row.container_key,
            content_type=stub_row.content_type,
            status=stub_row.status,
            version_number=int(stub_row.version_number),
        )
        now_iso = (datetime.datetime.now(
            datetime.timezone.utc).isoformat().replace("+00:00", "Z"))
        try:
            client.pace_next_request()
            raw_doc = conn.hydrate_document(auth_hdr, stub, acl_ext)
            is_html = raw_doc.content_format.strip().lower() == "html"
            doc_ext = "html" if is_html else "md"
            if (excl.is_excluded(raw_doc.title) or
                    excl.is_excluded(f"{raw_doc.title}.{doc_ext}") or
                    excl.is_excluded(f"{raw_doc.title}.md")):
                excluded_count += 1
                if not gcs_cfg.only_log_failures:
                    audit_events.append(
                        AuditEventRecord(
                            batch_run_id=batch_run_id,
                            document_id=stub.document_id,
                            container_key=stub.container_key,
                            title=raw_doc.title,
                            version_number=stub.version_number,
                            status="EXCLUDED",
                            attachments_uploaded=0,
                            error_message="Excluded by FilterTuningConfig",
                            last_modified_at_iso=raw_doc.last_modified_at_iso,
                            recorded_at_iso=now_iso,
                        ))
                continue

            if is_html:
                formatted_doc = raw_doc
            else:
                md_body = AdfToMarkdownConverter.convert(raw_doc.raw_ast_json)
                formatted_doc = replace(raw_doc, markdown_body=md_body)
            gcp_token = token_provider.fetch_access_token()
            uploaded_uris = writer.persist_confluence_document(
                doc=formatted_doc,
                open_binary_stream_fn=(
                    lambda att_url: conn.open_attachment_stream(
                        att_url, auth_hdr)),
                exclusion_policy=excl,
                batch_run_id=batch_run_id,
                gcp_token=gcp_token,
                chunk_size_bytes=http_tuning.stream_chunk_bytes,
            )
            copied_count += 1
            attachments_count += len(uploaded_uris)
            acl_grants_buf.extend(formatted_doc.acl_grants)
            mod_clean = formatted_doc.last_modified_at_iso.replace(
                "T", " ").rstrip("Z")
            if mod_clean > max_mod_str:
                max_mod_str = mod_clean
            if not gcs_cfg.only_log_failures:
                audit_events.append(
                    AuditEventRecord(
                        batch_run_id=batch_run_id,
                        document_id=stub.document_id,
                        container_key=stub.container_key,
                        title=formatted_doc.title,
                        version_number=stub.version_number,
                        status="COPIED",
                        attachments_uploaded=len(uploaded_uris),
                        error_message="",
                        last_modified_at_iso=(
                            formatted_doc.last_modified_at_iso),
                        recorded_at_iso=now_iso,
                    ))
        except Exception as err:
            failed_count += 1
            err_msg = str(err)[:500]
            logger.warning(
                "[Stage2-Hydrate] Isolated failure on page=%s space=%s: %s",
                stub.document_id,
                stub.container_key,
                err_msg,
            )
            audit_events.append(
                AuditEventRecord(
                    batch_run_id=batch_run_id,
                    document_id=stub.document_id,
                    container_key=stub.container_key,
                    title="",
                    version_number=stub.version_number,
                    status="FAILED",
                    attachments_uploaded=0,
                    error_message=err_msg,
                    last_modified_at_iso="",
                    recorded_at_iso=now_iso,
                ))

    if audit_events:
        p_audit.flush_partition_audit_events(
            batch_run_id=batch_run_id,
            partition_id=max(0, part_id),
            events=audit_events,
            gcp_token=token_provider.fetch_access_token(),
        )
    if acl_grants_buf:
        p_audit.flush_partition_acl_grants(
            batch_run_id=batch_run_id,
            partition_id=max(0, part_id),
            grants=acl_grants_buf,
            gcp_token=token_provider.fetch_access_token(),
        )

    logger.info(
        "[Stage2-Hydrate] partId=%s host=%s copied=%s excluded=%s failed=%s "
        "attachments=%s",
        part_id,
        host,
        copied_count,
        excluded_count,
        failed_count,
        attachments_count,
    )
    return PartitionWriteCommitMessage(
        copied_count=copied_count,
        excluded_count=excluded_count,
        failed_count=failed_count,
        attachments_count=attachments_count,
        max_mod_str=max_mod_str,
    )


class ConfluencePythonDataSourceReader(DataSourceReader):
    """Spark 4.0 DataSource V2 Reader for Atlassian Confluence."""

    def __init__(self, options: Dict[str, str]) -> None:
        self.options = {str(k).lower(): str(v) for k, v in dict(options).items()}

    def _opt(self, key: str, default: str = "") -> str:
        return self.options.get(key.lower(), default)

    def _build_configs(
        self,
    ) -> Tuple[ConfluenceSourceConfig, HttpRateLimitConfig, CredentialConfig]:
        return _parse_source_and_http_configs(self.options)

    def partitions(self) -> Sequence[InputPartition]:
        """Driver-side `(Space x DayWindow)` CQL partition planner."""
        preplanned_json = self._opt("plannedSlicesJson", "").strip()
        if preplanned_json:
            raw_slices = json.loads(preplanned_json)
            planned = [
                InputPartition((str(item[0]), str(item[1]), str(item[2])))
                for item in raw_slices
            ]
            logger.info(
                "[DataSourceV2][Driver Plan] Reusing %d pre-planned CQL slices",
                len(planned),
            )
            return planned

        src_cfg, http_cfg, cred_cfg = self._build_configs()
        watermark_iso = self._opt("watermark", "1970-01-01 00:00:00")
        token_prov = GcpMetadataTokenProvider()
        cred_prov = GcpSecretManagerProvider(token_prov)
        client = RateLimitedHttpClient(http_cfg)
        conn = ConfluenceSourceConnector(src_cfg, client)
        secret_payload = cred_prov.fetch_secret_payload(cred_cfg)
        slice_tuples = conn.plan_cql_slices(secret_payload, watermark_iso)
        planned = [InputPartition(s_tuple) for s_tuple in slice_tuples]
        logger.info("[DataSourceV2][Driver Plan] stage1Partitions=%d",
                    len(planned))
        return planned

    def read(self, partition: InputPartition) -> Iterator[Tuple[Any, ...]]:
        """Executor-side streaming CQL stub discovery (O(1) memory)."""
        space_key, cql_query, watermark_iso = partition.value
        src_cfg, http_cfg, cred_cfg = self._build_configs()
        token_prov = GcpMetadataTokenProvider()
        cred_prov = GcpSecretManagerProvider(token_prov)
        client = RateLimitedHttpClient(http_cfg)
        conn = ConfluenceSourceConnector(src_cfg, client)
        secret_payload = cred_prov.fetch_secret_payload(cred_cfg)

        ctx = TaskContext.get() if hasattr(TaskContext, "get") else None
        part_id = ctx.partitionId() if ctx else -1
        host = socket.gethostname()
        emitted = 0

        for stub in conn.stream_modified_stubs(
                raw_secret_payload=secret_payload,
                cql_query=cql_query,
                watermark_str=watermark_iso,
                space_key_opt=space_key,
        ):
            emitted += 1
            yield (
                stub.document_id,
                stub.container_key,
                stub.content_type,
                stub.status,
                int(stub.version_number),
                stub.last_modified_at_iso,
            )

        logger.info(
            "[DataSourceV2][Stage1-Discover] partId=%s host=%s space=%s "
            "emittedStubs=%d",
            part_id,
            host,
            space_key,
            emitted,
        )


class ConfluenceGcsDataSourceWriter(DataSourceWriter):
    """Spark 4.0 DataSource V2 Writer for Confluence Stage 2 GCS hydration."""

    def __init__(self, options: Dict[str, str]) -> None:
        self.options = {str(k).lower(): str(v) for k, v in dict(options).items()}

    def _opt(self, key: str, default: str = "") -> str:
        return self.options.get(key.lower(), default)

    def _build_gcs_config(self) -> GcsSinkConfig:
        return GcsSinkConfig(
            bucket_name=self._opt("bucketName", ""),
            root_prefix=self._opt("rootPrefix", "raw/confluence"),
            audit_log_mode=self._opt("auditLogMode", "ALL"),
            write_metadata_sidecar=(self._opt("writeMetadataSidecar",
                                              "true").lower() == "true"),
            skip_unchanged_attachment_versions=(self._opt(
                "skipUnchangedAttachmentVersions", "true").lower() == "true"),
        )

    def write(self, iterator: Iterator[Row]) -> PartitionWriteCommitMessage:
        """Executes Stage 2 Confluence hydration across an executor partition."""
        src_cfg, http_cfg, cred_cfg = _parse_source_and_http_configs(
            self.options)
        filter_cfg = FilterTuningConfig(
            raw_exclude_patterns=self._opt("excludePatterns", ""))
        gcs_cfg = self._build_gcs_config()
        batch_run_id = self._opt("batchRunId", "pyspark-unknown")
        return execute_confluence_hydration_partition(
            rows=iterator,
            source_cfg=src_cfg,
            http_tuning=http_cfg,
            safe_cred_cfg=cred_cfg,
            filter_cfg=filter_cfg,
            gcs_cfg=gcs_cfg,
            batch_run_id=batch_run_id,
        )

    def commit(self, messages: Sequence[Optional[WriterCommitMessage]]) -> None:
        """Records partition commit messages on the Spark Driver."""
        batch_run_id = self._opt("batchRunId", "pyspark-unknown")
        record_committed_batch_summary(batch_run_id, messages,
                                       self._build_gcs_config())

    def abort(self, messages: Sequence[Optional[WriterCommitMessage]]) -> None:
        """Handles Stage 2 write job abort."""
        batch_run_id = self._opt("batchRunId", "pyspark-unknown")
        logger.warning(
            "[ConfluenceGcsDataSourceWriter] Aborted batch=%s (%d messages)",
            batch_run_id,
            len(messages),
        )


class ConfluencePythonDataSource(DataSource):
    """Spark 4.0 Python DataSource V2 plugin (`confluence_py`)."""

    @classmethod
    def name(cls) -> str:
        return "confluence_py"

    def schema(self) -> StructType:
        return CONFLUENCE_STUB_SCHEMA

    def reader(self, schema: StructType) -> DataSourceReader:
        del schema
        return ConfluencePythonDataSourceReader(dict(self.options))

    def writer(self, schema: StructType, overwrite: bool) -> DataSourceWriter:
        del schema, overwrite
        return ConfluenceGcsDataSourceWriter(dict(self.options))

    @staticmethod
    def build_options(
        source_config: ConfluenceSourceConfig,
        http_tuning: HttpRateLimitConfig,
        cred_config: CredentialConfig,
        filter_config: FilterTuningConfig,
        gcs_config: GcsSinkConfig,
        watermark_iso: str,
        batch_run_id: str,
        planned_slices: Optional[Sequence[Tuple[str, str, str]]] = None,
    ) -> Dict[str, str]:
        """Serializes typed Confluence configs into DataSource V2 options."""
        return {
            "baseUrl":
                source_config.normalized_base_url,
            "userEmail":
                source_config.explicit_email,
            "spaceKey":
                source_config.space_key_filter,
            "ancestorPageId":
                source_config.ancestor_page_id,
            "pageIds":
                source_config.page_ids,
            "seedPageIds":
                source_config.seed_page_ids,
            "maxLinkHops":
                str(source_config.max_link_hops),
            "maxDiscoveredPages":
                str(source_config.max_discovered_pages),
            "maxHttpPartitions":
                str(source_config.max_http_partitions),
            "maxStubsPerPartition":
                str(source_config.max_stubs_per_partition),
            "cqlPageSize":
                str(source_config.cql_page_size),
            "includeTrashed":
                str(source_config.include_trashed).lower(),
            "includeAcls":
                str(source_config.include_acls).lower(),
            "apiVersion":
                source_config.api_version,
            "authType":
                source_config.auth_type,
            "bodyFormat":
                source_config.body_format,
            "requestsPerSecPerPartition":
                str(http_tuning.requests_per_sec_per_partition),
            "maxRetries":
                str(http_tuning.max_retries),
            "connectTimeoutSec":
                str(http_tuning.connect_timeout_seconds),
            "readTimeoutSec":
                str(http_tuning.read_timeout_seconds),
            "proxyUrl":
                http_tuning.proxy_url,
            "sslCertPath":
                http_tuning.ssl_cert_path,
            "skipSslVerify":
                str(http_tuning.skip_ssl_verify).lower(),
            "streamChunkBytes":
                str(http_tuning.stream_chunk_bytes),
            "secretId":
                cred_config.secret_id,
            "fallbackPayload":
                cred_config.fallback_payload,
            "excludePatterns":
                filter_config.raw_exclude_patterns,
            "bucketName":
                gcs_config.bucket_name,
            "rootPrefix":
                gcs_config.root_prefix,
            "auditLogMode":
                gcs_config.audit_log_mode,
            "writeMetadataSidecar":
                str(gcs_config.write_metadata_sidecar).lower(),
            "skipUnchangedAttachmentVersions":
                str(gcs_config.skip_unchanged_attachment_versions).lower(),
            "watermark":
                watermark_iso,
            "batchRunId":
                batch_run_id,
            "plannedSlicesJson":
                json.dumps(list(planned_slices or [])),
        }

    @classmethod
    def read_stage1_stubs(
        cls,
        spark: SparkSession,
        options: Dict[str, str],
        planned_slices: Sequence[Tuple[str, str, str]],
        stage1_partitions: int,
        use_v2_ds: Optional[bool] = None,
    ) -> DataFrame:
        """Reads Stage 1 Confluence stubs via DataSource V2 or RDD fallback."""
        use_v2 = (register_confluence_datasources(spark)
                  if use_v2_ds is None else use_v2_ds)
        if use_v2:
            logger.info(
                "[Stage1] Reading stubs via Spark 4.0 DataSource V2 (`%s`).",
                cls.name(),
            )
            return spark.read.format(cls.name()).options(**options).load()

        slice_rdd = spark.sparkContext.parallelize(list(planned_slices),
                                                   numSlices=max(
                                                       1, stage1_partitions))
        opts_copy = dict(options)

        def _discover_partition(
            iterator: Iterator[Tuple[str, str, str]],) -> Iterator[Row]:
            reader = ConfluencePythonDataSourceReader(opts_copy)
            for s_tuple in iterator:
                for rec in reader.read(InputPartition(s_tuple)):
                    yield Row(
                        document_id=rec[0],
                        container_key=rec[1],
                        content_type=rec[2],
                        status=rec[3],
                        version_number=int(rec[4]),
                        stub_modified_at=rec[5],
                    )

        return spark.createDataFrame(
            slice_rdd.mapPartitions(_discover_partition),
            schema=CONFLUENCE_STUB_SCHEMA,
        )

    @classmethod
    def write_stage2_hydration(
        cls,
        spark: SparkSession,
        active_stubs_df: DataFrame,
        options: Dict[str, str],
        gcs_config: GcsSinkConfig,
        batch_run_id: str,
        summary_schema: StructType,
        use_v2_ds: Optional[bool] = None,
    ) -> List[Row]:
        """Executes Stage 2 hydration via DataSource V2 or RDD fallback."""
        use_v2 = (is_spark4_python_datasource_available(spark)
                  if use_v2_ds is None else use_v2_ds)
        if use_v2:
            logger.info(
                "[Stage2] Writing hydrated documents via Spark 4.0 "
                "DataSource V2 (`%s`).",
                cls.name(),
            )
            (active_stubs_df.write.format(
                cls.name()).mode("append").options(**options).save())
            return read_committed_batch_summary(batch_run_id, gcs_config)

        opts_copy = dict(options)

        def _hydrate_partition(iterator: Iterator[Row]) -> Iterator[Row]:
            writer = ConfluenceGcsDataSourceWriter(opts_copy)
            commit_msg = writer.write(iterator)
            yield commit_msg.to_row()

        return spark.createDataFrame(
            active_stubs_df.rdd.mapPartitions(_hydrate_partition),
            schema=summary_schema,
        ).collect()


class ConfluencePythonDataSourceAlias(ConfluencePythonDataSource):
    """Short-name alias (`confluence`) for `ConfluencePythonDataSource`."""

    @classmethod
    def name(cls) -> str:
        return "confluence"


def register_confluence_datasources(spark: SparkSession) -> bool:
    """Registers `confluence_py` and `confluence` on Spark 4.0+."""
    if not is_spark4_python_datasource_available(spark):
        return False
    for ds_cls in (
            ConfluencePythonDataSource,
            ConfluencePythonDataSourceAlias,
    ):
        try:
            spark.dataSource.register(ds_cls)
        except Exception:
            pass
    return True
