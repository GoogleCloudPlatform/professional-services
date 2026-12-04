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

"""ADK tool for deploying the static Cloud Workflows safety watchdog and Scheduler trigger."""

from dataclasses import replace
import importlib.resources
import logging
import math
import re
from typing import Any

from google.auth.exceptions import GoogleAuthError
import requests

from ..config import (
    MAX_RECOVERY_POLL_INTERVAL_SECONDS,
    MAX_RECOVERY_TIMEOUT_SECONDS,
    get_fit_api_version,
    get_max_poll_interval_seconds,
    get_recovery_poll_interval_seconds,
    get_recovery_timeout_seconds,
    get_stop_timeout_seconds,
    get_workflow_sa_email,
)
from ..gcp_client import GcpApiError, get_session
from ..validators import (
    clean_resource_path,
    parse_duration_seconds,
    resolve_project_id,
    sanitize_gcp_identifier,
    validate_cron_schedule,
    validate_location,
    validate_promql_query,
    validate_service_account_email,
    validate_timezone,
)
from .apphub_tools import check_apphub_protection
from .fit_client import lookup_experiment_fault_type
from .fit_tools import REVERSIBLE_FAULT_TYPES, normalize_canonical_fault_type, reversibility_note_for
from .monitoring_tools import get_available_metrics, get_current_time
from .workflow_client import (
    WORKFLOW_EXECUTIONS_API_BASE,
    DeployWorkflowConfig,
    deploy_and_await_workflow,
    preflight_scheduler_region,
    reconcile_scheduler_job,
    trigger_immediate_execution,
)

logger = logging.getLogger("chaos_agent")

ALLOWED_COMPARISON_OPERATORS = frozenset({">", ">=", "<", "<="})
MAX_WORKFLOW_POLLS = 2000
MAX_RECOVERY_ATTEMPTS = 120

__all__ = [
    "ALLOWED_COMPARISON_OPERATORS",
    "deploy_safety_workflow",
    "get_available_metrics",
    "get_current_time",
    "load_safety_watchdog_yaml",
]


def load_safety_watchdog_yaml() -> str:
    """Loads the packaged static safety_watchdog.yaml Cloud Workflows definition."""
    return (
        importlib.resources.files("chaos_agent.workflows")
        .joinpath("safety_watchdog.yaml")
        .read_text(encoding="utf-8")
    )


def _sanitize_human_label(label: str) -> str:
    cleaned = re.sub(r"[\"'`$\\{}\r\n]+", " ", (label or "metric")).strip()
    return re.sub(r"\s+", " ", cleaned) or "metric"


