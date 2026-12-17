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
"""Distributed two-stage PySpark runner for Atlassian Confluence ingestion."""

from __future__ import annotations

from dataclasses import dataclass, replace
import datetime
import logging
from typing import Any, List, Optional, Sequence, Tuple
import uuid

try:
    from pyspark.sql import Row, SparkSession
except ImportError:
    Row = Any  # type: ignore[assignment,misc]
    SparkSession = Any  # type: ignore[assignment,misc]

from confluence_ingestion.core.audit_logger import GcsAuditLogger
from confluence_ingestion.core.config import (
    AuditEventRecord,
    ConfluenceSourceConfig,
    CredentialConfig,
    DiscoveredDocumentStub,
    FilterTuningConfig,
    GcsSinkConfig,
    HttpRateLimitConfig,
    IcebergGovernanceConfig,
    PipelineConfig,
)
from confluence_ingestion.core.connector import ConfluenceSourceConnector
from confluence_ingestion.core.credentials import (
    CredentialProvider,
    GcpMetadataTokenProvider,
    GcpSecretManagerProvider,
)
from confluence_ingestion.core.http_client import RateLimitedHttpClient
from confluence_ingestion.core.storage_sink import GcsMultipartStorageSink
from confluence_ingestion.core.watermark_store import (
    GcsWatermarkStateStore,
    WatermarkStateStore,
)
from confluence_ingestion.spark.datasource import (
    PARTITION_SUMMARY_SCHEMA,
    ConfluencePythonDataSource,
    register_confluence_datasources,
)
from confluence_ingestion.spark.iceberg_governance import (
    IcebergGovernanceSink,)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BatchExecutionMetrics:
    """Aggregated batch execution metrics across all Stage 2 partitions."""

    copied_count: int = 0
    excluded_count: int = 0
    deleted_count: int = 0
    failed_count: int = 0
    attachments_count: int = 0
    max_modified_iso: str = ""
    deleted_document_ids: Tuple[str, ...] = ()


