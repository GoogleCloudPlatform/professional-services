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

"""Low-level Google Cloud FIT REST client, template upsert, and rollback primitives."""

import hashlib
import json
import math
import re
import time
from typing import Any

import requests

from ..config import (
    get_fit_api_version,
    get_max_experiment_list_pages,
    get_poll_delay_seconds,
    get_stop_timeout_seconds,
)
from ..gcp_client import GcpApiError, is_transient_error, is_unimplemented_error, parse_gcp_error
from ..validators import (
    append_gcp_identifier_suffix,
    clean_resource_path,
    extract_project_from_resource,
    parse_resource_uri,
    validate_gcp_identifier,
    validate_gcp_resource_id,
)
from .asset_tools import fetch_cloudsql_availability_type

COMPUTE_API_BASE = "https://compute.googleapis.com/compute/v1"
FIT_LIST_PAGE_SIZE = 1000
MAX_STOP_RETRY_ATTEMPTS = 4
MAX_BACKOFF_SECONDS = 8.0

TERMINAL_EXPERIMENT_STATES = frozenset({"COMPLETED"})
ACTIVE_EXPERIMENT_STATES = frozenset({"PREPARING", "PREPARED", "INJECTING", "INJECTED", "REVERTING"})
STOPPABLE_EXPERIMENT_STATES = frozenset({"PREPARING", "PREPARED", "INJECTING", "INJECTED"})

_HEX6_SUFFIX_RE = re.compile(r"-[0-9a-f]{6}$")
_PATCH_FALLBACK_CODES = frozenset({400, 404, 409})
_CANONICAL_ACTION_KEYS = ("cloudSqlFailover", "l7LbHttpFault")
_VALID_TPL_PREFIXES = ("projects/", "https://faulttesting.googleapis.com/", "//faulttesting.googleapis.com/")


class FitApiError(GcpApiError):
    """Typed exception for Google Cloud FIT REST operations."""


def fit_api_base() -> str:
    return f"https://faulttesting.googleapis.com/{get_fit_api_version()}"


def fit_discovery_url() -> str:
    return f"https://faulttesting.googleapis.com/$discovery/rest?version={get_fit_api_version()}"


def fit_url(project_id: str, location: str, suffix: str = "") -> str:
    return f"{fit_api_base()}/projects/{project_id}/locations/{location}{suffix}"


def _raise_fit_http_error(action: str, response: Any, error_code: str = "FIT_API_ERROR") -> None:
    err = parse_gcp_error(response)
    raise FitApiError(
        f"Google Cloud FIT {action} failed ({err.summary()}).",
        error_code=error_code,
        http_status=err.http_status,
        gcp_status=err.status,
        reasons=err.reasons,
    )


def _template_matches(existing: dict[str, Any], desired: dict[str, Any]) -> bool:
    return (
        isinstance(existing, dict)
        and existing.get("action") == desired.get("action")
        and existing.get("duration") == desired.get("duration")
    )


