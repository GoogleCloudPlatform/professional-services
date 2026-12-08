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

"""ADK tools for Google Cloud Fault Injection Testing (FIT) discovery, creation, and rollback."""

import logging
import secrets
from typing import Any

from google.auth.exceptions import GoogleAuthError
import requests

from ..config import get_fit_api_version
from ..gcp_client import GcpApiError, get_session, parse_gcp_error
from ..validators import (
    ParsedGcpResource,
    append_gcp_identifier_suffix,
    parse_duration_seconds,
    parse_resource_uri,
    resolve_project_id,
    sanitize_gcp_identifier,
    validate_fault_percentage,
    validate_gcp_identifier,
    validate_http_abort_code,
    validate_http_delay,
    validate_location,
)
from .apphub_tools import check_apphub_protection
from .fit_client import (
    ACTIVE_EXPERIMENT_STATES,
    TERMINAL_EXPERIMENT_STATES,
    FitApiError,
    ensure_experiment_template,
    find_renamed_experiments,
    fit_discovery_url,
    fit_url,
    get_experiment_fault_type,
    list_experiments,
    lookup_forwarding_rule_backend,
    stop_and_delete_experiment,
    verify_cloud_sql_regional_ha,
)

logger = logging.getLogger("chaos_agent")

DEFAULT_FAULT_PERCENTAGE = 5
DEFAULT_HTTP_ABORT_STATUS = 503
DEFAULT_HTTP_DELAY = "3.5s"
DEFAULT_DURATION = "300s"
L7_LB_MIN_RECOMMENDED_DURATION_SECONDS = 180
MAX_409_RENAME_ATTEMPTS = 3

REVERSIBLE_FAULT_TYPES = frozenset({"l7LbHttpFault"})
NON_REVERSIBLE_NOTE_CLOUDSQL = (
    "Cloud SQL failover is a one-way zonal promotion. Stopping or completing the FIT experiment "
    "does NOT automatically fail the primary back to its original zone; run a manual failback "
    "(or another failover experiment) to return to the original zone."
)
REVERSIBLE_NOTE_L7_LB = (
    "Traffic fault is continuous and automatically reverts when stopped or when duration expires. "
    "Envoy/xDS data-plane activation and rollback typically lag FIT control-plane INJECTED/COMPLETED "
    "transitions by roughly 2 to 3 minutes; verify live traffic health after completion."
)
UNKNOWN_REVERSIBILITY_NOTE = (
    "Fault type could not be verified from FIT; treating as non-reverting (fail-honest). "
    "Verify target health manually after completion."
)
SUPPORTED_FAULT_INPUTS = frozenset(
    {"cloudSqlFailover", "l7LbHttpFault", "l7LbHttpFault_abort", "l7LbHttpFault_delay"}
)

# Intentionally unsupported: neither the Google Cloud FIT v1alpha Preview backend nor
# ChaosAgent payload builders implement gceFailCompute or gkeFailCompute yet.
UNSUPPORTED_BACKEND_FAULTS = frozenset({"gceFailCompute", "gkeFailCompute"})
KNOWN_FAULT_TYPES = frozenset(
    {
        "cloudSqlFailover",
        "l7LbHttpFault",
        "l7LbHttpFault_abort",
        "l7LbHttpFault_delay",
        "gceFailCompute",
        "gkeFailCompute",
    }
)
SUPPORTED_DOMAINS = frozenset(
    {"sqladmin.googleapis.com", "cloudsql.googleapis.com", "compute.googleapis.com", "container.googleapis.com"}
)
FIT_FALLBACK_ACTIONS: list[dict[str, Any]] = [
    {
        "type": "cloudSqlFailover",
        "supported": True,
        "description": "Triggers an automated failover on a REGIONAL HA Cloud SQL instance.",
    },
    {
        "type": "l7LbHttpFault",
        "supported": True,
        "description": "Injects HTTP 5xx aborts or artificial latency delays into a Layer 7 ALB.",
    },
    {
        "type": "gceFailCompute",
        "supported": False,
        "description": "Unsupported by the Cloud FIT backend (501 UNIMPLEMENTED): Compute Engine VM/MIG chaos.",
    },
    {
        "type": "gkeFailCompute",
        "supported": False,
        "description": "Unsupported by the Cloud FIT backend: GKE node failure injection.",
    },
]
_TOOL_ERRORS = (ValueError, FitApiError, GcpApiError, GoogleAuthError, requests.RequestException)