class ConfluenceSparkRunner:
    """Orchestrates two-stage distributed Confluence discovery and hydration.

    Execution lifecycle:
      - Stage 0 plans `(Space x Calendar-Day)` or `id IN (...)` CQL slices in
        O(1) driver memory via `ConfluenceSourceConnector.plan_cql_slices`.
      - Stage 1 distributes streaming CQL stub discovery across executors via
        Spark 4.0 Python DataSource V2 (`confluence_py`) or Spark 3.x RDD.
      - Stage 2 performs an AQE-safe `repartition(N)` shuffle followed by
        parallel hydration, ADF-to-Markdown / HTML persistence, chunked
        attachment streaming to GCS, trashed page sweep, watermark commit,
        and optional Lakehouse Iceberg REST Catalog governance sync.
    """

    def __init__(
        self,
        source_config: ConfluenceSourceConfig,
        http_tuning: HttpRateLimitConfig,
        cred_config: CredentialConfig,
        filter_config: FilterTuningConfig,
        gcs_config: GcsSinkConfig,
        watermark_store: WatermarkStateStore,
        token_provider: GcpMetadataTokenProvider,
        credential_provider: CredentialProvider,
        iceberg_config: Optional[IcebergGovernanceConfig] = None,
        pipeline_name: str = "confluence_to_gcs",
    ) -> None:
        self.source_config = source_config
        self.http_tuning = http_tuning
        self.cred_config = cred_config
        self.filter_config = filter_config
        self.gcs_config = gcs_config
        self.watermark_store = watermark_store
        self.token_provider = token_provider
        self.credential_provider = credential_provider
        self.iceberg_config = iceberg_config
        self.pipeline_name = pipeline_name

    @classmethod
    def from_pipeline_config(cls,
                             cfg: PipelineConfig) -> "ConfluenceSparkRunner":
        """Constructs a `ConfluenceSparkRunner` from a resolved YAML config."""
        token_provider = GcpMetadataTokenProvider()
        credential_provider = GcpSecretManagerProvider(token_provider)
        storage_sink = GcsMultipartStorageSink()
        watermark_store = GcsWatermarkStateStore(
            wm_config=cfg.watermark,
            gcs_config=cfg.gcs_sink,
            token_provider=token_provider,
            gcs_sink=storage_sink,
        )
        return cls(
            source_config=cfg.source,
            http_tuning=cfg.http,
            cred_config=cfg.credentials,
            filter_config=cfg.filters,
            gcs_config=cfg.gcs_sink,
            watermark_store=watermark_store,
            token_provider=token_provider,
            credential_provider=credential_provider,
            iceberg_config=cfg.iceberg,
            pipeline_name=cfg.pipeline_name,
        )

    @staticmethod
    def configure_cluster_parallelism(
            spark: SparkSession, max_http_partitions: int) -> Tuple[int, int]:
        """Configures AQE-safe Stage 1 and Stage 2 partition counts."""
        executor_instances = int(spark.conf.get("spark.executor.instances",
                                                "2"))
        executor_cores = int(spark.conf.get("spark.executor.cores", "4"))
        configured_cluster_cores = max(1, executor_instances * executor_cores)
        stage1_partitions = max(1, max_http_partitions)
        stage2_worker_partitions = max(
            configured_cluster_cores,
            spark.sparkContext.defaultParallelism,
            stage1_partitions,
        )
        spark.conf.set("spark.sql.adaptive.coalescePartitions.enabled", "false")
        spark.conf.set("spark.sql.shuffle.partitions",
                       str(stage2_worker_partitions))
        return stage1_partitions, stage2_worker_partitions

    @staticmethod
    def normalize_watermark_timestamp(raw_iso: str) -> str:
        """Normalizes an ISO-8601 timestamp string for watermark comparison."""
        return (raw_iso or "").strip().replace("T", " ").rstrip("Z")

    @classmethod
    def reduce_partition_rows(
        cls,
        partition_rows: Sequence[Row],
        deleted_stubs: Optional[Sequence[DiscoveredDocumentStub]] = None,
    ) -> BatchExecutionMetrics:
        """Reduces executor partition summary rows into batch metrics."""
        trashed = list(deleted_stubs or [])
        copied = sum(int(r.copied_count) for r in partition_rows)
        excluded = sum(int(r.excluded_count) for r in partition_rows)
        failed = sum(int(r.failed_count) for r in partition_rows)
        attachments = sum(int(r.attachments_count) for r in partition_rows)
        candidates = [
            cls.normalize_watermark_timestamp(str(r.max_mod_str))
            for r in partition_rows
            if r.max_mod_str
        ]
        candidates.extend(
            cls.normalize_watermark_timestamp(stub.last_modified_at_iso)
            for stub in trashed)
        non_empty = [val for val in candidates if val]
        merged_max_mod = max(non_empty) if non_empty else ""
        return BatchExecutionMetrics(
            copied_count=copied,
            excluded_count=excluded,
            deleted_count=len(trashed),
            failed_count=failed,
            attachments_count=attachments,
            max_modified_iso=merged_max_mod,
            deleted_document_ids=tuple(t.document_id for t in trashed),
        )

    def _discover_spaces_and_slices(
        self,
        driver_conn: ConfluenceSourceConnector,
        raw_secret: str,
        watermark_iso: str,
    ) -> Tuple[List[str], List[Tuple[str, str, str]]]:
        target_spaces = driver_conn.discover_space_keys(raw_secret)
        if not target_spaces:
            return [], []
        planned = driver_conn.plan_cql_slices(
            raw_secret_payload=raw_secret,
            watermark_iso=watermark_iso,
            target_spaces=target_spaces,
        )
        logger.info(
            "[Driver Plan] spaces=%s stage1Partitions=%d",
            target_spaces,
            len(planned),
        )
        return target_spaces, planned

    def _discover_and_flush_trashed_stubs(
        self,
        driver_conn: ConfluenceSourceConnector,
        raw_secret: str,
        target_spaces: List[str],
        watermark_iso: str,
        batch_run_id: str,
        audit_logger: GcsAuditLogger,
    ) -> List[DiscoveredDocumentStub]:
        trashed_stubs: List[DiscoveredDocumentStub] = []
        for sp_key in target_spaces:
            trashed_stubs.extend(
                driver_conn.discover_trashed_stubs(raw_secret, sp_key,
                                                   watermark_iso))
        if trashed_stubs:
            now_iso_del = (datetime.datetime.now(
                datetime.timezone.utc).isoformat().replace("+00:00", "Z"))
            del_events = [
                AuditEventRecord(
                    batch_run_id=batch_run_id,
                    document_id=t_stub.document_id,
                    container_key=t_stub.container_key,
                    title="",
                    version_number=t_stub.version_number,
                    status="DELETED",
                    attachments_uploaded=0,
                    error_message="",
                    last_modified_at_iso=t_stub.last_modified_at_iso,
                    recorded_at_iso=now_iso_del,
                ) for t_stub in trashed_stubs
            ]
            audit_logger.flush_partition_audit_events(
                batch_run_id=batch_run_id,
                partition_id=99999,
                events=del_events,
                gcp_token=self.token_provider.fetch_access_token(),
            )
        return trashed_stubs

    def run(self, spark: SparkSession) -> BatchExecutionMetrics:
        """Executes the full two-stage Confluence ingestion batch run."""
        stage1_cap, stage2_partitions = self.configure_cluster_parallelism(
            spark, self.source_config.max_http_partitions)
        batch_run_id = f"pyspark-{uuid.uuid4()}"
        watermark_iso = self.watermark_store.read_watermark_iso()
        raw_secret = self.credential_provider.fetch_secret_payload(
            self.cred_config)

        logger.info(
            "[Driver] Starting batchRunId=%s watermark=%s includeAcls=%s "
            "stage1Cap=%d stage2Partitions=%d",
            batch_run_id,
            watermark_iso,
            self.source_config.include_acls,
            stage1_cap,
            stage2_partitions,
        )

        gcs_sink = GcsMultipartStorageSink()
        audit_logger = GcsAuditLogger(self.gcs_config, gcs_sink)
        driver_conn = ConfluenceSourceConnector(
            self.source_config, RateLimitedHttpClient(self.http_tuning))
        target_spaces, slice_tuples = self._discover_spaces_and_slices(
            driver_conn, raw_secret, watermark_iso)
        partition_rows: List[Row] = []

        if slice_tuples:
            safe_cred_cfg = replace(
                self.cred_config,
                fallback_payload=(self.cred_config.fallback_payload
                                  if not self.cred_config.secret_id else ""),
            )
            use_v2_ds = register_confluence_datasources(spark)
            ds_options = ConfluencePythonDataSource.build_options(
                source_config=self.source_config,
                http_tuning=self.http_tuning,
                cred_config=safe_cred_cfg,
                filter_config=self.filter_config,
                gcs_config=self.gcs_config,
                watermark_iso=watermark_iso,
                batch_run_id=batch_run_id,
                planned_slices=slice_tuples,
            )

            raw_stubs_df = ConfluencePythonDataSource.read_stage1_stubs(
                spark=spark,
                options=ds_options,
                planned_slices=slice_tuples,
                stage1_partitions=len(slice_tuples),
                use_v2_ds=use_v2_ds,
            ).dropDuplicates(["document_id"])

            bounded_stubs_df = (raw_stubs_df.orderBy("stub_modified_at").limit(
                self.source_config.max_docs_per_run)
                                if self.source_config.max_docs_per_run > 0 else
                                raw_stubs_df)
            rebalanced_stubs_df = bounded_stubs_df.repartition(
                stage2_partitions)

            partition_rows = ConfluencePythonDataSource.write_stage2_hydration(
                spark=spark,
                active_stubs_df=rebalanced_stubs_df,
                options=ds_options,
                gcs_config=self.gcs_config,
                batch_run_id=batch_run_id,
                summary_schema=PARTITION_SUMMARY_SCHEMA,
                use_v2_ds=use_v2_ds,
            )

        trashed_stubs = self._discover_and_flush_trashed_stubs(
            driver_conn=driver_conn,
            raw_secret=raw_secret,
            target_spaces=target_spaces,
            watermark_iso=watermark_iso,
            batch_run_id=batch_run_id,
            audit_logger=audit_logger,
        )

        metrics = self.reduce_partition_rows(partition_rows, trashed_stubs)
        committed_wm = watermark_iso
        if (metrics.failed_count == 0 and
            (metrics.copied_count > 0 or metrics.deleted_count > 0) and
                metrics.max_modified_iso):
            self.watermark_store.commit_watermark(
                metrics.max_modified_iso,
                batch_run_id,
                metrics.copied_count,
            )
            committed_wm = metrics.max_modified_iso

        audit_logger.write_run_summary(
            batch_run_id=batch_run_id,
            copied_count=metrics.copied_count,
            excluded_count=metrics.excluded_count,
            failed_count=metrics.failed_count,
            attachments_uploaded_count=metrics.attachments_count,
            effective_watermark_used=watermark_iso,
            committed_watermark=committed_wm,
            gcp_token=self.token_provider.fetch_access_token(),
            deleted_count=metrics.deleted_count,
            pipeline_name=self.pipeline_name,
        )

        if self.iceberg_config is not None:
            gov_sink = IcebergGovernanceSink(self.iceberg_config,
                                             self.gcs_config)
            gov_sink.sync_batch_governance(
                spark=spark,
                batch_run_id=batch_run_id,
                pipeline_name=self.pipeline_name,
                copied_count=metrics.copied_count,
                excluded_count=metrics.excluded_count,
                deleted_count=metrics.deleted_count,
                failed_count=metrics.failed_count,
                attachments_uploaded_count=metrics.attachments_count,
                effective_watermark_from=watermark_iso,
                committed_watermark_to=committed_wm,
                deleted_document_ids=metrics.deleted_document_ids,
            )

        logger.info(
            "[%s][Driver] Completed batchRunId=%s copied=%d excluded=%d "
            "deleted=%d failed=%d attachments=%d committedWatermark=%s",
            self.pipeline_name,
            batch_run_id,
            metrics.copied_count,
            metrics.excluded_count,
            metrics.deleted_count,
            metrics.failed_count,
            metrics.attachments_count,
            committed_wm,
        )
        return metrics
