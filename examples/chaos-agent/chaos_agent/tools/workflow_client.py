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

"""Low-level Cloud Workflows, Workflow Executions, and Cloud Scheduler REST helpers."""

import base64
from dataclasses import dataclass
import json
import time
from typing import Any

from ..config import get_poll_delay_seconds
from ..gcp_client import GcpApiError, is_transient_error, parse_gcp_error

WORKFLOWS_API_BASE = "https://workflows.googleapis.com/v1"
WORKFLOW_EXECUTIONS_API_BASE = "https://workflowexecutions.googleapis.com/v1"
SCHEDULER_API_BASE = "https://cloudscheduler.googleapis.com/v1"
CLOUD_PLATFORM_OAUTH_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

WORKFLOW_LRO_MAX_ATTEMPTS = 15
MANAGED_BY_LABEL_KEY = "managed-by"
MANAGED_BY_LABEL_VAL = "chaos-agent"
MANAGED_BY_SCHEDULER_TAG = "[managed-by:chaos-agent]"


@dataclass(frozen=True)
class DeployWorkflowConfig:
    """Validated deployment configuration for the safety watchdog workflow."""

    project_id: str
    location: str
    fit_api_version: str
    workflow_id: str
    experiment_name: str
    template_id: str
    target_resource: str
    sa_email: str
    run_now: bool
    one_shot: bool
    cron_schedule: str
    scheduler_job_id: str
    scheduler_job_name: str
    timezone: str
    duration_seconds: int
    poll_interval_seconds: int
    stop_timeout_seconds: int
    recovery_timeout_seconds: int
    recovery_poll_interval_seconds: int
    threshold: float
    promql_query: str
    metric_name_human: str
    comparison_operator: str
    fault_type: str = ""
    reversible: bool = False
    reversibility_note: str = ""


def preflight_scheduler_region(session: Any, cfg: DeployWorkflowConfig) -> None:
    """Verifies Cloud Scheduler availability in the target region before deploying a workflow."""
    sched_parent = f"{SCHEDULER_API_BASE}/projects/{cfg.project_id}/locations/{cfg.location}"
    loc_res = session.get(sched_parent)
    if loc_res.status_code == 404:
        raise ValueError(
            f"Cloud Scheduler is not supported in region '{cfg.location}' for project '{cfg.project_id}'."
        )
    if loc_res.status_code != 200:
        err = parse_gcp_error(loc_res)
        raise GcpApiError(
            f"Cloud Scheduler region preflight failed: {err.summary()}",
            error_code="SCHEDULER_PREFLIGHT_ERROR",
            http_status=err.http_status,
        )


def poll_workflow_operation(session: Any, workflow_id: str, op_name: str) -> None:
    """Polls a Cloud Workflows LRO, failing fast on non-transient HTTP errors."""
    lro_delay = get_poll_delay_seconds()
    for attempt in range(WORKFLOW_LRO_MAX_ATTEMPTS):
        op_res = session.get(f"{WORKFLOWS_API_BASE}/{op_name}")
        if op_res.status_code == 200:
            op_json = op_res.json() if op_res.text else {}
            if op_json.get("done"):
                if "error" in op_json:
                    err_msg = (op_json["error"] or {}).get("message", "Unknown compilation error")
                    raise GcpApiError(
                        f"Cloud Workflows compilation error: {err_msg}",
                        error_code="WORKFLOW_COMPILATION_ERROR",
                    )
                return
        elif not (is_transient_error(op_res) and attempt + 1 < WORKFLOW_LRO_MAX_ATTEMPTS):
            err = parse_gcp_error(op_res)
            raise GcpApiError(
                f"Cloud Workflows operation poll failed for '{workflow_id}': {err.summary()}",
                error_code="WORKFLOW_LRO_ERROR",
                http_status=err.http_status,
            )
        if attempt + 1 < WORKFLOW_LRO_MAX_ATTEMPTS:
            time.sleep(lro_delay)
    raise GcpApiError(
        f"Timed out waiting for Cloud Workflow '{workflow_id}' operation '{op_name}'.",
        error_code="WORKFLOW_LRO_TIMEOUT",
    )


def _workflow_service_account_resource(sa_email: str, fallback_project: str) -> str:
    """Builds the Cloud Workflows serviceAccount resource name, supporting cross-project SAs."""
    suffix = ".iam.gserviceaccount.com"
    sa_project = fallback_project
    if "@" in sa_email and sa_email.endswith(suffix):
        host_project = sa_email.split("@", 1)[1][: -len(suffix)]
        if host_project:
            if "." in host_project:
                proj_part, domain_part = host_project.split(".", 1)
                sa_project = f"{domain_part}:{proj_part}"
            else:
                sa_project = host_project
    return f"projects/{sa_project}/serviceAccounts/{sa_email}"


