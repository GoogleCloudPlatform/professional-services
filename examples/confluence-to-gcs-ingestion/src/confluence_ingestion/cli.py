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
"""Command-line entrypoint for distributed Confluence-to-GCS Spark ingestion."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any, Dict, Optional, Sequence

from confluence_ingestion.core.config import (
    PipelineConfig,
    load_pipeline_config,
)
from confluence_ingestion.spark.iceberg_governance import BIGLAKE_REST_URI
from confluence_ingestion.spark.runner import ConfluenceSparkRunner


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configures structured stdout logging for driver and executor tasks."""
    pkg_logger = logging.getLogger("confluence_ingestion")
    if not pkg_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        handler.setFormatter(formatter)
        pkg_logger.addHandler(handler)
        pkg_logger.propagate = False
    pkg_logger.setLevel(level)
    return pkg_logger


def build_spark_conf(cfg: PipelineConfig) -> Dict[str, str]:
    """Builds optional Lakehouse Iceberg REST Catalog Spark configs."""
    if cfg.iceberg is None or not cfg.iceberg.sync_governance_tables:
        return {}
    cat = cfg.iceberg.catalog_name
    conf: Dict[str, str] = {
        f"spark.sql.catalog.{cat}":
            "org.apache.iceberg.spark.SparkCatalog",
        f"spark.sql.catalog.{cat}.type":
            cfg.iceberg.catalog_type,
        f"spark.sql.catalog.{cat}.warehouse":
            cfg.iceberg.warehouse_uri.rstrip("/"),
        f"spark.sql.catalog.{cat}.io-impl":
            ("org.apache.iceberg.gcp.gcs.GCSFileIO"),
    }
    if cfg.iceberg.uses_rest_catalog:
        conf[f"spark.sql.catalog.{cat}.uri"] = BIGLAKE_REST_URI
        conf[f"spark.sql.catalog.{cat}.header.X-Iceberg-Access-Delegation"] = (
            "vended-credentials")
        conf[f"spark.sql.catalog.{cat}.rest.auth.type"] = (
            "org.apache.iceberg.gcp.auth.GoogleAuthManager")
        if cfg.iceberg.gcp_project_id:
            conf[f"spark.sql.catalog.{cat}.header.x-goog-user-project"] = (
                cfg.iceberg.gcp_project_id)
    return conf


def _build_dry_run_summary(cfg: PipelineConfig) -> Dict[str, Any]:
    return {
        "pipeline_name": cfg.pipeline_name,
        "gcp_project_id": cfg.gcp_project_id,
        "source": {
            "base_url": cfg.source.normalized_base_url,
            "api_version": cfg.source.api_version,
            "auth_type": cfg.source.auth_type,
            "body_format": cfg.source.resolved_body_format,
            "space_key_filter": cfg.source.space_key_filter,
            "ancestor_page_id": cfg.source.ancestor_page_id,
            "page_ids": cfg.source.page_ids,
            "seed_page_ids": cfg.source.seed_page_ids,
            "max_link_hops": cfg.source.effective_max_link_hops,
            "include_acls": cfg.source.include_acls,
            "include_trashed": cfg.source.include_trashed,
            "max_docs_per_run": cfg.source.max_docs_per_run,
            "max_http_partitions": cfg.source.max_http_partitions,
        },
        "credentials": {
            "secret_id": cfg.credentials.secret_id,
            "has_fallback_payload": bool(cfg.credentials.fallback_payload),
        },
        "sink": {
            "gcs_bucket":
                cfg.gcs_sink.bucket_name,
            "gcs_prefix":
                cfg.gcs_sink.normalized_prefix,
            "write_metadata_sidecar":
                cfg.gcs_sink.write_metadata_sidecar,
            "iceberg_governance_enabled":
                bool(cfg.iceberg and cfg.iceberg.sync_governance_tables),
        },
        "watermark": {
            "full_refresh": cfg.watermark.full_refresh,
            "lookback_minutes": cfg.watermark.lookback_minutes,
            "modified_since_override": cfg.watermark.modified_since_override,
        },
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parses CLI arguments for the Confluence ingestion driver."""
    parser = argparse.ArgumentParser(description=(
        "Distributed Apache Spark connector for Atlassian Confluence "
        "(Cloud v2 & Data Center v1) to Google Cloud Storage."))
    parser.add_argument(
        "--config",
        required=True,
        help="Local path or gs:// URI to the YAML pipeline configuration.",
    )
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        dest="overrides",
        help=("Override a YAML field using dot notation (repeatable), e.g. "
              "--set source.full_refresh=true --set sink.gcs.prefix=raw/test"),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and print resolved JSON without Spark.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Validates config and runs `ConfluenceSparkRunner`."""
    args = parse_args(argv)
    configure_logging(getattr(logging, args.log_level, logging.INFO))
    cfg = load_pipeline_config(args.config, overrides=args.overrides)

    if args.dry_run:
        print(json.dumps(_build_dry_run_summary(cfg), indent=2))
        return 0

    from pyspark.sql import SparkSession

    builder = SparkSession.builder.appName(
        f"confluence-to-gcs-{cfg.pipeline_name}")
    for key, val in build_spark_conf(cfg).items():
        builder = builder.config(key, val)
    spark = builder.getOrCreate()

    runner = ConfluenceSparkRunner.from_pipeline_config(cfg)
    runner.run(spark)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
