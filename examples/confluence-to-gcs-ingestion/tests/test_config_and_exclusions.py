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
"""Unit tests for configuration validation, YAML loading, and exclusion rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from confluence_ingestion.cli import build_spark_conf, main as cli_main
from confluence_ingestion.core.config import (
    ConfluenceSourceConfig,
    CredentialConfig,
    FilterTuningConfig,
    IcebergGovernanceConfig,
    load_pipeline_config,
    validate_sql_identifier,
)
from confluence_ingestion.core.exclusion_policy import GlobRegexExclusionPolicy


def test_cross_version_config_guards_and_numeric_id_validation() -> None:
    with pytest.raises(ValueError, match="does not support v1 body_format"):
        ConfluenceSourceConfig(
            base_url="https://acme.atlassian.net",
            api_version="v2",
            body_format="view",
        )
    with pytest.raises(ValueError, match="does not support Data Center PAT"):
        ConfluenceSourceConfig(
            base_url="https://acme.atlassian.net",
            api_version="v2",
            auth_type="pat",
        )
    with pytest.raises(ValueError, match="does not support v2 body_format"):
        ConfluenceSourceConfig(
            base_url="https://confluence.example.internal",
            api_version="v1",
            body_format="atlas_doc_format",
        )
    with pytest.raises(ValueError, match="Invalid Confluence api_version"):
        ConfluenceSourceConfig(
            base_url="https://confluence.example.internal",
            api_version="v3",
        )
    with pytest.raises(ValueError, match="Confluence page IDs must be numeric"):
        ConfluenceSourceConfig(
            base_url="https://acme.atlassian.net",
            ancestor_page_id="12345 OR 1=1",
        )
    with pytest.raises(ValueError, match="must start with"):
        ConfluenceSourceConfig(base_url="ftp://invalid.example.com")


def test_credential_repr_redacts_fallback_payload() -> None:
    cred = CredentialConfig(secret_id="",
                            fallback_payload="super-secret-api-token")
    assert "super-secret-api-token" not in repr(cred)


def test_sql_identifier_validation_blocks_injection() -> None:
    assert (validate_sql_identifier("my-catalog-1",
                                    "catalog",
                                    allow_hyphens=True) == "my-catalog-1")
    assert validate_sql_identifier("governance", "namespace") == "governance"
    with pytest.raises(ValueError, match="Invalid"):
        IcebergGovernanceConfig(
            warehouse_uri="gs://bucket",
            catalog_name="bad; DROP TABLE x",
            sync_governance_tables=True,
        )
    with pytest.raises(ValueError, match="Invalid"):
        IcebergGovernanceConfig(
            warehouse_uri="gs://bucket",
            catalog_name="good_cat",
            governance_namespace="gov; --",
            sync_governance_tables=True,
        )


def test_exclusion_policy_exact_glob_and_regex() -> None:
    policy = GlobRegexExclusionPolicy(
        FilterTuningConfig(
            raw_exclude_patterns="secret.pdf,*.tmp,~*,regex:^Draft_.*"))
    assert policy.has_rules is True
    assert policy.is_excluded("secret.pdf")
    assert policy.is_excluded("notes.TMP")
    assert policy.is_excluded("~lockfile")
    assert policy.is_excluded("Draft_Design.md")
    assert not policy.is_excluded("Final_Design.md")


def test_load_pipeline_config_overrides_and_cli_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TEST_PROJECT_ID", "demo-proj-123")
    cfg_file = tmp_path / "pipeline.yaml"
    cfg_file.write_text(
        """
pipeline:
  name: confluence_demo
env:
  gcp_project_id: "${TEST_PROJECT_ID}"
source:
  base_url: "https://example.atlassian.net"
  api_version: "v2"
  include_acls: false
  governance:
    sync_governance_tables: true
credentials:
  secret_id: "projects/${TEST_PROJECT_ID}/secrets/confluence-token/versions/latest"
sink:
  gcs:
    bucket: "demo-bucket"
    prefix: "raw/confluence"
  iceberg:
    catalog_name: "demo-catalog"
    warehouse_uri: "gs://demo-catalog"
    namespace: "governance"
""",
        encoding="utf-8",
    )

    cfg = load_pipeline_config(
        str(cfg_file),
        overrides=[
            "source.include_acls=true",
            "source.max_docs_per_run=25",
            "sink.gcs.prefix=raw/override",
        ],
    )
    assert cfg.gcp_project_id == "demo-proj-123"
    assert cfg.source.include_acls is True
    assert cfg.source.max_docs_per_run == 25
    assert cfg.gcs_sink.normalized_prefix == "raw/override"
    spark_conf = build_spark_conf(cfg)
    assert (spark_conf["spark.sql.catalog.demo-catalog.warehouse"] ==
            "gs://demo-catalog")

    rc = cli_main([
        "--config",
        str(cfg_file),
        "--set",
        "source.full_refresh=true",
        "--dry-run",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pipeline_name"] == "confluence_demo"
    assert payload["watermark"]["full_refresh"] is True
    assert payload["sink"]["iceberg_governance_enabled"] is True