def deploy_and_await_workflow(
    session: Any, cfg: DeployWorkflowConfig, workflow_yaml: str
) -> Any:
    """Creates or updates a managed Cloud Workflow and waits for compilation LRO completion."""
    wf_parent = f"{WORKFLOWS_API_BASE}/projects/{cfg.project_id}/locations/{cfg.location}"
    wf_url = f"{wf_parent}/workflows/{cfg.workflow_id}"
    wf_payload: dict[str, Any] = {
        "description": f"ChaosAgent safety watchdog for {cfg.experiment_name} ({cfg.fault_type or 'untyped'}).",
        "labels": {MANAGED_BY_LABEL_KEY: MANAGED_BY_LABEL_VAL},
        "sourceContents": workflow_yaml,
        "serviceAccount": _workflow_service_account_resource(cfg.sa_email, cfg.project_id),
    }

    check_res = session.get(wf_url)
    if check_res.status_code == 200:
        existing_labels = (check_res.json() if check_res.text else {}).get("labels") or {}
        if existing_labels.get(MANAGED_BY_LABEL_KEY) != MANAGED_BY_LABEL_VAL:
            raise GcpApiError(
                f"Refusing to overwrite unmanaged Cloud Workflow '{cfg.workflow_id}'.",
                error_code="UNMANAGED_WORKFLOW_CONFLICT",
            )
        wf_res = session.patch(
            wf_url,
            json=wf_payload,
            params={"updateMask": "sourceContents,description,serviceAccount,labels"},
        )
    elif check_res.status_code == 404:
        wf_res = session.post(f"{wf_parent}/workflows?workflowId={cfg.workflow_id}", json=wf_payload)
    else:
        err = parse_gcp_error(check_res)
        raise GcpApiError(
            f"Failed checking Cloud Workflow: {err.summary()}",
            error_code="WORKFLOW_API_ERROR",
            http_status=err.http_status,
        )

    if wf_res.status_code not in (200, 201):
        err = parse_gcp_error(wf_res)
        raise GcpApiError(
            f"Failed deploying Cloud Workflow: {err.summary()}",
            error_code="WORKFLOW_API_ERROR",
            http_status=err.http_status,
        )

    wf_json = wf_res.json() if wf_res.text else {}
    op_name = wf_json.get("name") if isinstance(wf_json, dict) else None
    if op_name:
        poll_workflow_operation(session, cfg.workflow_id, str(op_name))
    return wf_json or "Updated"


def trigger_immediate_execution(
    session: Any,
    cfg: DeployWorkflowConfig,
    execution_url: str,
    runtime_args: dict[str, Any],
    wf_details: Any,
) -> dict[str, Any]:
    """Starts one immediate monitored execution via workflowexecutions.googleapis.com/v1."""
    exec_res = session.post(execution_url, json={"argument": json.dumps(runtime_args)})
    if exec_res.status_code not in (200, 201):
        err = parse_gcp_error(exec_res)
        raise GcpApiError(
            f"Workflow Executions API failed: {err.summary()}",
            error_code="WORKFLOW_EXECUTION_ERROR",
            http_status=err.http_status,
        )
    exec_json = exec_res.json() if exec_res.text else {}
    return {
        "status": "success",
        "execution_mode": "immediate_workflow_execution",
        "workflow_id": cfg.workflow_id,
        "execution_name": exec_json.get("name", ""),
        "execution_state": exec_json.get("state", "ACTIVE"),
        "scheduler_job_id": None,
        "experiment_name": cfg.experiment_name,
        "template_id": cfg.template_id,
        "fault_type": cfg.fault_type,
        "reversible": cfg.reversible,
        "reversibility_note": cfg.reversibility_note,
        "schedule": "immediate (run_now=True)",
        "one_shot": True,
        "run_now": True,
        "effective_poll_interval_seconds": cfg.poll_interval_seconds,
        "recovery_timeout_seconds": cfg.recovery_timeout_seconds,
        "recovery_poll_interval_seconds": cfg.recovery_poll_interval_seconds,
        "trigger_frequency": "immediate",
        "timezone": cfg.timezone,
        "details": {"workflow": wf_details, "execution": exec_json},
    }