def _validate_deploy_inputs(
    *,
    project_id: str,
    location: str,
    workflow_id: str,
    scheduler_job_id: str,
    cron_schedule: str,
    target_resource: str,
    experiment_name: str,
    duration_seconds: int,
    poll_interval_seconds: int,
    recovery_timeout_seconds: int | None,
    recovery_poll_interval_seconds: int | None,
    threshold: float,
    promql_query: str,
    metric_name_human: str,
    comparison_operator: str,
    timezone: str,
    template_id: str,
    one_shot: bool,
    run_now: bool,
) -> DeployWorkflowConfig:
    resolved_project = resolve_project_id(project_id)
    resolved_location = validate_location(location, allow_wildcard=False)
    clean_wf_id = sanitize_gcp_identifier(workflow_id, prefix="wf")
    clean_exp_name = sanitize_gcp_identifier(experiment_name, prefix="exp")
    resolved_tpl_id = sanitize_gcp_identifier(template_id or f"tpl-{clean_exp_name}", prefix="tpl")
    if not (target_resource or "").strip():
        raise ValueError("target_resource is required to deploy a safety workflow.")
    clean_resource_path(target_resource)

    clean_cron = (cron_schedule or "").strip()
    if run_now:
        if clean_cron:
            raise ValueError("Cannot combine run_now=True with cron_schedule.")
        effective_one_shot, clean_sched_id, sched_job_name = True, "", ""
    else:
        clean_cron = validate_cron_schedule(clean_cron)
        effective_one_shot = bool(one_shot)
        clean_sched_id = sanitize_gcp_identifier(
            scheduler_job_id or f"sched-{clean_wf_id}", prefix="sched"
        )
        sched_job_name = (
            f"projects/{resolved_project}/locations/{resolved_location}/jobs/{clean_sched_id}"
        )

    clean_tz = validate_timezone(timezone or "UTC")
    effective_duration = parse_duration_seconds(duration_seconds)
    if isinstance(poll_interval_seconds, bool) or int(poll_interval_seconds) <= 0:
        raise ValueError(f"poll_interval_seconds must be positive (got {poll_interval_seconds}).")
    min_safe_poll = max(1, math.ceil(effective_duration / MAX_WORKFLOW_POLLS))
    effective_poll = max(
        min(int(poll_interval_seconds), effective_duration, get_max_poll_interval_seconds()),
        min_safe_poll,
    )

    if recovery_timeout_seconds is None:
        effective_recovery_timeout = get_recovery_timeout_seconds()
    else:
        if isinstance(recovery_timeout_seconds, bool) or not isinstance(recovery_timeout_seconds, int):
            raise ValueError(
                f"recovery_timeout_seconds must be an integer between 0 and {MAX_RECOVERY_TIMEOUT_SECONDS} "
                f"(got {recovery_timeout_seconds!r})."
            )
        if recovery_timeout_seconds < 0 or recovery_timeout_seconds > MAX_RECOVERY_TIMEOUT_SECONDS:
            raise ValueError(
                f"recovery_timeout_seconds must be between 0 and {MAX_RECOVERY_TIMEOUT_SECONDS} "
                f"(got {recovery_timeout_seconds})."
            )
        effective_recovery_timeout = recovery_timeout_seconds

    if recovery_poll_interval_seconds is None:
        raw_recovery_poll = get_recovery_poll_interval_seconds()
    else:
        if isinstance(recovery_poll_interval_seconds, bool) or not isinstance(
            recovery_poll_interval_seconds, int
        ):
            raise ValueError(
                f"recovery_poll_interval_seconds must be a positive integer "
                f"(got {recovery_poll_interval_seconds!r})."
            )
        if recovery_poll_interval_seconds <= 0:
            raise ValueError(
                f"recovery_poll_interval_seconds must be positive (got {recovery_poll_interval_seconds})."
            )
        raw_recovery_poll = recovery_poll_interval_seconds

    max_recovery_attempts = min(MAX_RECOVERY_ATTEMPTS, MAX_WORKFLOW_POLLS)
    if effective_recovery_timeout == 0:
        effective_recovery_poll = min(raw_recovery_poll, MAX_RECOVERY_POLL_INTERVAL_SECONDS)
    else:
        min_safe_recovery_poll = max(
            1, math.ceil(effective_recovery_timeout / (max_recovery_attempts - 1))
        )
        effective_recovery_poll = max(
            min(raw_recovery_poll, effective_recovery_timeout, MAX_RECOVERY_POLL_INTERVAL_SECONDS),
            min_safe_recovery_poll,
        )

    clean_op = (comparison_operator or ">").strip()
    if clean_op not in ALLOWED_COMPARISON_OPERATORS:
        raise ValueError(
            f"Unsupported comparison_operator '{comparison_operator}'. "
            f"Allowed: {sorted(ALLOWED_COMPARISON_OPERATORS)}."
        )
    if isinstance(threshold, bool):
        raise ValueError("Invalid threshold: boolean is not allowed.")
    numeric_threshold = float(threshold)
    if math.isnan(numeric_threshold) or math.isinf(numeric_threshold):
        raise ValueError(f"Invalid non-finite threshold value: {threshold}.")

    sa_email = get_workflow_sa_email()
    if not sa_email:
        raise ValueError(
            "CHAOS_WORKFLOW_SA_EMAIL is required to deploy Cloud Workflows and Scheduler jobs."
        )
    validate_service_account_email(sa_email)

    return DeployWorkflowConfig(
        project_id=resolved_project,
        location=resolved_location,
        fit_api_version=get_fit_api_version(),
        workflow_id=clean_wf_id,
        experiment_name=clean_exp_name,
        template_id=resolved_tpl_id,
        target_resource=target_resource,
        sa_email=sa_email,
        run_now=run_now,
        one_shot=effective_one_shot,
        cron_schedule=clean_cron,
        scheduler_job_id=clean_sched_id,
        scheduler_job_name=sched_job_name,
        timezone=clean_tz,
        duration_seconds=effective_duration,
        poll_interval_seconds=effective_poll,
        stop_timeout_seconds=get_stop_timeout_seconds(),
        recovery_timeout_seconds=effective_recovery_timeout,
        recovery_poll_interval_seconds=effective_recovery_poll,
        threshold=numeric_threshold,
        promql_query=validate_promql_query(promql_query),
        metric_name_human=_sanitize_human_label(metric_name_human),
        comparison_operator=clean_op,
    )


