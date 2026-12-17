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
"""Unit tests for Spark 4.0 DataSource V2 options, commits, and metrics."""

from __future__ import annotations

from confluence_ingestion.core.config import (
    ConfluenceSourceConfig,
    CredentialConfig,
    DiscoveredDocumentStub,
    FilterTuningConfig,
    GcsSinkConfig,
    HttpRateLimitConfig,
)
from confluence_ingestion.spark.datasource import (
    ConfluenceGcsDataSourceWriter,
    ConfluencePythonDataSource,
    ConfluencePythonDataSourceReader,
    PartitionWriteCommitMessage,
    read_committed_batch_summary,
    record_committed_batch_summary,
)
from confluence_ingestion.spark.runner import ConfluenceSparkRunner


def test_datasource_v2_options_round_trip() -> None:
    src_cfg = ConfluenceSourceConfig(
        base_url="https://confluence.example.internal/confluence",
        api_version="v1",
        auth_type="bearer",
        body_format="view",
        seed_page_ids="1000,1001",
        max_link_hops=2,
        include_acls=True,
    )
    gcs_cfg = GcsSinkConfig(
        bucket_name="bkt-1",
        root_prefix="raw/conf",
        write_metadata_sidecar=False,
        skip_unchanged_attachment_versions=False,
        audit_log_mode="FAILURES_ONLY",
    )
    opts = ConfluencePythonDataSource.build_options(
        source_config=src_cfg,
        http_tuning=HttpRateLimitConfig(requests_per_sec_per_partition=4.0),
        cred_config=CredentialConfig(
            secret_id="projects/p/secrets/s/versions/1"),
        filter_config=FilterTuningConfig(raw_exclude_patterns="*.tmp"),
        gcs_config=gcs_cfg,
        watermark_iso="2026-10-01T00:00:00Z",
        batch_run_id="batch-123",
        planned_slices=[("PLAT", "type = page", "2026-10-01T00:00:00Z")],
    )

    reader = ConfluencePythonDataSourceReader(opts)
    rebuilt_src, rebuilt_http, rebuilt_cred = reader._build_configs()
    assert rebuilt_src.is_v1_api is True
    assert rebuilt_src.is_bearer_auth is True
    assert rebuilt_src.resolved_body_format == "view"
    assert rebuilt_src.parsed_seed_page_ids == ["1000", "1001"]
    assert rebuilt_src.max_link_hops == 2
    assert rebuilt_src.include_acls is True
    assert rebuilt_http.requests_per_sec_per_partition == 4.0
    assert rebuilt_cred.secret_id == "projects/p/secrets/s/versions/1"

    partitions = reader.partitions()
    assert len(partitions) == 1
    assert partitions[0].value == (
        "PLAT",
        "type = page",
        "2026-10-01T00:00:00Z",
    )

    writer = ConfluenceGcsDataSourceWriter(opts)
    rebuilt_gcs = writer._build_gcs_config()
    assert rebuilt_gcs.bucket_name == "bkt-1"
    assert rebuilt_gcs.write_metadata_sidecar is False
    assert rebuilt_gcs.skip_unchanged_attachment_versions is False
    assert rebuilt_gcs.only_log_failures is True


def test_commit_summary_round_trip_and_runner_metric_reduction() -> None:
    batch_id = "test-commit-batch-001"
    msgs = [
        PartitionWriteCommitMessage(
            copied_count=4,
            excluded_count=1,
            failed_count=0,
            attachments_count=2,
            max_mod_str="2026-10-20 12:00:00",
        ),
        PartitionWriteCommitMessage(
            copied_count=6,
            excluded_count=0,
            failed_count=0,
            attachments_count=3,
            max_mod_str="2026-10-21 09:30:00",
        ),
    ]
    record_committed_batch_summary(batch_id, msgs, gcs_config=None)
    rows = read_committed_batch_summary(batch_id, gcs_config=None)
    assert len(rows) == 2

    deleted = [
        DiscoveredDocumentStub(
            document_id="999",
            container_key="ENG",
            content_type="page",
            status="DELETED",
            version_number=2,
            last_modified_at_iso="2026-10-22T08:15:00Z",
        )
    ]
    metrics = ConfluenceSparkRunner.reduce_partition_rows(rows, deleted)
    assert metrics.copied_count == 10
    assert metrics.excluded_count == 1
    assert metrics.deleted_count == 1
    assert metrics.failed_count == 0
    assert metrics.attachments_count == 5
    assert metrics.max_modified_iso == "2026-10-22 08:15:00"
    assert metrics.deleted_document_ids == ("999",)