def normalize_canonical_fault_type(fault_type: str) -> str:
    """Normalizes a supported fault_type or alias to its canonical FIT action name (or '')."""
    cleaned = (fault_type or "").strip()
    if not cleaned:
        return ""
    if cleaned not in SUPPORTED_FAULT_INPUTS:
        raise ValueError(
            f"Unsupported fault_type '{cleaned}'. Allowed: {sorted(SUPPORTED_FAULT_INPUTS)}."
        )
    return "l7LbHttpFault" if cleaned.startswith("l7LbHttpFault") else cleaned


def reversibility_note_for(canonical_fault_type: str) -> str:
    """Returns a truthful human-readable reversibility note for a canonical FIT fault type."""
    if canonical_fault_type == "cloudSqlFailover":
        return NON_REVERSIBLE_NOTE_CLOUDSQL
    if canonical_fault_type == "l7LbHttpFault":
        return REVERSIBLE_NOTE_L7_LB
    return UNKNOWN_REVERSIBILITY_NOTE


def _lookup_fault_type_best_effort(
    session: Any, project_id: str, location: str, experiment_name: str
) -> str:
    try:
        return get_experiment_fault_type(session, project_id, location, experiment_name)
    except (ValueError, GcpApiError, requests.RequestException) as exc:
        logger.debug("Best-effort fault_type lookup failed for '%s': %s", experiment_name, exc)
        return ""


def _error_response(exc: Exception, default_code: str, **extra: Any) -> dict[str, Any]:
    code = getattr(exc, "error_code", "INVALID_ARGUMENT" if isinstance(exc, ValueError) else default_code)
    return {"status": "error", "error_code": code, "message": str(exc), **extra}


def _build_l7_lb_payload(
    session: Any,
    project_id: str,
    parsed: ParsedGcpResource,
    fault_type: str,
    fault_percentage: int,
    abort_status_code: int,
    delay_duration: str,
) -> dict[str, Any]:
    backend_service = lookup_forwarding_rule_backend(session, project_id, parsed.relative_path)
    lb_spec: dict[str, Any] = {"forwardingRule": parsed.relative_path}
    if "delay" in fault_type.lower():
        lb_spec["delay"] = {
            "percentage": fault_percentage,
            "delay": validate_http_delay(delay_duration or DEFAULT_HTTP_DELAY),
        }
    else:
        lb_spec["abort"] = {
            "statusCode": validate_http_abort_code(abort_status_code),
            "percentage": fault_percentage,
        }
    if backend_service:
        lb_spec["backendService"] = backend_service
    return {"l7LbHttpFault": lb_spec}


def _resolve_fault_type(parsed: ParsedGcpResource, requested_fault: str) -> str:
    domain = parsed.service_domain
    if domain not in SUPPORTED_DOMAINS:
        raise ValueError(f"Unsupported GCP service domain '{domain}' in target_resource '{parsed.relative_path}'.")
    is_sql = parsed.canonical_domain == "cloudsql.googleapis.com"
    is_lb = domain == "compute.googleapis.com" and parsed.collection == "forwardingRules"
    is_gce = domain == "compute.googleapis.com" and not is_lb
    is_gke = domain == "container.googleapis.com"

    default_fault = (
        "cloudSqlFailover" if is_sql else ("l7LbHttpFault" if is_lb else ("gceFailCompute" if is_gce else "gkeFailCompute"))
    )
    actual = (requested_fault or default_fault).strip()
    if actual not in KNOWN_FAULT_TYPES:
        raise ValueError(f"Unrecognized fault_type '{actual}'. Allowed: {sorted(KNOWN_FAULT_TYPES)}.")
    if (
        (is_sql and actual != "cloudSqlFailover")
        or (is_lb and not actual.startswith("l7LbHttpFault"))
        or (is_gce and actual != "gceFailCompute")
        or (is_gke and actual != "gkeFailCompute")
    ):
        raise ValueError(
            f"Contradictory fault_type '{actual}' for target '{parsed.relative_path}' (expected '{default_fault}')."
        )
    return actual


