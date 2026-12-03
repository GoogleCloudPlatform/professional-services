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

"""Cloud Asset Inventory resource discovery and Cloud SQL HA inspection tools."""

import logging
from typing import Any

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from google.cloud import asset_v1
import requests

from ..gcp_client import GcpApiError, build_sdk_client, get_session, parse_gcp_error
from ..validators import (
    extract_project_from_resource,
    parse_resource_uri,
    resolve_project_id,
    sanitize_metadata_text,
    validate_gcp_resource_id,
)

logger = logging.getLogger("chaos_agent")

SQLADMIN_API_BASE = "https://sqladmin.googleapis.com/v1"
MAX_ASSET_PAGE_SIZE = 100
MAX_EMPTY_ASSET_PAGES = 10
_CLOUDSQL_ASSET_TYPES = frozenset(
    {"sqladmin.googleapis.com/Instance", "cloudsql.googleapis.com/Instance"}
)


def _get_asset_client(
    quota_project_id: str | None = None,
) -> asset_v1.AssetServiceClient:
    """Returns an AssetServiceClient configured via the shared SDK client factory."""
    return build_sdk_client(asset_v1.AssetServiceClient, quota_project_id=quota_project_id)


def fetch_cloudsql_availability_type(
    project_id: str, instance_id: str, session: Any = None
) -> str:
    """Queries Cloud SQL Admin API for settings.availabilityType ('REGIONAL' vs 'ZONAL')."""
    safe_project = resolve_project_id(project_id)
    safe_instance = validate_gcp_resource_id(instance_id, "instance_id")
    active_session = session or get_session()
    url = f"{SQLADMIN_API_BASE}/projects/{safe_project}/instances/{safe_instance}"
    resp = active_session.get(url)
    if resp.status_code == 200:
        body = resp.json() if resp.text else {}
        return str((body.get("settings") or {}).get("availabilityType") or "UNKNOWN")
    err = parse_gcp_error(resp)
    raise GcpApiError(
        f"Cloud SQL Admin API failed for '{safe_instance}' in '{safe_project}': {err.summary()}",
        error_code="CLOUDSQL_API_ERROR",
        http_status=err.http_status,
        gcp_status=err.status,
        reasons=err.reasons,
    )


def _is_cloudsql_instance(asset_type: str, resource_name: str) -> bool:
    if asset_type in _CLOUDSQL_ASSET_TYPES:
        return True
    try:
        parsed = parse_resource_uri(resource_name)
    except ValueError:
        return False
    return (
        parsed.canonical_domain == "cloudsql.googleapis.com"
        and parsed.collection == "instances"
        and len(parsed.relative_path.split("/")) == 4
    )


def _enrich_resource(
    response: Any, resolved_project: str, session_box: list[Any]
) -> dict[str, Any]:
    res_dict: dict[str, Any] = {
        "name": response.name,
        "asset_type": response.asset_type,
        "project": response.project,
        "location": response.location,
        "display_name": sanitize_metadata_text(response.display_name, 120),
    }
    if _is_cloudsql_instance(response.asset_type, response.name):
        try:
            if not session_box:
                session_box.append(get_session())
            parsed = parse_resource_uri(response.name)
            sql_project = extract_project_from_resource(response.name, resolved_project)
            res_dict["availability_type"] = fetch_cloudsql_availability_type(
                sql_project, parsed.resource_id, session=session_box[0]
            )
        except (
            ValueError,
            GcpApiError,
            GoogleAuthError,
            requests.RequestException,
        ) as sql_err:
            logger.warning(
                "Failed to fetch Cloud SQL availabilityType for %s: %s",
                response.name,
                sql_err,
            )
            res_dict["availability_type_error"] = str(sql_err)
    return res_dict


def get_resource_details(
    project_id: str,
    query: str = "",
    asset_types: list[str] | None = None,
    max_results: int = 25,
    page_token: str = "",
) -> dict[str, Any]:
    """
    Searches Cloud Asset Inventory for physical resource configurations and enriches
    Cloud SQL instances with live settings.availabilityType ('REGIONAL' vs 'ZONAL').
    Fetches one non-empty page sized to max_results so pagination never skips mid-page
    items or reports has_more=True without a valid next_page_token.
    """
    try:
        resolved_project = resolve_project_id(project_id)
        normalized_query = (query or "").strip()
        if normalized_query:
            normalized_query = normalized_query.replace(
                "sqladmin.googleapis.com", "cloudsql.googleapis.com"
            )

        effective_limit = min(max(int(max_results), 1), MAX_ASSET_PAGE_SIZE)
        client = _get_asset_client(quota_project_id=resolved_project)
        request = asset_v1.SearchAllResourcesRequest(
            scope=f"projects/{resolved_project}",
            query=normalized_query or None,
            asset_types=asset_types,
            page_size=effective_limit,
            page_token=(page_token or "").strip() or None,
        )

        resources: list[dict[str, Any]] = []
        session_box: list[Any] = []
        next_page_token = ""
        pages_fetched = 0

        pager = client.search_all_resources(request=request)
        for page in pager.pages:
            pages_fetched += 1
            page_results = list(page.results)[:effective_limit]
            next_page_token = page.next_page_token or ""
            for response in page_results:
                resources.append(_enrich_resource(response, resolved_project, session_box))
            if resources or not next_page_token or pages_fetched >= MAX_EMPTY_ASSET_PAGES:
                break

        return {
            "status": "success",
            "resources": resources,
            "count": len(resources),
            "has_more": bool(next_page_token),
            "next_page_token": next_page_token,
        }
    except (
        ValueError,
        GcpApiError,
        GoogleAPIError,
        GoogleAuthError,
        requests.RequestException,
    ) as exc:
        logger.error("Failed to search Cloud Asset Inventory: %s", exc)
        return {
            "status": "error",
            "error_code": getattr(exc, "error_code", "ASSET_SEARCH_ERROR"),
            "message": str(exc),
            "resources": [],
            "count": 0,
            "has_more": False,
            "next_page_token": "",
        }
