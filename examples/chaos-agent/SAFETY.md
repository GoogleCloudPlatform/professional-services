# Operational Safety & Security

## Blast-Radius Warning

ChaosAgent intentionally injects real infrastructure faults (such as Cloud SQL HA failovers and Layer 7 HTTP aborts/delays) into Google Cloud resources. Misconfiguration or overly broad IAM permissions can cause service disruption.

Before running ChaosAgent against any project:

1. **Start in isolated staging or sandbox projects.** Keep `CHAOS_ALLOW_PRODUCTION` unset or `false` unless you have explicit change-control approval.
2. **Use a dedicated least-privilege workflow service account.** Never bind `CHAOS_WORKFLOW_SA_EMAIL` to the default Compute Engine or App Engine service accounts; ChaosAgent enforces a customer-managed IAM service account (`<name>@<project>.iam.gserviceaccount.com`).
3. **Never expose `adk web` publicly.** Always bind the ADK Developer Web UI to loopback (`--host 127.0.0.1`) because it executes tools using local Application Default Credentials (ADC).
4. **Preserve human-in-the-loop (HITL) confirmations.** All mutating tools (`create_fault_injection_test`, `rollback_fit_experiment`, `deploy_safety_workflow`) require explicit confirmation via ADK `FunctionTool(..., require_confirmation=True)`.

## Built-In Safety Guardrails

- **Production Blocking (Fail-Closed):** App Hub targets labeled `PRODUCTION` or `MISSION_CRITICAL` (directly or inherited from an App Hub Host Project) are rejected with `PRODUCTION_TARGET_BLOCKED` unless `CHAOS_ALLOW_PRODUCTION=true`. Unreachable App Hub locations or truncated pagination also fail closed.
- **Cloud SQL HA Enforcement & One-Way Failover Disclosure:** `cloudSqlFailover` is blocked unless live Cloud SQL Admin inspection confirms `settings.availabilityType == "REGIONAL"`. Note that `cloudSqlFailover` performs a discrete, **one-way zonal promotion** (`sqladmin.instances.failover`): stopping or completing the FIT experiment only stops or cleans up the FIT control-plane resource and does **not** automatically return the Cloud SQL primary instance to its original zone. Returning the primary to its original zone requires a manual failback (or a second failover experiment).
- **Serverless-Only Execution:** No Python tool directly starts a fault experiment. Faults only start inside the packaged Cloud Workflows safety watchdog (`chaos_agent/workflows/safety_watchdog.yaml`), which enforces pre-flight PromQL gates (failing closed on empty vectors or non-finite samples), automatically stops active reversible traffic faults (`l7LbHttpFault`) on steady-state breach or telemetry loss, and waits for completion plus post-failover recovery verification on non-reverting faults (`cloudSqlFailover`).
- **SSRF Protection:** Outbound REST requests from `GcpHttpSession` are strictly allowlisted to `https://*.googleapis.com` with no embedded credentials or path traversal.
- **Resource Ownership Guards:** ChaosAgent refuses to overwrite Cloud Workflows or Cloud Scheduler jobs that lack its `managed-by: chaos-agent` / `[managed-by:chaos-agent]` ownership markers.

## Least-Privilege IAM Summary

- **Workflow Runtime SA (`CHAOS_WORKFLOW_SA_EMAIL`):** `roles/workflows.invoker`, `roles/faulttesting.operator`, `roles/monitoring.viewer`, `roles/logging.logWriter`, and a custom role containing only `cloudscheduler.jobs.pause`.
- **Interactive Operator (ADC):** `roles/apphub.viewer`, `roles/cloudasset.viewer`, `roles/cloudsql.viewer`, `roles/monitoring.viewer`, `roles/faulttesting.operator`, `roles/serviceusage.serviceUsageConsumer`, `roles/workflows.editor`, `roles/workflows.invoker`, `roles/cloudscheduler.admin`, and `roles/iam.serviceAccountUser` scoped strictly to `CHAOS_WORKFLOW_SA_EMAIL`.

## Reporting Security Issues

Please do **not** open a public GitHub issue for security vulnerabilities.

Instead, report security issues privately through one of the following channels:

- The repository's **Security** tab (**Security Advisories**).
- Google's Vulnerability Reward Program at [https://bughunters.google.com/](https://bughunters.google.com/).
- Email at `professional-services-oss@google.com`.

Include a description of the affected files or endpoints, minimal reproduction steps, and potential blast radius or privilege-escalation impact.
