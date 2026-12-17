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
"""Immutable configuration dataclasses, domain records, and YAML config loader."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import yaml

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SAFE_CATALOG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SAFE_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def validate_sql_identifier(
    value: str,
    label: str,
    allow_hyphens: bool = False,
) -> str:
    """Validates a catalog, namespace, or table name before SQL interpolation."""
    cleaned = (value or "").strip()
    pattern = _SAFE_CATALOG_RE if allow_hyphens else _SAFE_SQL_IDENT_RE
    if not pattern.match(cleaned):
        raise ValueError(
            f"Invalid {label}={value!r}; must match {pattern.pattern}.")
    return cleaned


@dataclass(frozen=True)
class ConfluenceSourceConfig:
    """Confluence connection, scope, batch cap, and ACL extraction config."""

    base_url: str
    explicit_email: str = ""
    space_key_filter: str = ""
    ancestor_page_id: str = ""
    page_ids: str = ""
    seed_page_ids: str = ""
    max_link_hops: int = 0
    max_discovered_pages: int = 5000
    max_docs_per_run: int = 0
    max_http_partitions: int = 8
    cql_page_size: int = 100
    max_stubs_per_partition: int = 250
    include_trashed: bool = True
    include_acls: bool = False
    api_version: str = "v2"
    auth_type: str = "basic"
    body_format: str = ""

    def __post_init__(self) -> None:
        if not self.base_url or not self.base_url.strip().startswith(
            ("http://", "https://")):
            raise ValueError(f"Invalid Confluence base_url={self.base_url!r}; "
                             "must start with 'https://' or 'http://'.")
        ver = self.api_version.strip().lower()
        valid_v1 = ("v1", "1", "datacenter", "dc", "server")
        valid_v2 = ("v2", "2", "cloud")
        if ver not in valid_v1 and ver not in valid_v2:
            raise ValueError(
                f"Invalid Confluence api_version={self.api_version!r}; "
                "expected 'v2' (Cloud) or 'v1' (Data Center / Server).")
        auth = self.auth_type.strip().lower()
        if auth not in ("basic", "bearer", "pat", "token"):
            raise ValueError(
                f"Invalid Confluence auth_type={self.auth_type!r}; "
                "expected 'basic' or 'bearer' ('pat').")
        self._validate_version_compatibility(ver, valid_v1, auth)
        self._validate_numeric_id_lists()

    def _validate_version_compatibility(self, ver: str, valid_v1: Tuple[str,
                                                                        ...],
                                        auth: str) -> None:
        fmt = self.body_format.strip().lower()
        if ver in valid_v1:
            if fmt == "atlas_doc_format":
                raise ValueError(
                    "Confluence REST API v1 (Data Center / Server) does not "
                    "support v2 body_format='atlas_doc_format'; "
                    "use 'view' or 'storage'.")
            if fmt and fmt not in ("view", "storage", "html", "xhtml"):
                raise ValueError(
                    f"Invalid Confluence v1 body_format={self.body_format!r}; "
                    "expected 'view' or 'storage'.")
            if not fmt:
                object.__setattr__(self, "body_format", "view")
            return

        if auth == "pat":
            raise ValueError(
                "Confluence REST API v2 (Cloud) does not support Data Center "
                "PAT auth_type='pat'; use 'basic'.")
        if fmt and fmt != "atlas_doc_format":
            raise ValueError(
                f"Confluence REST API v2 (Cloud) does not support v1 "
                f"body_format={self.body_format!r}; use 'atlas_doc_format'.")
        if not fmt:
            object.__setattr__(self, "body_format", "atlas_doc_format")

    def _validate_numeric_id_lists(self) -> None:
        for field_name, raw_val in (
            ("ancestor_page_id", self.ancestor_page_id),
            ("page_ids", self.page_ids),
            ("seed_page_ids", self.seed_page_ids),
        ):
            for tok in (raw_val or "").split(","):
                cleaned = tok.strip()
                if cleaned and not (cleaned.isascii() and cleaned.isdigit()):
                    raise ValueError(f"Invalid {field_name} token {cleaned!r}; "
                                     "Confluence page IDs must be numeric.")

    @property
    def normalized_base_url(self) -> str:
        return self.base_url.rstrip("/")

    @property
    def parsed_page_ids(self) -> List[str]:
        return [
            tok.strip()
            for tok in (self.page_ids or "").split(",")
            if tok.strip()
        ]

    @property
    def parsed_seed_page_ids(self) -> List[str]:
        return [
            tok.strip()
            for tok in (self.seed_page_ids or "").split(",")
            if tok.strip()
        ]

    @property
    def effective_max_link_hops(self) -> int:
        if self.max_link_hops > 0:
            return int(self.max_link_hops)
        return 1 if self.parsed_seed_page_ids else 0

    @property
    def has_explicit_or_seed_pages(self) -> bool:
        return bool(self.parsed_page_ids or self.parsed_seed_page_ids)

    @property
    def is_v1_api(self) -> bool:
        """Returns True when targeting Confluence Data Center REST API v1."""
        return self.api_version.strip().lower() in (
            "v1",
            "1",
            "datacenter",
            "dc",
            "server",
        )

    @property
    def is_bearer_auth(self) -> bool:
        """Returns True when using Personal Access Token Bearer auth."""
        return self.auth_type.strip().lower() in ("bearer", "pat", "token")

    @property
    def rest_api_prefix(self) -> str:
        """Returns `/rest/api` for Data Center v1 or `/wiki/rest/api` for v2."""
        return "/rest/api" if self.is_v1_api else "/wiki/rest/api"

    @property
    def resolved_body_format(self) -> str:
        """Resolves body format (`atlas_doc_format` v2, `view`/`storage` v1)."""
        fmt = self.body_format.strip().lower()
        if self.is_v1_api:
            if fmt in ("storage", "xhtml"):
                return "storage"
            return "view"
        return fmt or "atlas_doc_format"


@dataclass(frozen=True)
class HttpRateLimitConfig:
    """HTTP client rate-limiting, TLS verification, timeout, and retry config."""

    requests_per_sec_per_partition: float = 2.0
    max_retries: int = 5
    connect_timeout_seconds: int = 20
    read_timeout_seconds: int = 120
    proxy_url: str = ""
    ssl_cert_path: str = ""
    skip_ssl_verify: bool = False
    stream_chunk_bytes: int = 8 * 1024 * 1024

    @property
    def verify_setting(self) -> Union[bool, str]:
        if self.skip_ssl_verify:
            return False
        if self.ssl_cert_path and self.ssl_cert_path.strip():
            return self.ssl_cert_path.strip()
        return True


@dataclass(frozen=True)
class CredentialConfig:
    """Secret and credential resolution config (Google Cloud Secret Manager)."""

    secret_id: str = ""
    fallback_payload: str = field(default="", repr=False)


@dataclass(frozen=True)
class FilterTuningConfig:
    """File and title exclusion config (exact names, globs, and regex)."""

    raw_exclude_patterns: str = ""


@dataclass(frozen=True)
class GcsSinkConfig:
    """Cloud Storage sink and audit verbosity configuration."""

    bucket_name: str
    root_prefix: str = "raw/confluence"
    skip_unchanged_attachment_versions: bool = True
    write_metadata_sidecar: bool = True
    resumable_threshold_bytes: int = 8 * 1024 * 1024
    audit_log_mode: str = "ALL"

    @property
    def normalized_prefix(self) -> str:
        return self.root_prefix.strip("/")

    @property
    def only_log_failures(self) -> bool:
        return self.audit_log_mode.strip().upper() == "FAILURES_ONLY"


@dataclass(frozen=True)
class WatermarkConfig:
    """Incremental high-water mark persistence and backfill configuration."""

    pipeline_name: str = "confluence_to_gcs"
    lookback_minutes: int = 10
    full_refresh: bool = False
    modified_since_override: str = ""


@dataclass(frozen=True)
class IcebergGovernanceConfig:
    """Optional Lakehouse Iceberg REST Catalog governance table config."""

    warehouse_uri: str = ""
    catalog_name: str = "lakehouse_catalog"
    catalog_type: str = "rest"
    gcp_project_id: str = ""
    governance_namespace: str = "governance"
    sync_governance_tables: bool = False

    def __post_init__(self) -> None:
        if self.sync_governance_tables and self.warehouse_uri.strip():
            validate_sql_identifier(
                self.catalog_name,
                "catalog_name",
                allow_hyphens=True,
            )
            validate_sql_identifier(
                self.governance_namespace,
                "governance_namespace",
                allow_hyphens=False,
            )

    @property
    def uses_rest_catalog(self) -> bool:
        return self.catalog_type.strip().lower() == "rest"


@dataclass(frozen=True)
class AclGrantRecord:
    """Per-document ACL grant tracking inheritance vs. explicit overrides."""

    document_id: str
    container_key: str
    principal_type: str
    principal_id: str
    is_inherited: bool
    role: str = "read"


@dataclass(frozen=True)
class DiscoveredDocumentStub:
    """Lightweight document stub emitted during Stage 1 distributed discovery."""

    document_id: str
    container_key: str
    content_type: str
    status: str
    version_number: int
    last_modified_at_iso: str = ""


@dataclass(frozen=True)
class AttachmentDescriptor:
    """Attachment metadata associated with a hydrated Confluence document."""

    attachment_id: str
    title: str
    media_type: str
    version: str
    download_url: str


@dataclass(frozen=True)
class HydratedDocument:
    """Hydrated Confluence document payload, attachments, links, and ACLs."""

    document_id: str
    container_id: str
    container_key: str
    content_type: str
    title: str
    status: str
    version_number: int
    author_id: str
    parent_id_opt: Optional[str]
    ancestor_ids: List[str]
    ancestor_titles: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    acl_principals: List[str] = field(default_factory=list)
    acl_grants: List[AclGrantRecord] = field(default_factory=list)
    raw_ast_json: str = "{}"
    markdown_body: str = ""
    html_body: str = ""
    content_format: str = "markdown"
    attachments: List[AttachmentDescriptor] = field(default_factory=list)
    outbound_links: List[Dict[str, Any]] = field(default_factory=list)
    source_webui_url: str = ""
    created_at_iso: str = "1970-01-01T00:00:00Z"
    last_modified_at_iso: str = "1970-01-01T00:00:00Z"


@dataclass(frozen=True)
class AuditEventRecord:
    """Per-document audit record written to `<prefix>/_audit/files/`."""

    batch_run_id: str
    document_id: str
    container_key: str
    title: str
    version_number: int
    status: str
    attachments_uploaded: int
    error_message: str
    last_modified_at_iso: str
    recorded_at_iso: str


@dataclass(frozen=True)
class PipelineConfig:
    """Resolved end-to-end Confluence ingestion pipeline configuration."""

    pipeline_name: str
    gcp_project_id: str
    source: ConfluenceSourceConfig
    http: HttpRateLimitConfig
    credentials: CredentialConfig
    filters: FilterTuningConfig
    gcs_sink: GcsSinkConfig
    watermark: WatermarkConfig
    iceberg: Optional[IcebergGovernanceConfig] = None


def _coerce_override_value(raw_value: str) -> Any:
    """Coerces CLI `--set key=value` string values into typed YAML primitives."""
    lower = raw_value.strip().lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "none"):
        return None
    try:
        return int(raw_value)
    except ValueError:
        pass
    try:
        return float(raw_value)
    except ValueError:
        pass
    return raw_value


def _expand_env_placeholders(obj: Any) -> Any:
    """Recursively expands `${ENV_VAR}` placeholders from `os.environ`."""
    if isinstance(obj, dict):
        return {k: _expand_env_placeholders(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_placeholders(item) for item in obj]
    if isinstance(obj, str):
        return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)),
                               obj)
    return obj


def _apply_dot_override(root: Dict[str, Any], key_path: str,
                        value: Any) -> None:
    parts = [p.strip() for p in key_path.split(".") if p.strip()]
    if not parts:
        raise ValueError(f"Empty override key path: {key_path!r}")
    cursor: Dict[str, Any] = root
    for segment in parts[:-1]:
        existing = cursor.get(segment)
        if not isinstance(existing, dict):
            existing = {}
            cursor[segment] = existing
        cursor = existing
    cursor[parts[-1]] = value


def _read_yaml_text(config_path: str) -> str:
    """Reads YAML text from a local file or a `gs://` Cloud Storage URI."""
    trimmed = config_path.strip()
    if trimmed.startswith("gs://"):
        import urllib.parse

        from confluence_ingestion.core.credentials import (
            GcpMetadataTokenProvider,)
        from confluence_ingestion.core.http_client import RateLimitedHttpClient

        without_scheme = trimmed[5:]
        bucket, _, obj_key = without_scheme.partition("/")
        if not bucket or not obj_key:
            raise ValueError(f"Invalid GCS config URI: {config_path!r}")
        token = GcpMetadataTokenProvider().fetch_access_token()
        enc_key = urllib.parse.quote(obj_key, safe="")
        url = (
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc_key}"
            "?alt=media")
        resp = RateLimitedHttpClient.for_gcp_api().execute_request_with_retry(
            method="GET",
            url=url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=(10, 30),
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to read config YAML from {trimmed} "
                               f"(HTTP {resp.status_code}): {resp.text[:250]}")
        return resp.text

    path = Path(trimmed).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {trimmed}")
    return path.read_text(encoding="utf-8")


def _to_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "y")


def load_pipeline_config(
    config_path: str,
    overrides: Optional[Sequence[str]] = None,
) -> PipelineConfig:
    """Loads, expands, applies CLI overrides, and validates `PipelineConfig`."""
    raw_yaml = yaml.safe_load(_read_yaml_text(config_path)) or {}
    if not isinstance(raw_yaml, dict):
        raise ValueError("Top-level configuration YAML must be a mapping.")

    data: Dict[str, Any] = _expand_env_placeholders(raw_yaml)
    for item in overrides or []:
        if "=" not in item:
            raise ValueError(
                f"Invalid --set override {item!r}; expected 'key.path=value'.")
        key_path, raw_val = item.split("=", 1)
        _apply_dot_override(data, key_path, _coerce_override_value(raw_val))

    pipeline_sec: Dict[str, Any] = dict(data.get("pipeline") or {})
    env_sec: Dict[str, Any] = dict(data.get("env") or {})
    src: Dict[str, Any] = dict(data.get("source") or {})
    http_sec: Dict[str, Any] = dict(src.get("http") or {})
    gov_sec: Dict[str, Any] = dict(src.get("governance") or {})
    cred_sec: Dict[str, Any] = dict(data.get("credentials") or {})
    sink_sec: Dict[str, Any] = dict(data.get("sink") or {})
    gcs_sec: Dict[str, Any] = dict(sink_sec.get("gcs") or {})
    ice_sec: Dict[str, Any] = dict(sink_sec.get("iceberg") or {})

    pipeline_name = str(
        pipeline_sec.get("name", "confluence_to_gcs") or "confluence_to_gcs")
    gcp_project_id = str(env_sec.get("gcp_project_id", "") or "")
    bucket_name = str(gcs_sec.get("bucket", "") or "").strip()
    if not bucket_name:
        raise ValueError("Required config field 'sink.gcs.bucket' is empty.")

    source_cfg = ConfluenceSourceConfig(
        base_url=str(src.get("base_url", "") or ""),
        explicit_email=str(src.get("explicit_email", "") or ""),
        space_key_filter=str(src.get("space_key_filter", "") or ""),
        ancestor_page_id=str(src.get("ancestor_page_id", "") or ""),
        page_ids=str(src.get("page_ids", "") or ""),
        seed_page_ids=str(src.get("seed_page_ids", "") or ""),
        max_link_hops=int(src.get("max_link_hops", 0) or 0),
        max_discovered_pages=int(src.get("max_discovered_pages", 5000) or 5000),
        max_docs_per_run=int(src.get("max_docs_per_run", 0) or 0),
        max_http_partitions=int(src.get("max_http_partitions", 8) or 8),
        cql_page_size=int(src.get("cql_page_size", 100) or 100),
        max_stubs_per_partition=int(
            src.get("max_stubs_per_partition", 250) or 250),
        include_trashed=_to_bool(src.get("include_trashed"), default=True),
        include_acls=_to_bool(src.get("include_acls"), default=False),
        api_version=str(src.get("api_version", "v2") or "v2"),
        auth_type=str(src.get("auth_type", "basic") or "basic"),
        body_format=str(src.get("body_format", "") or ""),
    )
    http_cfg = HttpRateLimitConfig(
        requests_per_sec_per_partition=float(
            http_sec.get("requests_per_sec_per_partition", 2.0)),
        max_retries=int(http_sec.get("max_retries", 5)),
        connect_timeout_seconds=int(http_sec.get("connect_timeout_seconds",
                                                 20)),
        read_timeout_seconds=int(http_sec.get("read_timeout_seconds", 120)),
        proxy_url=str(http_sec.get("proxy_url", "") or ""),
        ssl_cert_path=str(http_sec.get("ssl_cert_path", "") or ""),
        skip_ssl_verify=_to_bool(http_sec.get("skip_ssl_verify"),
                                 default=False),
        stream_chunk_bytes=int(
            http_sec.get("stream_chunk_bytes", 8 * 1024 * 1024)),
    )
    secret_id = str(
        cred_sec.get("secret_id", "") or src.get("secret_id", "") or "")
    cred_cfg = CredentialConfig(
        secret_id=secret_id,
        fallback_payload=str(cred_sec.get("fallback_payload", "") or ""),
    )
    filter_cfg = FilterTuningConfig(raw_exclude_patterns=str(
        src.get("exclude_patterns", "") or ""),)
    gcs_cfg = GcsSinkConfig(
        bucket_name=bucket_name,
        root_prefix=str(gcs_sec.get("prefix", "raw/confluence")),
        audit_log_mode=str(gov_sec.get("audit_log_mode", "ALL")),
        write_metadata_sidecar=_to_bool(src.get("write_metadata_sidecar"),
                                        default=True),
        skip_unchanged_attachment_versions=_to_bool(
            src.get("skip_unchanged_attachment_versions"), default=True),
    )
    wm_cfg = WatermarkConfig(
        pipeline_name=pipeline_name,
        lookback_minutes=int(src.get("lookback_minutes", 10)),
        full_refresh=_to_bool(src.get("full_refresh"), default=False),
        modified_since_override=str(src.get("modified_since", "") or ""),
    )

    sync_gov = _to_bool(gov_sec.get("sync_governance_tables"), default=False)
    warehouse_uri = str(ice_sec.get("warehouse_uri", "") or "").strip()
    iceberg_cfg: Optional[IcebergGovernanceConfig] = None
    if sync_gov and warehouse_uri:
        iceberg_cfg = IcebergGovernanceConfig(
            warehouse_uri=warehouse_uri,
            catalog_name=str(
                ice_sec.get("catalog_name") or
                env_sec.get("iceberg_catalog_name") or "lakehouse_catalog"),
            catalog_type=str(ice_sec.get("catalog_type", "rest") or "rest"),
            gcp_project_id=gcp_project_id,
            governance_namespace=str(
                ice_sec.get("namespace", "governance") or "governance"),
            sync_governance_tables=True,
        )

    return PipelineConfig(
        pipeline_name=pipeline_name,
        gcp_project_id=gcp_project_id,
        source=source_cfg,
        http=http_cfg,
        credentials=cred_cfg,
        filters=filter_cfg,
        gcs_sink=gcs_cfg,
        watermark=wm_cfg,
        iceberg=iceberg_cfg,
    )
