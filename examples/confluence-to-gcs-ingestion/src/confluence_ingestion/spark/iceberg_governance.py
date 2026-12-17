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
"""Optional Lakehouse Iceberg REST Catalog governance table synchronizer."""

from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.parse

try:
    from pyspark.sql import DataFrame, SparkSession, functions as F
    from pyspark.sql.types import (
        BooleanType,
        LongType,
        StringType,
        StructField,
        StructType,
        TimestampType,
    )
except ImportError:
    DataFrame = Any  # type: ignore[assignment,misc]
    SparkSession = Any  # type: ignore[assignment,misc]
    F = None  # type: ignore[assignment]

    class _MockType:

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs

    BooleanType = LongType = StringType = _MockType  # type: ignore[assignment,misc]
    StructField = StructType = TimestampType = _MockType  # type: ignore[assignment,misc]

from confluence_ingestion.core.audit_logger import (
    build_batch_run_summary_record,)
from confluence_ingestion.core.config import (
    GcsSinkConfig,
    IcebergGovernanceConfig,
    validate_sql_identifier,
)
from confluence_ingestion.core.credentials import GcpMetadataTokenProvider
from confluence_ingestion.core.http_client import RateLimitedHttpClient

logger = logging.getLogger(__name__)

BIGLAKE_REST_URI = "https://biglake.googleapis.com/iceberg/v1/restcatalog"

ICEBERG_TABLE_PROPERTIES: Dict[str, str] = {
    "format-version": "2",
    "write.parquet.compression-codec": "zstd",
    "commit.retry.num-retries": "10",
    "commit.retry.min-wait-ms": "500",
    "commit.retry.max-wait-ms": "15000",
}

_OCC_RETRYABLE_MARKERS: Tuple[str, ...] = (
    "CommitFailedException",
    "ValidationException",
    "Cannot commit",
    "conflicting",
    "branch main has changed",
    "Found conflicting files",
)

RUN_SUMMARY_SCHEMA = StructType([
    StructField("batch_run_id", StringType(), False),
    StructField("pipeline_name", StringType(), False),
    StructField("status", StringType(), False),
    StructField("copied_count", LongType(), False),
    StructField("excluded_count", LongType(), False),
    StructField("deleted_count", LongType(), False),
    StructField("failed_count", LongType(), False),
    StructField("attachments_uploaded_count", LongType(), False),
    StructField("effective_watermark_from", StringType(), True),
    StructField("committed_watermark_to", StringType(), True),
    StructField("completed_at", TimestampType(), False),
])

FILE_AUDIT_SCHEMA = StructType([
    StructField("batch_run_id", StringType(), True),
    StructField("document_id", StringType(), True),
    StructField("container_key", StringType(), True),
    StructField("title", StringType(), True),
    StructField("version_number", LongType(), True),
    StructField("status", StringType(), True),
    StructField("attachments_uploaded", LongType(), True),
    StructField("error_message", StringType(), True),
    StructField("last_modified_at", StringType(), True),
    StructField("recorded_at", StringType(), True),
])

ACL_GRANT_SCHEMA = StructType([
    StructField("document_id", StringType(), True),
    StructField("container_key", StringType(), True),
    StructField("principal_type", StringType(), True),
    StructField("principal_id", StringType(), True),
    StructField("is_inherited", BooleanType(), True),
    StructField("role", StringType(), True),
])


def _run_with_occ_retry(
    action: Callable[[], None],
    operation_label: str,
    max_attempts: int = 4,
) -> None:
    """Executes an Iceberg write/DDL action with exponential backoff on OCC."""
    for attempt in range(1, max_attempts + 1):
        try:
            action()
            return
        except Exception as exc:
            msg = str(exc)
            is_occ = any(marker in msg for marker in _OCC_RETRYABLE_MARKERS)
            if not is_occ or attempt >= max_attempts:
                raise
            sleep_sec = (0.75 * (2**(attempt - 1))) + random.uniform(0.1, 0.5)
            logger.warning(
                "Iceberg OCC conflict on %s (attempt %d/%d); retrying in %.2fs",
                operation_label,
                attempt,
                max_attempts,
                sleep_sec,
            )
            time.sleep(sleep_sec)