def _create_experiment_with_rename(
    session: Any, project_id: str, location: str, clean_exp_name: str, template_path: str
) -> tuple[str, bool, dict[str, Any]]:
    collection_url = fit_url(project_id, location, "/experiments")
    final_name, was_renamed = clean_exp_name, False
    response = session.post(
        collection_url,
        json={"displayName": f"Chaos Test: {clean_exp_name}", "experimentTemplate": template_path},
        params={"experimentId": clean_exp_name},
    )
    if response.status_code == 409:
        was_renamed = True
        for _ in range(MAX_409_RENAME_ATTEMPTS):
            final_name = append_gcp_identifier_suffix(clean_exp_name, secrets.token_hex(3), prefix="exp")
            response = session.post(
                collection_url,
                json={"displayName": f"Chaos Test: {final_name}", "experimentTemplate": template_path},
                params={"experimentId": final_name},
            )
            if response.status_code != 409:
                break
    if response.status_code not in (200, 201):
        err = parse_gcp_error(response)
        raise FitApiError(
            f"Failed to create FIT experiment '{final_name}': {err.summary()}",
            error_code="FIT_CREATE_FAILED",
            http_status=err.http_status,
            gcp_status=err.status,
            reasons=err.reasons,
        )
    return final_name, was_renamed, (response.json() if response.text else {})


def get_fit_capabilities() -> dict[str, Any]:
    """Queries the Google Cloud FIT Discovery Document with a resilient static fallback.

    The FIT v1alpha Preview `$discovery/rest` endpoint returns `403 PERMISSION_DENIED` for
    standard end-user ADC, in which case ChaosAgent automatically uses its built-in static
    capability registry.
    """
    try:
        api_version = get_fit_api_version()
    except ValueError as exc:
        return _error_response(exc, "INVALID_ARGUMENT")
    try:
        response = get_session().get(fit_discovery_url())
        if response.status_code == 200:
            schemas = (response.json() if response.text else {}).get("schemas") or {}
            properties = (schemas.get("Action") or {}).get("properties") or {}
            if properties:
                actions_list = []
                for action_name, prop_details in properties.items():
                    ref_name = prop_details.get("$ref") if isinstance(prop_details, dict) else None
                    desc = f"Automated fault injection action for {action_name}."
                    if ref_name and ref_name in schemas:
                        desc = schemas[ref_name].get("description", desc)
                    # Keep gceFailCompute/gkeFailCompute marked supported=False until both
                    # FIT Preview backend support and ChaosAgent payload builders exist.
                    actions_list.append(
                        {"type": action_name, "supported": action_name not in UNSUPPORTED_BACKEND_FAULTS, "description": desc}
                    )
                return {
                    "status": "success",
                    "api_version": api_version,
                    "source": "Google Cloud FIT Discovery Document",
                    "supported_faults": actions_list,
                }
    except (ValueError, GcpApiError, GoogleAuthError, requests.RequestException) as exc:
        logger.warning("FIT Discovery API unavailable (%s); using static fallback.", exc)

    return {
        "status": "success",
        "api_version": api_version,
        "source": "Google Cloud FIT Static Fallback Registry",
        "supported_faults": FIT_FALLBACK_ACTIONS,
    }