def ensure_experiment_template(
    session: Any,
    project_id: str,
    location: str,
    template_id: str,
    template_payload: dict[str, Any],
) -> dict[str, str]:
    """Ensures a FIT ExperimentTemplate exists with verified matching action and duration."""
    safe_id = validate_gcp_identifier(template_id, "template_id")
    tpl_path = f"projects/{project_id}/locations/{location}/experimentTemplates/{safe_id}"
    tpl_url = f"{fit_api_base()}/{tpl_path}"
    get_res = session.get(tpl_url)

    if get_res.status_code == 200:
        existing = get_res.json() if get_res.text else {}
        if _template_matches(existing, template_payload):
            return {"template_id": safe_id, "template_path": tpl_path}

        patch_res = session.patch(
            tpl_url, json=template_payload, params={"updateMask": "display_name,description,duration,action"}
        )
        if patch_res.status_code in (200, 201):
            patched = patch_res.json() if patch_res.text else {}
            if not patched:
                verify_res = session.get(tpl_url)
                if verify_res.status_code != 200:
                    _raise_fit_http_error(f"verify PATCH '{safe_id}'", verify_res)
                patched = verify_res.json() if verify_res.text else {}
            if _template_matches(patched, template_payload):
                return {"template_id": safe_id, "template_path": tpl_path}
        elif patch_res.status_code not in _PATCH_FALLBACK_CODES:
            _raise_fit_http_error(f"PATCH template '{safe_id}'", patch_res)

        digest = hashlib.sha256(json.dumps(template_payload, sort_keys=True).encode("utf-8")).hexdigest()[:8]
        safe_id = append_gcp_identifier_suffix(safe_id, digest, prefix="tpl")
        tpl_path = f"projects/{project_id}/locations/{location}/experimentTemplates/{safe_id}"
        get_res = session.get(f"{fit_api_base()}/{tpl_path}")
        if get_res.status_code == 200:
            if _template_matches(get_res.json() if get_res.text else {}, template_payload):
                return {"template_id": safe_id, "template_path": tpl_path}
            raise FitApiError(f"Hashed template '{safe_id}' does not match requested action/duration.", error_code="TEMPLATE_MISMATCH")

    if get_res.status_code == 404:
        create_res = session.post(
            fit_url(project_id, location, "/experimentTemplates"),
            json=template_payload,
            params={"experimentTemplateId": safe_id},
        )
        if create_res.status_code in (200, 201):
            return {"template_id": safe_id, "template_path": tpl_path}
        if is_unimplemented_error(create_res):
            _raise_fit_http_error(f"template creation in '{location}'", create_res, error_code="UNIMPLEMENTED")
        _raise_fit_http_error(f"POST template '{safe_id}'", create_res)

    _raise_fit_http_error(f"GET template '{safe_id}'", get_res)
    raise AssertionError("unreachable")


def list_experiments(
    session: Any, project_id: str, location: str, filter_expr: str | None = None
) -> list[dict[str, Any]]:
    """Lists FIT experiments with pageSize=1000 and fail-closed pagination/unreachable checks."""
    max_pages = get_max_experiment_list_pages()
    url = fit_url(project_id, location, "/experiments")
    experiments: list[dict[str, Any]] = []
    next_page_token: str | None = None
    for _ in range(max_pages):
        params: dict[str, Any] = {"pageSize": FIT_LIST_PAGE_SIZE}
        if filter_expr:
            params["filter"] = filter_expr
        if next_page_token:
            params["pageToken"] = next_page_token
        response = session.get(url, params=params)
        if response.status_code != 200:
            _raise_fit_http_error("list experiments", response)
        data = response.json() if response.text else {}
        unreachable = data.get("unreachable") or []
        if unreachable:
            raise FitApiError(f"FIT ListExperiments reported unreachable locations: {unreachable}.", error_code="FIT_UNREACHABLE")
        experiments.extend(data.get("experiments") or [])
        next_page_token = data.get("nextPageToken") or None
        if not next_page_token:
            break
    if next_page_token:
        raise FitApiError(f"FIT ListExperiments truncated after {max_pages} pages.", error_code="FIT_PAGINATION_TRUNCATED")
    return experiments


def find_renamed_experiments(
    session: Any, project_id: str, location: str, base_name: str, allowed_states: frozenset[str]
) -> list[str]:
    """Finds active 409-renamed experiments matching '<base_name>-*'."""
    experiments = list_experiments(session, project_id, location, filter_expr='state!="COMPLETED"')
    exact_prefix = f"{base_name}-"
    truncated_prefix = f"{base_name[:56].rstrip('-')}-" if len(base_name) > 56 else ""
    matched: set[str] = set()
    for exp in experiments:
        if exp.get("state") not in allowed_states:
            continue
        exp_id = str(exp.get("name") or "").rstrip("/").split("/")[-1]
        if exp_id and (
            exp_id.startswith(exact_prefix)
            or (truncated_prefix and exp_id.startswith(truncated_prefix) and _HEX6_SUFFIX_RE.search(exp_id))
        ):
            matched.add(exp_id)
    return sorted(matched)


def _extract_action_fault_type(action: Any) -> str:
    if not isinstance(action, dict):
        return ""
    for key in _CANONICAL_ACTION_KEYS:
        if key in action and action[key] is not None:
            return key
    return ""


