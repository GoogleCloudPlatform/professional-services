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

"""Cloud Monitoring PromQL metric discovery and local/UTC scheduling time tools."""

import datetime
import re
from typing import Any
from zoneinfo import ZoneInfo

from google.auth.exceptions import GoogleAuthError
import requests

from ..config import get_local_timezone
from ..gcp_client import GcpApiError, get_session, parse_gcp_error
from ..validators import (
    metric_type_to_promql,
    metric_type_to_promql_variants,
    resolve_project_id,
    sanitize_metadata_text,
)

MONITORING_API_BASE = "https://monitoring.googleapis.com/v3"
METRIC_DESCRIPTOR_PAGE_SIZE = 10000
MAX_METRIC_DESCRIPTOR_PAGES = 20
MAX_RETURNED_METRICS = 15

_DEFAULT_METRIC_PREFIXES = (
    "cloudsql.googleapis.com/",
    "loadbalancing.googleapis.com/",
    "compute.googleapis.com/",
)
_SERVICE_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "cloudsql": ("cloudsql.googleapis.com/",),
    "sql": ("cloudsql.googleapis.com/",),
    "postgres": ("cloudsql.googleapis.com/",),
    "mysql": ("cloudsql.googleapis.com/",),
    "loadbalancing": ("loadbalancing.googleapis.com/",),
    "lb": ("loadbalancing.googleapis.com/",),
    "alb": ("loadbalancing.googleapis.com/",),
    "http": ("loadbalancing.googleapis.com/", "prometheus.googleapis.com/"),
    "compute": ("compute.googleapis.com/",),
    "gce": ("compute.googleapis.com/",),
    "mig": ("compute.googleapis.com/",),
    "gke": ("container.googleapis.com/",),
    "container": ("container.googleapis.com/",),
    "kubernetes": ("kubernetes.io/",),
    "prometheus": ("prometheus.googleapis.com/",),
    "gmp": ("prometheus.googleapis.com/",),
    "prom": ("prometheus.googleapis.com/",),
}


def get_current_time() -> dict[str, Any]:
    """Retrieves current UTC and IANA-resolved local timestamps for cron scheduling."""
    now_utc = datetime.datetime.now(datetime.UTC)
    tz_name = get_local_timezone()
    now_local = now_utc.astimezone(ZoneInfo(tz_name))
    return {
        "status": "success",
        "utc_time": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "local_time": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "local_timezone": tz_name,
    }


def _stem_metric_token(token: str) -> str:
    if len(token) >= 5 and token.endswith("ies"):
        return token[:-3]
    if len(token) >= 5 and token.endswith("y"):
        return token[:-1]
    if len(token) >= 5 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _build_metric_descriptor_filters(query: str) -> list[str]:
    if not query or not query.strip():
        return [f'metric.type = starts_with("{p}")' for p in _DEFAULT_METRIC_PREFIXES]
    tokens = [t.strip().lower() for t in query.split() if t.strip()]
    matched_domains = sorted(
        {
            prefix
            for tok in tokens
            if tok in _SERVICE_DOMAIN_HINTS
            for prefix in _SERVICE_DOMAIN_HINTS[tok]
        }
    )
    if matched_domains:
        return [f'metric.type = starts_with("{p}")' for p in matched_domains]

    safe_substrings: list[str] = []
    for tok in tokens:
        cleaned = re.sub(r"[^a-z0-9_./:-]+", "", tok)
        if len(cleaned) >= 2:
            stemmed = _stem_metric_token(cleaned)
            if stemmed not in safe_substrings:
                safe_substrings.append(stemmed)
    if safe_substrings:
        return [f'metric.type = has_substring("{sub}")' for sub in safe_substrings[:3]]
    return [""]


def _token_matches_haystack(token: str, haystack: str) -> bool:
    if token in haystack:
        return True
    stemmed = _stem_metric_token(token)
    return bool(stemmed and stemmed in haystack)


