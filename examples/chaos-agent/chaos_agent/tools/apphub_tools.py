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

"""App Hub application discovery, topology mapping, and production target guards."""

from collections.abc import Iterable
import logging
from typing import Any

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from google.cloud import apphub_v1
import requests

from ..config import get_apphub_location, get_max_apphub_pages, is_production_allowed
from ..gcp_client import (
    GcpApiError,
    build_sdk_client,
    get_session,
    is_service_disabled_error,
    parse_gcp_error,
)
from ..validators import (
    extract_project_from_resource,
    parse_resource_uri,
    resolve_project_id,
    sanitize_metadata_text,
    validate_gcp_resource_id,
    validate_location,
)

logger = logging.getLogger("chaos_agent")

APPHUB_API_BASE = "https://apphub.googleapis.com/v1"
APPHUB_PAGE_SIZE = 1000


def _get_apphub_client(quota_project_id: str | None = None) -> apphub_v1.AppHubClient:
    return build_sdk_client(apphub_v1.AppHubClient, quota_project_id=quota_project_id)


def _extract_apphub_risk(obj: Any) -> tuple[str, str, str | None]:
    if isinstance(obj, dict):
        attrs = obj.get("attributes") or {}
        env_name = str((attrs.get("environment") or {}).get("type") or "TYPE_UNSPECIFIED")
        crit_name = str((attrs.get("criticality") or {}).get("type") or "TYPE_UNSPECIFIED")
    else:
        attrs = getattr(obj, "attributes", None)
        env_type = getattr(getattr(attrs, "environment", None), "type_", None)
        crit_type = getattr(getattr(attrs, "criticality", None), "type_", None)
        env_name = env_type.name if env_type else "TYPE_UNSPECIFIED"
        crit_name = crit_type.name if crit_type else "TYPE_UNSPECIFIED"

    reasons = [
        r
        for r, active in (
            ("environment=PRODUCTION", env_name == "PRODUCTION"),
            ("criticality=MISSION_CRITICAL", crit_name == "MISSION_CRITICAL"),
        )
        if active
    ]
    return env_name, crit_name, (", ".join(reasons) if reasons else None)


def _serialize_topology_items(
    items: Iterable[Any], ref_attr: str, uri_key: str
) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for item in items:
        ref_obj = getattr(item, ref_attr, None)
        env_name, crit_name, _ = _extract_apphub_risk(item)
        serialized.append(
            {
                "name": item.name,
                "display_name": sanitize_metadata_text(item.display_name, 120),
                uri_key: ref_obj.uri if ref_obj else "",
                "environment": env_name,
                "criticality": crit_name,
            }
        )
    return serialized


def _paginated_apphub_get(
    session: Any, url: str, list_key: str, *, ignore_disabled: bool = False
) -> list[dict[str, Any]]:
    max_pages = get_max_apphub_pages()
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(max_pages):
        params: dict[str, Any] = {"pageSize": APPHUB_PAGE_SIZE}
        if page_token:
            params["pageToken"] = page_token
        resp = session.get(url, params=params)
        if resp.status_code == 404 or (ignore_disabled and is_service_disabled_error(resp)):
            return []
        if resp.status_code != 200:
            err = parse_gcp_error(resp)
            raise GcpApiError(
                f"App Hub API returned {err.summary()} on {url}",
                error_code="APPHUB_API_ERROR",
                http_status=err.http_status,
                gcp_status=err.status,
                reasons=err.reasons,
            )
        body = resp.json() if resp.text else {}
        unreachable = body.get("unreachable") or []
        if unreachable:
            raise GcpApiError(
                f"App Hub API reported unreachable locations/resources on {url}: {unreachable}.",
                error_code="APPHUB_UNREACHABLE",
            )
        items.extend(body.get(list_key) or [])
        page_token = body.get("nextPageToken") or None
        if not page_token:
            break
    if page_token:
        raise GcpApiError(
            f"App Hub pagination truncated after {max_pages} pages on {url}; failing closed.",
            error_code="APPHUB_PAGINATION_TRUNCATED",
        )
    return items