def _safe_json_dict(response: Any) -> dict[str, Any]:
    if not response.text:
        return {}
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _fetch_template_fault_type(session: Any, tpl_url: str) -> tuple[str, str | None]:
    try:
        tpl_res = session.get(tpl_url)
    except requests.RequestException as exc:
        return "", f"Request error fetching template: {exc}"
    if tpl_res.status_code == 404:
        return "", None
    if tpl_res.status_code != 200:
        return "", f"HTTP {tpl_res.status_code}: {parse_gcp_error(tpl_res).summary()}"
    return _extract_action_fault_type(_safe_json_dict(tpl_res).get("action")), None


def lookup_experiment_fault_type(
    session: Any,
    project_id: str,
    location: str,
    experiment_name: str,
    template_id: str = "",
) -> tuple[str, str | None]:
    """Returns (canonical_fault_type, error_message); falls back to template_id on experiment 404."""
    safe_exp = validate_gcp_identifier(experiment_name, "experiment_name", allow_leading_digit=True)
    try:
        exp_res = session.get(fit_url(project_id, location, f"/experiments/{safe_exp}"))
    except requests.RequestException as exc:
        return "", f"Request error fetching experiment '{safe_exp}': {exc}"
    if exp_res.status_code == 404:
        clean_tpl = (template_id or "").strip()
        if not clean_tpl:
            return "", None
        safe_tpl = validate_gcp_identifier(clean_tpl, "template_id")
        return _fetch_template_fault_type(session, fit_url(project_id, location, f"/experimentTemplates/{safe_tpl}"))
    if exp_res.status_code != 200:
        return "", f"HTTP {exp_res.status_code}: {parse_gcp_error(exp_res).summary()}"
    exp_data = _safe_json_dict(exp_res)
    eff_action = exp_data.get("effectiveAction")
    eff_fault = _extract_action_fault_type(eff_action)
    if eff_fault:
        return eff_fault, None
    if isinstance(eff_action, dict) and any(v is not None for v in eff_action.values()):
        # Fail closed on populated unknown effectiveAction instead of falling through
        # to a legacy inline action or mutable experimentTemplate.
        return "", None
    inline_fault = _extract_action_fault_type(exp_data.get("action"))
    if inline_fault:
        return inline_fault, None
    tpl_ref = str(exp_data.get("experimentTemplate") or "").strip()
    if not tpl_ref:
        return "", None
    if "%" in tpl_ref or not tpl_ref.startswith(_VALID_TPL_PREFIXES) or "//" in re.sub(r"^(?:https:)?//", "", tpl_ref):
        return "", f"Rejected invalid experimentTemplate reference '{tpl_ref}'."
    try:
        tpl_path = clean_resource_path(tpl_ref)
    except ValueError:
        return "", f"Rejected invalid experimentTemplate reference '{tpl_ref}'."
    # Project-ID pinning intentionally rejects mismatched project numbers or IDs to prevent
    # cross-project template lookups; inline effectiveAction extraction above resolves the
    # fault type without needing a template GET.
    pinned_re = (
        rf"^projects/{re.escape(project_id)}/locations/{re.escape(location)}"
        r"/experimentTemplates/[a-z][a-z0-9-]{2,61}[a-z0-9]$"
    )
    if not re.fullmatch(pinned_re, tpl_path):
        return "", f"Rejected out-of-scope or malformed experimentTemplate path '{tpl_path}'."
    return _fetch_template_fault_type(session, f"{fit_api_base()}/{tpl_path}")


def get_experiment_fault_type(
    session: Any, project_id: str, location: str, experiment_name: str
) -> str:
    """Returns canonical FIT fault type ('cloudSqlFailover' or 'l7LbHttpFault'), or '' if unknown."""
    fault_type, _ = lookup_experiment_fault_type(session, project_id, location, experiment_name)
    return fault_type


def _issue_stop_with_retries(
    session: Any, exp_url: str, safe_exp: str, base_delay: float
) -> tuple[str | None, bool, bool]:
    for attempt in range(MAX_STOP_RETRY_ATTEMPTS):
        stop_res = session.post(f"{exp_url}:stop", json={})
        if stop_res.status_code in (200, 201):
            return str((stop_res.json() if stop_res.text else {}).get("state") or "REVERTING"), True, False
        if stop_res.status_code == 404:
            return None, False, False
        if stop_res.status_code == 400:
            recheck = session.get(exp_url)
            if recheck.status_code == 404:
                return None, False, True
            if recheck.status_code == 200:
                recheck_state = str((recheck.json() if recheck.text else {}).get("state") or "")
                if recheck_state in ("REVERTING", "COMPLETED"):
                    return recheck_state, False, True
            _raise_fit_http_error(f"POST :stop for '{safe_exp}'", stop_res)
        if is_transient_error(stop_res) and attempt + 1 < MAX_STOP_RETRY_ATTEMPTS:
            time.sleep(min(base_delay * (2 ** min(attempt, 3)), MAX_BACKOFF_SECONDS))
            continue
        _raise_fit_http_error(f"POST :stop for '{safe_exp}'", stop_res)
    raise AssertionError("unreachable")