def reconcile_scheduler_job(
    session: Any,
    cfg: DeployWorkflowConfig,
    execution_url: str,
    runtime_args: dict[str, Any],
    wf_details: Any,
) -> dict[str, Any]:
    """Creates or updates a managed Cloud Scheduler trigger and resumes PAUSED jobs."""
    sched_parent = f"{SCHEDULER_API_BASE}/projects/{cfg.project_id}/locations/{cfg.location}"
    sched_url = f"{sched_parent}/jobs/{cfg.scheduler_job_id}"
    encoded_body = base64.b64encode(
        json.dumps({"argument": json.dumps(runtime_args)}).encode("utf-8")
    ).decode("ascii")
    sched_payload = {
        "name": cfg.scheduler_job_name,
        "description": (
            f"Trigger for ChaosAgent workflow '{cfg.workflow_id}' "
            f"({cfg.experiment_name}) {MANAGED_BY_SCHEDULER_TAG}."
        ),
        "schedule": cfg.cron_schedule,
        "timeZone": cfg.timezone,
        "httpTarget": {
            "uri": execution_url,
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": encoded_body,
            "oauthToken": {
                "serviceAccountEmail": cfg.sa_email,
                "scope": CLOUD_PLATFORM_OAUTH_SCOPE,
            },
        },
    }

    check_sched = session.get(sched_url)
    existing_state = ""
    if check_sched.status_code == 200:
        existing = check_sched.json() if check_sched.text else {}
        if MANAGED_BY_SCHEDULER_TAG not in (existing.get("description") or ""):
            raise GcpApiError(
                f"Refusing to overwrite unmanaged Scheduler job '{cfg.scheduler_job_id}'.",
                error_code="UNMANAGED_SCHEDULER_CONFLICT",
            )
        existing_state = str(existing.get("state") or "").upper()
        sched_res = session.patch(
            sched_url,
            json=sched_payload,
            params={"updateMask": "schedule,timeZone,httpTarget,description"},
        )
    elif check_sched.status_code == 404:
        sched_res = session.post(f"{sched_parent}/jobs", json=sched_payload)
    else:
        err = parse_gcp_error(check_sched)
        raise GcpApiError(
            f"Failed checking Scheduler job: {err.summary()}",
            error_code="SCHEDULER_API_ERROR",
            http_status=err.http_status,
        )

    if sched_res.status_code not in (200, 201):
        err = parse_gcp_error(sched_res)
        raise GcpApiError(
            f"Failed saving Scheduler job: {err.summary()}",
            error_code="SCHEDULER_API_ERROR",
            http_status=err.http_status,
        )

    sched_details: Any = sched_res.json() if sched_res.text else "Updated"
    patched_state = (
        str(sched_details.get("state") or "").upper() if isinstance(sched_details, dict) else ""
    )
    resumed_from_paused = False
    if existing_state == "PAUSED" or patched_state == "PAUSED":
        resume_res = session.post(f"{sched_url}:resume", json={})
        if resume_res.status_code not in (200, 201):
            err = parse_gcp_error(resume_res)
            raise GcpApiError(
                f"Failed resuming PAUSED Scheduler job: {err.summary()}",
                error_code="SCHEDULER_RESUME_ERROR",
                http_status=err.http_status,
            )
        resumed_from_paused = True
        sched_details = resume_res.json() if resume_res.text else sched_details

    return {
        "status": "success",
        "execution_mode": "scheduled_cron",
        "workflow_id": cfg.workflow_id,
        "scheduler_job_id": cfg.scheduler_job_id,
        "scheduler_job_name": cfg.scheduler_job_name,
        "resumed_from_paused": resumed_from_paused,
        "experiment_name": cfg.experiment_name,
        "template_id": cfg.template_id,
        "fault_type": cfg.fault_type,
        "reversible": cfg.reversible,
        "reversibility_note": cfg.reversibility_note,
        "schedule": f"{cfg.cron_schedule} ({cfg.timezone})",
        "one_shot": cfg.one_shot,
        "run_now": False,
        "effective_poll_interval_seconds": cfg.poll_interval_seconds,
        "recovery_timeout_seconds": cfg.recovery_timeout_seconds,
        "recovery_poll_interval_seconds": cfg.recovery_poll_interval_seconds,
        "trigger_frequency": cfg.cron_schedule,
        "timezone": cfg.timezone,
        "details": {"workflow": wf_details, "scheduler": sched_details},
    }