def deploy_safety_workflow(
    project_id: str,
    location: str,
    workflow_id: str,
    scheduler_job_id: str = "",
    cron_schedule: str = "",
    target_resource: str = "",
    experiment_name: str = "",
    duration_seconds: int = 300,
    poll_interval_seconds: int = 30,
    threshold: float = 0.0,
    promql_query: str = "",
    metric_name_human: str = "",
    comparison_operator: str = ">",
    timezone: str = "UTC",
    template_id: str = "",
    one_shot: bool = False,
    run_now: bool = False,
    fault_type: str = "",
    recovery_timeout_seconds: int | None = None,
    recovery_poll_interval_seconds: int | None = None,
) -> dict[str, Any]:
    """
    Deploys the static fail-closed Cloud Workflows safety watchdog and starts either
    an immediate monitored execution (run_now=True, zero Scheduler job) or a Cloud
    Scheduler cron trigger (run_now=False).

    For reversible faults (`l7LbHttpFault`), the watchdog polls PromQL and issues
    `POST :stop` on threshold deviation or telemetry loss. For non-reverting discrete
    faults (`cloudSqlFailover`, or unknown/untyped faults), it enforces the pre-flight
    gate and waits for `COMPLETED`. After normal (non-rolled-back) completion and
    cleanup, the watchdog polls PromQL for up to `recovery_timeout_seconds` (default
    300s, `0` for single-shot) every `recovery_poll_interval_seconds` (default 20s) to
    absorb telemetry ingestDelay and Envoy/xDS drain lag, raising a structured error
    (`state: FAILED`) if steady state does not recover or telemetry remains unavailable.
    Out-of-band `alert_rollback`, pre-flight abort, and mid-flight rollback exit early
    without running `steady_state_after`.
    """
    try:
        requested_fault = normalize_canonical_fault_type(fault_type)
        cfg = _validate_deploy_inputs(
            project_id=project_id,
            location=location,
            workflow_id=workflow_id,
            scheduler_job_id=scheduler_job_id,
            cron_schedule=cron_schedule,
            target_resource=target_resource,
            experiment_name=experiment_name,
            duration_seconds=duration_seconds,
            poll_interval_seconds=poll_interval_seconds,
            recovery_timeout_seconds=recovery_timeout_seconds,
            recovery_poll_interval_seconds=recovery_poll_interval_seconds,
            threshold=threshold,
            promql_query=promql_query,
            metric_name_human=metric_name_human,
            comparison_operator=comparison_operator,
            timezone=timezone,
            template_id=template_id,
            one_shot=one_shot,
            run_now=run_now,
        )
        session = get_session()
        protected_reason = check_apphub_protection(
            cfg.project_id, cfg.target_resource, session=session
        )
        if protected_reason:
            return {
                "status": "error",
                "error_code": "PRODUCTION_TARGET_BLOCKED",
                "message": (
                    f"Refusing to deploy safety workflow for protected App Hub resource "
                    f"'{cfg.target_resource}' ({protected_reason}). Set CHAOS_ALLOW_PRODUCTION=true to override."
                ),
            }
        if not cfg.run_now:
            preflight_scheduler_region(session, cfg)

        detected_fault, lookup_error = lookup_experiment_fault_type(
            session, cfg.project_id, cfg.location, cfg.experiment_name, template_id=cfg.template_id
        )
        if lookup_error:
            if requested_fault:
                return {
                    "status": "error",
                    "error_code": "FAULT_TYPE_VERIFICATION_ERROR",
                    "message": (
                        f"Unable to verify fault_type for experiment '{cfg.experiment_name}' against FIT "
                        f"({lookup_error}); refusing to deploy with unverified fault_type '{requested_fault}'."
                    ),
                }
            logger.warning(
                "Unable to auto-detect fault_type for '%s' (%s); proceeding fail-honest with reversible=False.",
                cfg.experiment_name,
                lookup_error,
            )
        if requested_fault and detected_fault and requested_fault != detected_fault:
            return {
                "status": "error",
                "error_code": "INVALID_ARGUMENT",
                "message": (
                    f"Mismatch: experiment '{cfg.experiment_name}' uses '{detected_fault}', "
                    f"not '{requested_fault}'."
                ),
            }
        canonical_fault = requested_fault or detected_fault
        reversible = canonical_fault in REVERSIBLE_FAULT_TYPES
        cfg = replace(
            cfg,
            fault_type=canonical_fault,
            reversible=reversible,
            reversibility_note=reversibility_note_for(canonical_fault),
        )

        wf_details = deploy_and_await_workflow(session, cfg, load_safety_watchdog_yaml())
        execution_url = (
            f"{WORKFLOW_EXECUTIONS_API_BASE}/projects/{cfg.project_id}"
            f"/locations/{cfg.location}/workflows/{cfg.workflow_id}/executions"
        )
        runtime_args: dict[str, Any] = {
            "mode": "scheduled_chaos",
            "one_shot": cfg.one_shot,
            "project_id": cfg.project_id,
            "location": cfg.location,
            "fit_api_version": cfg.fit_api_version,
            "experiment_name": cfg.experiment_name,
            "template_id": cfg.template_id,
            "fault_type": cfg.fault_type,
            "reversible": cfg.reversible,
            "scheduler_job_name": cfg.scheduler_job_name,
            "promql_query": cfg.promql_query,
            "metric_threshold": cfg.threshold,
            "comparison_operator": cfg.comparison_operator,
            "metric_name_human": cfg.metric_name_human,
            "duration_seconds": cfg.duration_seconds,
            "poll_interval_seconds": cfg.poll_interval_seconds,
            "stop_timeout_seconds": cfg.stop_timeout_seconds,
            "recovery_timeout_seconds": cfg.recovery_timeout_seconds,
            "recovery_poll_interval_seconds": cfg.recovery_poll_interval_seconds,
        }
        if cfg.run_now:
            return trigger_immediate_execution(session, cfg, execution_url, runtime_args, wf_details)
        return reconcile_scheduler_job(session, cfg, execution_url, runtime_args, wf_details)
    except (ValueError, GcpApiError, GoogleAuthError, requests.RequestException) as exc:
        code = getattr(
            exc,
            "error_code",
            "INVALID_ARGUMENT" if isinstance(exc, ValueError) else "WORKFLOW_DEPLOY_ERROR",
        )
        return {"status": "error", "error_code": code, "message": str(exc)}