def _poll_until_completed(
    session: Any, exp_url: str, safe_exp: str, state: str, max_polls: int, base_delay: float
) -> str | None:
    for attempt in range(max_polls):
        poll_res = session.get(exp_url)
        if poll_res.status_code == 404:
            return None
        if poll_res.status_code != 200:
            if is_transient_error(poll_res) and attempt + 1 < max_polls:
                time.sleep(min(base_delay * (2 ** min(attempt, 3)), MAX_BACKOFF_SECONDS))
                continue
            _raise_fit_http_error(f"poll COMPLETED for '{safe_exp}'", poll_res)
        state = str((poll_res.json() if poll_res.text else {}).get("state") or "")
        if state == "COMPLETED":
            return state
        if attempt + 1 < max_polls:
            time.sleep(min(base_delay * (2 ** min(attempt, 3)), MAX_BACKOFF_SECONDS))
    return state


def stop_and_delete_experiment(
    session: Any,
    project_id: str,
    location: str,
    exp_name: str,
    *,
    delete_when_completed: bool = True,
    stop_timeout_seconds: int | None = None,
    poll_interval: float | None = None,
) -> dict[str, Any]:
    """Safe FIT stop/cleanup: GET -> POST :stop ({}) -> poll COMPLETED -> DELETE ?force=true."""
    safe_exp = validate_gcp_identifier(exp_name, "experiment_name", allow_leading_digit=True)
    exp_url = fit_url(project_id, location, f"/experiments/{safe_exp}")
    base_delay = poll_interval if poll_interval is not None else get_poll_delay_seconds()
    timeout_secs = stop_timeout_seconds if stop_timeout_seconds is not None else get_stop_timeout_seconds()
    max_polls = max(1, math.ceil(timeout_secs / max(base_delay, 1.0)))

    get_res = session.get(exp_url)
    if get_res.status_code == 404:
        return {"status": "already_absent", "initial_state": "", "stop_issued": False, "deleted": False, "stop_rejected_400": False}
    if get_res.status_code != 200:
        _raise_fit_http_error(f"GET experiment '{safe_exp}'", get_res)
    initial_state = str((get_res.json() if get_res.text else {}).get("state") or "")
    state = initial_state
    stop_issued = False
    stop_rejected_400 = False

    if state in STOPPABLE_EXPERIMENT_STATES:
        stopped_state, stop_issued, stop_rejected_400 = _issue_stop_with_retries(session, exp_url, safe_exp, base_delay)
        if stopped_state is None:
            return {"status": "already_absent", "initial_state": initial_state, "stop_issued": False, "deleted": False, "stop_rejected_400": stop_rejected_400}
        state = stopped_state
    if state != "COMPLETED":
        polled_state = _poll_until_completed(session, exp_url, safe_exp, state, max_polls, base_delay)
        if polled_state is None:
            return {"status": "already_absent", "initial_state": initial_state, "stop_issued": stop_issued, "deleted": False, "stop_rejected_400": stop_rejected_400}
        state = polled_state
    if state != "COMPLETED":
        raise FitApiError(
            f"Experiment '{safe_exp}' did not reach 'COMPLETED' within {timeout_secs}s (last: '{state}').",
            error_code="FIT_STOP_TIMEOUT",
        )
    if not delete_when_completed:
        status = "stopped" if stop_issued else "already_completed"
        return {"status": status, "initial_state": initial_state, "stop_issued": stop_issued, "deleted": False, "stop_rejected_400": stop_rejected_400}

    del_res = session.delete(exp_url, params={"force": "true"})
    if del_res.status_code in (200, 204):
        status = "deleted" if (stop_issued or initial_state == "REVERTING") else "already_completed"
        return {"status": status, "initial_state": initial_state, "stop_issued": stop_issued, "deleted": True, "stop_rejected_400": stop_rejected_400}
    if del_res.status_code == 404:
        return {"status": "already_absent", "initial_state": initial_state, "stop_issued": stop_issued, "deleted": False, "stop_rejected_400": stop_rejected_400}
    _raise_fit_http_error(f"DELETE '{safe_exp}' (?force=true)", del_res)
    raise AssertionError("unreachable")