def _lookup_apphub_host_project(session: Any, service_project: str) -> str | None:
    url = (
        f"{APPHUB_API_BASE}/projects/{service_project}"
        "/locations/global:lookupServiceProjectAttachment"
    )
    resp = session.get(url)
    if resp.status_code == 404 or is_service_disabled_error(resp):
        return None
    if resp.status_code != 200:
        err = parse_gcp_error(resp)
        raise GcpApiError(
            f"App Hub lookupServiceProjectAttachment failed for '{service_project}': {err.summary()}",
            error_code="APPHUB_HOST_LOOKUP_ERROR",
            http_status=err.http_status,
            gcp_status=err.status,
            reasons=err.reasons,
        )
    body = resp.json() if resp.text else {}
    attachment = body.get("serviceProjectAttachment")
    if not attachment:
        return None
    if not isinstance(attachment, dict):
        raise GcpApiError(
            f"Unexpected serviceProjectAttachment payload for '{service_project}': {attachment!r}",
            error_code="APPHUB_MALFORMED_ATTACHMENT",
        )
    parts = str(attachment.get("name") or "").strip("/").split("/")
    if len(parts) < 2 or parts[0] != "projects" or not parts[1]:
        raise GcpApiError(
            f"Malformed serviceProjectAttachment.name for '{service_project}'.",
            error_code="APPHUB_MALFORMED_ATTACHMENT",
        )
    host_proj = parts[1]
    return host_proj if (host_proj.isascii() and host_proj.isdigit()) else resolve_project_id(host_proj)


def _child_matches_target(
    child: dict[str, Any],
    ref_key: str,
    props_key: str,
    target_domain: str,
    target_subpath: str,
    target_project: str,
    target_alpha_proj: str,
    host_proj: str,
    target_host_projects: set[str],
) -> bool:
    ref_uri = ((child.get(ref_key) or {}).get("uri") or "").strip()
    if not ref_uri:
        return False
    item = parse_resource_uri(ref_uri)
    item_parts = item.relative_path.split("/")
    if len(item_parts) < 4 or item_parts[0] != "projects":
        return False
    if item.canonical_domain != target_domain or "/".join(item_parts[2:]) != target_subpath:
        return False

    props_proj = ((child.get(props_key) or {}).get("gcpProject") or "").strip()
    if props_proj.startswith("projects/"):
        props_proj = props_proj.split("/", 1)[1]
    if props_proj:
        return props_proj == target_alpha_proj or (bool(target_project) and props_proj == target_project)
    if item.project and not item.project.isdigit():
        return item.project in (target_project, target_alpha_proj)
    return (
        item.project == target_project
        or host_proj == target_alpha_proj
        or host_proj in target_host_projects
    )


def check_apphub_protection(
    project_id: str, target_resource: str, session: Any = None
) -> str | None:
    """
    Verifies whether target_resource is registered in App Hub as PRODUCTION or
    MISSION_CRITICAL across the caller project, target project, and attached Host Project.
    Fails closed on unreachable locations, truncated pagination, or API errors.
    """
    if is_production_allowed():
        return None

    target = parse_resource_uri(target_resource)
    target_parts = target.relative_path.split("/")
    if len(target_parts) < 4 or target_parts[0] != "projects":
        return None
    target_subpath = "/".join(target_parts[2:])
    target_alpha_proj = extract_project_from_resource(target_resource, project_id)
    active_session = session or get_session()

    projects_to_check: list[str] = []
    target_host_projects: set[str] = set()
    for seed_proj in dict.fromkeys((project_id, target_alpha_proj)):
        if seed_proj not in projects_to_check:
            projects_to_check.append(seed_proj)
        attached_host = _lookup_apphub_host_project(active_session, seed_proj)
        if attached_host:
            if seed_proj == target_alpha_proj:
                target_host_projects.add(attached_host)
            if attached_host not in projects_to_check:
                projects_to_check.append(attached_host)

    for host_proj in projects_to_check:
        apps = _paginated_apphub_get(
            active_session,
            f"{APPHUB_API_BASE}/projects/{host_proj}/locations/-/applications",
            "applications",
            ignore_disabled=True,
        )
        for app in apps:
            app_name = (app.get("name") or "").strip("/")
            if not app_name.startswith("projects/"):
                continue
            _, _, app_risk = _extract_apphub_risk(app)
            for collection, ref_key, props_key in (
                ("services", "serviceReference", "serviceProperties"),
                ("workloads", "workloadReference", "workloadProperties"),
            ):
                children = _paginated_apphub_get(
                    active_session, f"{APPHUB_API_BASE}/{app_name}/{collection}", collection
                )
                for child in children:
                    if not _child_matches_target(
                        child, ref_key, props_key, target.canonical_domain,
                        target_subpath, target.project, target_alpha_proj,
                        host_proj, target_host_projects,
                    ):
                        continue
                    _, _, child_risk = _extract_apphub_risk(child)
                    if child_risk or app_risk:
                        return child_risk or app_risk
    return None