def create_fault_injection_test(
    project_id: str,
    location: str,
    experiment_name: str,
    target_resource: str,
    fault_type: str,
    template_id: str = "",
    duration: str = DEFAULT_DURATION,
    fault_percentage: int = DEFAULT_FAULT_PERCENTAGE,
    abort_status_code: int = DEFAULT_HTTP_ABORT_STATUS,
    delay_duration: str = DEFAULT_HTTP_DELAY,
) -> dict[str, Any]:
    """Creates and prepares a Google Cloud FIT ExperimentTemplate and Experiment."""
    try:
        resolved_project = resolve_project_id(project_id)
        resolved_location = validate_location(location, allow_wildcard=False)
        clean_exp_name = sanitize_gcp_identifier(experiment_name, prefix="exp")
        validate_gcp_identifier(clean_exp_name, "experiment_name")
        parsed_target = parse_resource_uri(target_resource)
        duration_secs = parse_duration_seconds(duration or DEFAULT_DURATION)
        norm_duration = f"{duration_secs}s"
        pct = validate_fault_percentage(fault_percentage)
        actual_fault = _resolve_fault_type(parsed_target, fault_type)

        if actual_fault in UNSUPPORTED_BACKEND_FAULTS:
            return {
                "status": "error",
                "error_code": "UNSUPPORTED_FAULT_TYPE",
                "message": (
                    f"Fault type '{actual_fault}' on '{target_resource}' is unsupported by the "
                    "Google Cloud FIT backend. Supported: 'cloudSqlFailover' (REGIONAL HA) and 'l7LbHttpFault'."
                ),
            }

        session = get_session()
        try:
            protected_reason = check_apphub_protection(resolved_project, target_resource, session=session)
        except (ValueError, GcpApiError, requests.RequestException) as apphub_err:
            logger.error("App Hub protection check failed (%s); failing closed.", apphub_err)
            return {
                "status": "error",
                "error_code": "APPHUB_VERIFICATION_FAILED",
                "message": f"Refusing experiment on '{target_resource}': unable to verify App Hub status ({apphub_err}).",
            }
        if protected_reason:
            return {
                "status": "error",
                "error_code": "PRODUCTION_TARGET_BLOCKED",
                "message": (
                    f"Refusing experiment on protected App Hub resource '{target_resource}' "
                    f"({protected_reason}). Set CHAOS_ALLOW_PRODUCTION=true to override."
                ),
            }

        if parsed_target.canonical_domain == "cloudsql.googleapis.com":
            verify_cloud_sql_regional_ha(session, resolved_project, target_resource)
            action_payload: dict[str, Any] = {"cloudSqlFailover": {"instance": parsed_target.relative_path}}
        else:
            action_payload = _build_l7_lb_payload(
                session, resolved_project, parsed_target, actual_fault, pct, abort_status_code, delay_duration
            )

        template_payload = {
            "displayName": f"Template for {clean_exp_name} ({actual_fault})",
            "description": f"ChaosAgent managed FIT template for {clean_exp_name} ({actual_fault}).",
            "action": action_payload,
            "duration": norm_duration,
        }
        desired_tpl_id = sanitize_gcp_identifier(template_id or f"tpl-{clean_exp_name}", prefix="tpl")
        tpl = ensure_experiment_template(session, resolved_project, resolved_location, desired_tpl_id, template_payload)
        final_name, was_renamed, result = _create_experiment_with_rename(
            session, resolved_project, resolved_location, clean_exp_name, tpl["template_path"]
        )
        rename_note = " after resolving name conflict" if was_renamed else ""
        canonical_fault = normalize_canonical_fault_type(actual_fault)
        reversible = canonical_fault in REVERSIBLE_FAULT_TYPES
        response_payload: dict[str, Any] = {
            "status": "success",
            "experiment_name": final_name,
            "template_id": tpl["template_id"],
            "location": resolved_location,
            "duration": norm_duration,
            "fault_type": canonical_fault,
            "reversible": reversible,
            "reversibility_note": reversibility_note_for(canonical_fault),
            "message": (
                f"Created and prepared FIT experiment '{final_name}'{rename_note}. "
                f"Deploy via deploy_safety_workflow (fault_type='{canonical_fault}')."
            ),
            "details": result,
        }
        if canonical_fault == "l7LbHttpFault" and duration_secs < L7_LB_MIN_RECOMMENDED_DURATION_SECONDS:
            response_payload["warnings"] = [
                "l7LbHttpFault Envoy/xDS data-plane propagation typically takes 2 to 3 minutes; "
                "durations under 180s may complete before live traffic sees injected faults. "
                "Consider duration >= 300s to observe data-plane impact."
            ]
        return response_payload
    except _TOOL_ERRORS as exc:
        return _error_response(exc, "FIT_ERROR")