def _fetch_filtered_metric_descriptors(
    session: Any,
    url: str,
    server_filter: str,
    tokens: list[str],
    *,
    seen_types: set[str],
    max_pages: int = MAX_METRIC_DESCRIPTOR_PAGES,
    max_results: int = MAX_RETURNED_METRICS,
) -> tuple[list[dict[str, Any]], int]:
    filtered: list[dict[str, Any]] = []
    pages_fetched = 0
    if max_results <= 0 or max_pages <= 0:
        return filtered, pages_fetched
    next_page_token = ""
    for _ in range(max_pages):
        params: dict[str, Any] = {"pageSize": METRIC_DESCRIPTOR_PAGE_SIZE}
        if server_filter:
            params["filter"] = server_filter
        if next_page_token:
            params["pageToken"] = next_page_token
        response = session.get(url, params=params)
        pages_fetched += 1
        if response.status_code != 200:
            err = parse_gcp_error(response)
            raise GcpApiError(
                f"Failed to list metric descriptors: {err.summary()}",
                error_code="MONITORING_API_ERROR",
                http_status=err.http_status,
                gcp_status=err.status,
                reasons=err.reasons,
            )
        payload = response.json() if response.text else {}
        for descriptor in payload.get("metricDescriptors") or []:
            m_type = str(descriptor.get("type") or "")
            if not m_type or m_type in seen_types:
                continue
            m_desc = str(descriptor.get("description") or "")
            labels = [
                lbl["key"]
                for lbl in (descriptor.get("labels") or [])
                if isinstance(lbl, dict) and lbl.get("key")
            ]
            haystack = f"{m_type.lower()} {m_desc.lower()} {' '.join(labels).lower()}"
            if tokens:
                if not all(_token_matches_haystack(t, haystack) for t in tokens):
                    continue
            elif not m_type.startswith(_DEFAULT_METRIC_PREFIXES):
                continue

            seen_types.add(m_type)
            value_type = str(descriptor.get("valueType") or "DOUBLE")
            item: dict[str, Any] = {
                "metric_type": m_type,
                "promql_metric_name": metric_type_to_promql(m_type, value_type=value_type),
                "metric_kind": str(descriptor.get("metricKind") or "GAUGE"),
                "value_type": value_type,
                "labels": labels,
                "description": sanitize_metadata_text(m_desc, 300),
            }
            dist_variants = metric_type_to_promql_variants(m_type, value_type=value_type)
            if dist_variants:
                item["promql_distribution_metrics"] = dist_variants
            filtered.append(item)
            if len(filtered) >= max_results:
                return filtered, pages_fetched

        next_page_token = str(payload.get("nextPageToken") or "")
        if not next_page_token:
            break
    return filtered, pages_fetched


def get_available_metrics(project_id: str = "", query: str = "") -> dict[str, Any]:
    """
    Lists Cloud Monitoring & GMP metric descriptors enriched with valid PromQL selectors.
    Issues single-clause server filters (Cloud Monitoring forbids OR across metric.type)
    and falls back to a full paginated scan whenever filtered queries yield zero results.
    """
    try:
        resolved_project = resolve_project_id(project_id)
        url = f"{MONITORING_API_BASE}/projects/{resolved_project}/metricDescriptors"
        server_filters = _build_metric_descriptor_filters(query)
        tokens = [t for t in (query or "").lower().split() if t]
        session = get_session()

        metrics: list[dict[str, Any]] = []
        seen_types: set[str] = set()
        remaining_pages = MAX_METRIC_DESCRIPTOR_PAGES
        for idx, server_filter in enumerate(server_filters):
            remaining_results = MAX_RETURNED_METRICS - len(metrics)
            if remaining_results <= 0 or remaining_pages <= 0:
                break
            remaining_filters = len(server_filters) - idx
            filter_page_budget = max(1, remaining_pages // remaining_filters)
            batch, pages_used = _fetch_filtered_metric_descriptors(
                session,
                url,
                server_filter,
                tokens,
                seen_types=seen_types,
                max_pages=filter_page_budget,
                max_results=remaining_results,
            )
            metrics.extend(batch)
            remaining_pages -= pages_used

        if not metrics and any(server_filters) and tokens:
            metrics, _ = _fetch_filtered_metric_descriptors(
                session,
                url,
                "",
                tokens,
                seen_types=seen_types,
                max_pages=MAX_METRIC_DESCRIPTOR_PAGES,
                max_results=MAX_RETURNED_METRICS,
            )
        return {"status": "success", "metrics": metrics, "count": len(metrics)}
    except (
        ValueError,
        GcpApiError,
        GoogleAuthError,
        requests.RequestException,
    ) as exc:
        code = getattr(
            exc, "error_code", "INVALID_ARGUMENT" if isinstance(exc, ValueError) else "MONITORING_ERROR"
        )
        return {"status": "error", "error_code": code, "message": str(exc), "metrics": [], "count": 0}