class IcebergGovernanceSink:
    """Synchronizes batch summaries, file audits, and ACLs into Iceberg v2."""

    def __init__(
        self,
        iceberg_config: IcebergGovernanceConfig,
        gcs_config: GcsSinkConfig,
    ) -> None:
        self.iceberg_config = iceberg_config
        self.gcs_config = gcs_config
        self.cat_name = validate_sql_identifier(
            iceberg_config.catalog_name,
            "catalog_name",
            allow_hyphens=True,
        )
        self.gov_ns = validate_sql_identifier(
            iceberg_config.governance_namespace,
            "governance_namespace",
            allow_hyphens=False,
        )
        self.run_summary_table = (
            f"`{self.cat_name}`.{self.gov_ns}.ingestion_run_summary")
        self.file_audit_table = (
            f"`{self.cat_name}`.{self.gov_ns}.ingestion_file_audit")
        self.doc_acls_table = f"`{self.cat_name}`.{self.gov_ns}.document_acls"

    def configure_spark_catalog(self, spark: SparkSession) -> None:
        """Configures Spark for the Lakehouse Iceberg REST Catalog."""
        cat = self.cat_name
        spark.conf.set(
            f"spark.sql.catalog.{cat}",
            "org.apache.iceberg.spark.SparkCatalog",
        )
        spark.conf.set(
            f"spark.sql.catalog.{cat}.io-impl",
            "org.apache.iceberg.gcp.gcs.GCSFileIO",
        )
        spark.conf.set(
            f"spark.sql.catalog.{cat}.warehouse",
            self.iceberg_config.warehouse_uri.rstrip("/"),
        )
        if self.iceberg_config.uses_rest_catalog:
            gcp_token = GcpMetadataTokenProvider().fetch_access_token()
            spark.conf.set(f"spark.sql.catalog.{cat}.type", "rest")
            spark.conf.set(f"spark.sql.catalog.{cat}.uri", BIGLAKE_REST_URI)
            spark.conf.set(
                f"spark.sql.catalog.{cat}.header.Authorization",
                f"Bearer {gcp_token}",
            )
            spark.conf.set(
                f"spark.sql.catalog.{cat}.header.X-Iceberg-Access-Delegation",
                "vended-credentials",
            )
            if self.iceberg_config.gcp_project_id:
                spark.conf.set(
                    f"spark.sql.catalog.{cat}.header.x-goog-user-project",
                    self.iceberg_config.gcp_project_id,
                )
        spark.catalog.setCurrentCatalog(cat)
        spark.sql(f"CREATE NAMESPACE IF NOT EXISTS `{cat}`.{self.gov_ns}")

    def _table_exists(self, spark: SparkSession, table_name: str) -> bool:
        safe_tbl = validate_sql_identifier(table_name, "table_name")
        full_id = f"`{self.cat_name}`.{self.gov_ns}.{safe_tbl}"
        tables_df = spark.sql(f"SHOW TABLES IN `{self.cat_name}`.{self.gov_ns}")
        if F is not None and type(tables_df).__module__.startswith("pyspark"):
            listed = not tables_df.where(
                F.col("tableName") == safe_tbl).isEmpty()
        else:
            listed = any(
                row.tableName == safe_tbl for row in tables_df.collect())
        if not listed:
            return False
        try:
            _ = spark.table(full_id).schema
            return True
        except Exception:
            self._purge_dangling_table(spark, safe_tbl, full_id)
            return False

    def _purge_dangling_table(self, spark: SparkSession, safe_tbl: str,
                              full_id: str) -> None:
        if (self.iceberg_config.uses_rest_catalog and
                self.iceberg_config.gcp_project_id):
            try:
                gcp_token = GcpMetadataTokenProvider().fetch_access_token()
                enc_cat = urllib.parse.quote(self.cat_name, safe="")
                enc_ns = urllib.parse.quote(self.gov_ns, safe="")
                enc_tbl = urllib.parse.quote(safe_tbl, safe="")
                del_url = (
                    f"{BIGLAKE_REST_URI}/v1/"
                    f"projects/{self.iceberg_config.gcp_project_id}/"
                    f"catalogs/{enc_cat}/namespaces/{enc_ns}/tables/{enc_tbl}")
                RateLimitedHttpClient.for_gcp_api().execute_request_with_retry(
                    method="DELETE",
                    url=del_url,
                    headers={
                        "Authorization":
                            f"Bearer {gcp_token}",
                        "x-goog-user-project":
                            (self.iceberg_config.gcp_project_id),
                    },
                    timeout=(10, 15),
                )
            except Exception as exc:
                logger.debug("REST catalog cleanup for %s: %s", full_id, exc)
        try:
            spark.sql(f"DROP TABLE IF EXISTS {full_id}")
        except Exception:
            pass

    def _write_or_append(self, spark: SparkSession, full_id: str,
                         table_name: str, df: DataFrame) -> None:
        if not self._table_exists(spark, table_name):

            def _create() -> None:
                writer = df.writeTo(full_id)
                for prop_k, prop_v in ICEBERG_TABLE_PROPERTIES.items():
                    writer = writer.tableProperty(prop_k, prop_v)
                writer.create()

            _run_with_occ_retry(_create, f"create:{full_id}")
        else:
            spark.conf.set("spark.sql.iceberg.check-ordering", "false")
            _run_with_occ_retry(
                lambda:
                (df.writeTo(full_id).option("mergeSchema", "true").append()),
                f"append:{full_id}",
            )

    def _sync_acls_table(
        self,
        spark: SparkSession,
        batch_run_id: str,
        deleted_document_ids: Optional[Sequence[str]],
    ) -> None:
        self._table_exists(spark, "document_acls")
        spark.sql(f"""
            CREATE TABLE IF NOT EXISTS {self.doc_acls_table} (
                document_id STRING,
                container_key STRING,
                principal_type STRING,
                principal_id STRING,
                is_inherited BOOLEAN,
                role STRING,
                _batch_run_id STRING,
                _updated_at TIMESTAMP
            ) USING iceberg
            TBLPROPERTIES (
                'format-version'='2',
                'write.parquet.compression-codec'='zstd',
                'write.spark.accept-any-schema'='true',
                'commit.retry.num-retries'='10',
                'commit.retry.min-wait-ms'='500',
                'commit.retry.max-wait-ms'='15000'
            )
            """)

        acls_glob = (f"gs://{self.gcs_config.bucket_name}/"
                     f"{self.gcs_config.normalized_prefix}/_audit/acls/"
                     f"batch={batch_run_id}/*.jsonl")
        incoming_df: Optional[DataFrame] = None
        try:
            cand_df = spark.read.schema(ACL_GRANT_SCHEMA).json(acls_glob)
            if not cand_df.isEmpty():
                incoming_df = cand_df
        except Exception as exc:
            logger.debug("No GCS ACL JSONL found at %s (%s)", acls_glob, exc)

        touched_dfs: List[DataFrame] = []
        if deleted_document_ids:
            del_schema = StructType(
                [StructField("document_id", StringType(), False)])
            touched_dfs.append(
                spark.createDataFrame(
                    [(doc_id,) for doc_id in deleted_document_ids if doc_id],
                    schema=del_schema,
                ))
        if incoming_df is not None:
            touched_dfs.append(
                incoming_df.select(
                    F.col("document_id").cast("string").alias(
                        "document_id")).where(F.col("document_id").isNotNull()))

        if touched_dfs:
            combined = touched_dfs[0]
            for extra_df in touched_dfs[1:]:
                combined = combined.unionByName(extra_df)
            acl_view = f"_touched_doc_ids_{int(time.time() * 1000)}"
            combined.distinct().createOrReplaceTempView(acl_view)
            try:
                _run_with_occ_retry(
                    lambda: spark.
                    sql(f"DELETE FROM {self.doc_acls_table} "
                        f"WHERE document_id IN (SELECT document_id FROM {acl_view})"
                       ),
                    f"delete_acls:{self.doc_acls_table}",
                )
            finally:
                spark.catalog.dropTempView(acl_view)

        if incoming_df is not None:
            enriched = (incoming_df.withColumn(
                "role",
                F.coalesce(F.col("role").cast("string"), F.lit("read")),
            ).withColumn("_batch_run_id", F.lit(batch_run_id)).withColumn(
                "_updated_at", F.current_timestamp()).dropDuplicates(
                    ["document_id", "principal_type", "principal_id"]))
            self._write_or_append(spark, self.doc_acls_table, "document_acls",
                                  enriched)

    def sync_batch_governance(
        self,
        spark: SparkSession,
        batch_run_id: str,
        pipeline_name: str,
        copied_count: int,
        excluded_count: int,
        deleted_count: int,
        failed_count: int,
        attachments_uploaded_count: int,
        effective_watermark_from: str,
        committed_watermark_to: str,
        deleted_document_ids: Optional[Sequence[str]] = None,
    ) -> None:
        """Synchronizes run summary, file audit, and ACLs into Iceberg v2."""
        if (not self.iceberg_config.sync_governance_tables or
                not self.iceberg_config.warehouse_uri.strip()):
            return

        self.configure_spark_catalog(spark)

        summary_row = build_batch_run_summary_record(
            batch_run_id=batch_run_id,
            pipeline_name=pipeline_name,
            copied_count=copied_count,
            excluded_count=excluded_count,
            failed_count=failed_count,
            attachments_uploaded_count=attachments_uploaded_count,
            effective_watermark_from=effective_watermark_from,
            committed_watermark_to=committed_watermark_to,
            deleted_count=deleted_count,
        )
        summary_df = spark.createDataFrame([summary_row],
                                           schema=RUN_SUMMARY_SCHEMA)
        self._write_or_append(
            spark,
            self.run_summary_table,
            "ingestion_run_summary",
            summary_df,
        )

        files_glob = (f"gs://{self.gcs_config.bucket_name}/"
                      f"{self.gcs_config.normalized_prefix}/_audit/files/"
                      f"batch={batch_run_id}/*.jsonl")
        try:
            raw_files_df = spark.read.schema(FILE_AUDIT_SCHEMA).json(files_glob)
            if not raw_files_df.isEmpty():
                typed_files_df = raw_files_df.withColumn(
                    "recorded_at", F.to_timestamp("recorded_at"))
                self._write_or_append(
                    spark,
                    self.file_audit_table,
                    "ingestion_file_audit",
                    typed_files_df,
                )
        except Exception as exc:
            logger.debug("No GCS file audit JSONL found at %s (%s)", files_glob,
                         exc)

        self._sync_acls_table(spark, batch_run_id, deleted_document_ids)