def list_fit_experiments(
    project_id: str = "", location: str = "-", ongoing_only: bool = False
) -> dict[str, Any]:
    """Lists Google Cloud FIT experiments across all pages, optionally filtering to active runs."""
    try:
        resolved_project = resolve_project_id(project_id)
        resolved_location = validate_location(location, allow_wildcard=True)
        filter_expr = 'state!="COMPLETED"' if ongoing_only else None
        experiments = list_experiments(get_session(), resolved_project, resolved_location, filter_expr=filter_expr)
        if ongoing_only:
            experiments = [exp for exp in experiments if exp.get("state") not in TERMINAL_EXPERIMENT_STATES]
        return {"status": "success", "experiments": experiments, "count": len(experiments)}
    except _TOOL_ERRORS as exc:
        return _error_response(exc, "FIT_LIST_ERROR", experiments=[], count=0)


def _format_stop_message(
    exp_name: str,
    fault_type: str,
    *,
    outcome: str,
    initial_state: str,
    stop_issued: bool,
    deleted: bool,
    stop_rejected_400: bool = False,
) -> str:
    if not stop_issued:
        del_clause = "was deleted" if deleted else "was not deleted"
        if outcome == "already_absent":
            if stop_rejected_400:
                base = f"FIT experiment '{exp_name}' became absent (404; initial state: '{initial_state or 'ABSENT'}'); :stop returned HTTP 400 before recheck returned 404 and resource {del_clause}."
            elif initial_state in ("PREPARING", "PREPARED", "INJECTING", "INJECTED"):
                base = f"FIT experiment '{exp_name}' became absent (404; initial state: '{initial_state}'); :stop returned HTTP 404 and resource {del_clause}."
            else:
                base = f"FIT experiment '{exp_name}' was already absent (initial state: '{initial_state or 'ABSENT'}'); :stop was skipped and resource {del_clause}."
        elif stop_rejected_400:
            base = f"FIT experiment '{exp_name}' (initial state: '{initial_state or 'UNKNOWN'}'): :stop returned HTTP 400 (experiment was already REVERTING or COMPLETED), waited for COMPLETED, and the experiment {del_clause}."
        elif initial_state == "REVERTING":
            base = f"FIT experiment '{exp_name}' was already REVERTING; :stop was skipped, waited for COMPLETED, and the experiment {del_clause}."
        else:
            base = f"FIT experiment '{exp_name}' was already COMPLETED (initial state: '{initial_state or 'COMPLETED'}'); :stop was skipped and the experiment {del_clause}."
        return f"{base} {NON_REVERSIBLE_NOTE_CLOUDSQL}" if fault_type == "cloudSqlFailover" else base
    del_suffix = " (subsequently absent/404; not deleted)" if outcome == "already_absent" else (" and deleted" if deleted else "")
    if initial_state in ("PREPARING", "PREPARED"):
        if fault_type == "cloudSqlFailover":
            return (
                f"Disarmed/cancelled unstarted Cloud SQL failover FIT experiment '{exp_name}' "
                f"before fault injection (initial state: '{initial_state}'){del_suffix}."
            )
        if fault_type == "l7LbHttpFault":
            return (
                f"Disarmed/cancelled unstarted L7 LB traffic fault FIT experiment '{exp_name}' "
                f"before fault injection (initial state: '{initial_state}'){del_suffix}."
            )
        return (
            f"Disarmed/cancelled unstarted FIT experiment '{exp_name}' "
            f"before fault injection (initial state: '{initial_state}'){del_suffix}."
        )
    if fault_type == "cloudSqlFailover":
        return f"Cancelled/stopped FIT experiment '{exp_name}'{del_suffix} (control plane only: does NOT fail Cloud SQL primary back to its original zone; manual failback required)."
    if fault_type == "l7LbHttpFault":
        return (
            f"Stopped and rolled back active L7 LB traffic fault experiment '{exp_name}'{del_suffix}. "
            "Envoy/xDS data-plane drain typically takes 2 to 3 minutes after control-plane completion; "
            "verify live traffic health."
        )
    return f"Stopped FIT experiment '{exp_name}'{del_suffix} (fault type unknown: verify target health manually to confirm whether the underlying fault reverted)."