def verify_cloud_sql_regional_ha(session: Any, project_id: str, target_resource: str) -> None:
    """Fails closed unless the target Cloud SQL instance has availabilityType == REGIONAL."""
    parsed = parse_resource_uri(target_resource)
    instance_id = validate_gcp_resource_id(parsed.resource_id, "instance_id")
    sql_project = extract_project_from_resource(target_resource, project_id)
    try:
        avail_type = fetch_cloudsql_availability_type(sql_project, instance_id, session=session)
    except GcpApiError as exc:
        raise FitApiError(
            f"Unable to verify Cloud SQL availabilityType for '{instance_id}': {exc}",
            error_code="CLOUDSQL_HA_VERIFICATION_FAILED",
            http_status=exc.http_status,
            gcp_status=exc.gcp_status,
            reasons=exc.reasons,
        ) from exc
    if avail_type.upper() != "REGIONAL":
        raise FitApiError(
            f"Refusing 'cloudSqlFailover' on '{instance_id}': availabilityType is '{avail_type or 'UNKNOWN'}' (requires 'REGIONAL').",
            error_code="NON_HA_CLOUDSQL_INSTANCE",
        )


def _first_weighted_backend(route_action: Any) -> str | None:
    if not isinstance(route_action, dict):
        return None
    for wb in route_action.get("weightedBackendServices") or []:
        if isinstance(wb, dict) and wb.get("backendService"):
            return str(wb["backendService"])
    return None


def _extract_backend_service_url(url_map: dict[str, Any]) -> str | None:
    for scope in (url_map, *(url_map.get("pathMatchers") or [])):
        if not isinstance(scope, dict):
            continue
        svc = scope.get("defaultService") or _first_weighted_backend(scope.get("defaultRouteAction"))
        if svc:
            return str(svc)
        for key in ("pathRules", "routeRules"):
            for rule in scope.get(key) or []:
                if isinstance(rule, dict):
                    svc = rule.get("service") or _first_weighted_backend(rule.get("routeAction"))
                    if svc:
                        return str(svc)
    return None


def lookup_forwarding_rule_backend(
    session: Any, project_id: str, forwarding_rule_path: str
) -> str | None:
    """Walks ForwardingRule -> TargetProxy -> UrlMap -> BackendService; propagates 403/5xx."""
    parsed = parse_resource_uri(forwarding_rule_path)
    fr_project = extract_project_from_resource(forwarding_rule_path, project_id)
    fr_name = validate_gcp_resource_id(parsed.resource_id, "forwarding_rule")
    if parsed.scope_type == "regions":
        region = validate_gcp_resource_id(parsed.scope_val, "region")
        next_url = f"{COMPUTE_API_BASE}/projects/{fr_project}/regions/{region}/forwardingRules/{fr_name}"
    else:
        next_url = f"{COMPUTE_API_BASE}/projects/{fr_project}/global/forwardingRules/{fr_name}"

    for hop_name, field_key in (("forwardingRule", "target"), ("targetProxy", "urlMap")):
        res = session.get(next_url)
        if res.status_code == 404:
            return None
        if res.status_code != 200:
            _raise_fit_http_error(f"Compute lookup ({hop_name})", res, error_code="COMPUTE_LOOKUP_ERROR")
        next_url = (res.json() if res.text else {}).get(field_key) or ""
        if not next_url:
            return None

    um_res = session.get(next_url)
    if um_res.status_code == 404:
        return None
    if um_res.status_code != 200:
        _raise_fit_http_error("Compute lookup (urlMap)", um_res, error_code="COMPUTE_LOOKUP_ERROR")
    backend_url = _extract_backend_service_url(um_res.json() if um_res.text else {})
    if backend_url and "projects/" in backend_url:
        return clean_resource_path("projects/" + backend_url.split("projects/", 1)[1])
    return None