def list_apphub_applications(project_id: str = "", location: str = "-") -> dict[str, Any]:
    """Lists applications registered in Google Cloud App Hub across one or all ('-') locations."""
    try:
        resolved_project = resolve_project_id(project_id)
        target_location = validate_location(location or "-", allow_wildcard=True, allow_global=True)
        client = _get_apphub_client(quota_project_id=resolved_project)
        parent = f"projects/{resolved_project}/locations/{target_location}"
        apps: list[dict[str, Any]] = []
        for response in client.list_applications(request=apphub_v1.ListApplicationsRequest(parent=parent)):
            parts = response.name.split("/")
            app_loc = parts[3] if len(parts) >= 6 and parts[0] == "projects" and parts[2] == "locations" else "global"
            env_name, crit_name, _ = _extract_apphub_risk(response)
            apps.append(
                {
                    "name": response.name,
                    "display_name": sanitize_metadata_text(response.display_name, 120),
                    "description": sanitize_metadata_text(response.description, 300),
                    "location": app_loc,
                    "uid": response.uid,
                    "environment": env_name,
                    "criticality": crit_name,
                }
            )
        return {"status": "success", "applications": apps, "count": len(apps)}
    except (ValueError, GcpApiError, GoogleAPIError, GoogleAuthError, requests.RequestException) as exc:
        logger.error("Failed to list App Hub applications: %s", exc)
        return {
            "status": "error",
            "error_code": getattr(exc, "error_code", "APPHUB_LIST_ERROR"),
            "message": str(exc),
            "applications": [],
            "count": 0,
        }


def get_app_topology(project_id: str, location: str, application_id: str) -> dict[str, Any]:
    """Fetches registered services and workloads for an App Hub application."""
    try:
        resolved_project = resolve_project_id(project_id)
        target_location = validate_location(
            location or get_apphub_location(), allow_wildcard=False, allow_global=True
        )
        app_id = validate_gcp_resource_id((application_id or "").strip().split("/")[-1], "application_id")
        client = _get_apphub_client(quota_project_id=resolved_project)
        parent = f"projects/{resolved_project}/locations/{target_location}/applications/{app_id}"
        services = _serialize_topology_items(
            client.list_services(request=apphub_v1.ListServicesRequest(parent=parent)),
            "service_reference",
            "service_reference_uri",
        )
        workloads = _serialize_topology_items(
            client.list_workloads(request=apphub_v1.ListWorkloadsRequest(parent=parent)),
            "workload_reference",
            "workload_reference_uri",
        )
        return {"status": "success", "application_id": app_id, "services": services, "workloads": workloads}
    except (ValueError, GcpApiError, GoogleAPIError, GoogleAuthError, requests.RequestException) as exc:
        logger.error("Failed to fetch App Hub topology for '%s': %s", application_id, exc)
        return {
            "status": "error",
            "error_code": getattr(exc, "error_code", "APPHUB_TOPOLOGY_ERROR"),
            "message": str(exc),
            "application_id": application_id,
            "services": [],
            "workloads": [],
        }