def rollback_fit_experiment(
    project_id: str, location: str, experiment_name: str, delete_after_stop: bool = True
) -> dict[str, Any]:
    """Stops an active FIT experiment (resolving 409-renamed runs) and reports true reversibility.

    `l7LbHttpFault` actively reverts on `POST :stop`. `cloudSqlFailover` cancels only the FIT
    control-plane experiment and does NOT fail the database primary back to its original zone.
    """
    try:
        resolved_project = resolve_project_id(project_id)
        resolved_location = validate_location(location, allow_wildcard=False)
        clean_exp = validate_gcp_identifier(experiment_name, "experiment_name", allow_leading_digit=True)
        session = get_session()
        fault_type = _lookup_fault_type_best_effort(session, resolved_project, resolved_location, clean_exp)
        stop_result = stop_and_delete_experiment(
            session, resolved_project, resolved_location, clean_exp, delete_when_completed=delete_after_stop
        )
        if stop_result["status"] == "already_absent" and not stop_result["initial_state"]:
            matches = find_renamed_experiments(
                session, resolved_project, resolved_location, clean_exp, ACTIVE_EXPERIMENT_STATES
            )
            if len(matches) > 1:
                return {
                    "status": "error",
                    "error_code": "AMBIGUOUS_EXPERIMENT_NAME",
                    "matching_experiments": matches,
                    "message": f"Multiple active experiments match '{clean_exp}-': {', '.join(matches)}.",
                }
            if len(matches) == 1:
                clean_exp = matches[0]
                fault_type = _lookup_fault_type_best_effort(session, resolved_project, resolved_location, clean_exp)
                stop_result = stop_and_delete_experiment(
                    session, resolved_project, resolved_location, clean_exp, delete_when_completed=delete_after_stop
                )
            if stop_result["status"] == "already_absent" and not stop_result["initial_state"]:
                return {
                    "status": "error",
                    "error_code": "EXPERIMENT_NOT_FOUND",
                    "stop_issued": False,
                    "stop_rejected_400": False,
                    "initial_state": "",
                    "deleted": False,
                    "fault_type": fault_type,
                    "reversible": fault_type in REVERSIBLE_FAULT_TYPES,
                    "message": (
                        f"FIT experiment '{clean_exp}' was already absent (not found in "
                        f"projects/{resolved_project}/locations/{resolved_location}); :stop was skipped and nothing was deleted."
                    ),
                }
        outcome, initial_state = str(stop_result["status"]), str(stop_result["initial_state"])
        stop_issued, deleted = bool(stop_result["stop_issued"]), bool(stop_result["deleted"])
        stop_rejected_400 = bool(stop_result.get("stop_rejected_400", False))
        return {
            "status": "success",
            "experiment_name": clean_exp,
            "initial_state": initial_state,
            "final_state": "ABSENT" if outcome == "already_absent" else "COMPLETED",
            "stop_issued": stop_issued,
            "stop_rejected_400": stop_rejected_400,
            "deleted": deleted,
            "fault_type": fault_type,
            "reversible": fault_type in REVERSIBLE_FAULT_TYPES,
            "message": _format_stop_message(
                clean_exp,
                fault_type,
                outcome=outcome,
                initial_state=initial_state,
                stop_issued=stop_issued,
                deleted=deleted,
                stop_rejected_400=stop_rejected_400,
            ),
        }
    except _TOOL_ERRORS as exc:
        return _error_response(exc, "FIT_ROLLBACK_ERROR")
