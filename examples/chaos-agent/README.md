# ChaosAgent

An open-source SRE resilience and chaos engineering assistant built on the **Google Agent Development Kit (ADK)** (`google-adk`) and **Gemini 4 Neon** (`gemini-4-neon`). ChaosAgent discovers Google Cloud App Hub topologies, analyzes resources for Single Points of Failure (SPOFs), and orchestrates human-in-the-loop (HITL), serverless, safety-gated fault injection workflows on Google Cloud.

> **Pre-GA Preview Notice (Google Cloud Fault Injection Testing):**
> ChaosAgent integrates with Google Cloud Fault Injection Testing (`faulttesting.googleapis.com/v1alpha`), which is a **Pre-GA Preview** API subject to Google Cloud Pre-GA Offerings Terms. Access to `v1alpha` may require project allowlisting, schema fields can evolve, and the execution backend currently supports only **`cloudSqlFailover`** (REGIONAL HA instances) and **`l7LbHttpFault`** (Layer 7 Application Load Balancers). See the [Support Matrix](#google-cloud-fit-support-matrix) below.

> This is not an officially supported Google product.

---

## Architecture

ChaosAgent enforces a **serverless-only execution boundary**: no Python tool starts a fault directly. Every experiment is prepared via FIT and executed strictly inside the packaged Cloud Workflows PromQL safety watchdog (`chaos_agent/workflows/safety_watchdog.yaml`), either immediately (`run_now=True` via Workflow Executions) or on a Cloud Scheduler cron trigger (`run_now=False`).

```mermaid
flowchart LR
    User([SRE / Operator]) -->|Prompt + HITL Approval| Agent[ChaosAgent<br/>ADK + Gemini 4 Neon]

    subgraph Discovery["Read-Only Discovery (7 Tools)"]
        Agent --> AppHub[App Hub API<br/>Apps & Topologies]
        Agent --> Asset[Cloud Asset Inventory<br/>+ Cloud SQL Admin HA]
        Agent --> MonDisc[Cloud Monitoring<br/>PromQL Descriptors]
        Agent --> FitDisc[Cloud FIT Discovery<br/>& Active Experiments]
    end

    subgraph Mutating["HITL-Gated Orchestration (3 Tools)"]
        Agent -->|require_confirmation=True| CreateFIT[create_fault_injection_test<br/>Template + Prepared Experiment]
        Agent -->|require_confirmation=True| DeployWF[deploy_safety_workflow<br/>Static safety_watchdog.yaml]
        Agent -->|require_confirmation=True| Rollback[rollback_fit_experiment<br/>Stop + Poll COMPLETED + Delete]
    end

    CreateFIT --> FIT[(Google Cloud FIT<br/>v1alpha)]
    Rollback --> FIT

    DeployWF -->|run_now=True| WFExec[Workflow Executions API<br/>Immediate One-Shot]
    DeployWF -->|run_now=False| Sched[Cloud Scheduler<br/>One-Shot or Recurring Cron]
    Sched --> WF[Cloud Workflows<br/>safety_watchdog.yaml]
    WFExec --> WF

    WF -->|1. Pre-flight + Polling + Post-check| PromQL[Cloud Monitoring<br/>PromQL API]
    WF -->|2. :start / :stop / DELETE ?force=true| FIT
    WF -->|3. One-shot self-pause| Sched
```

---

## Key Features

- **Topology & SPOF Discovery:** Lists App Hub applications (`list_apphub_applications`), inspects service/workload topologies (`get_app_topology`), queries Cloud Asset Inventory with live Cloud SQL HA checks (`get_resource_details`), and discovers FIT capabilities (`get_fit_capabilities`; note that the FIT `v1alpha` Preview `$discovery/rest` endpoint returns `403 PERMISSION_DENIED` for standard end-user ADC, so ChaosAgent automatically falls back to its built-in static capability registry).
- **Native ADK Human-in-the-Loop (HITL):** Exposes 7 read-only tools and 3 mutating tools (`create_fault_injection_test`, `rollback_fit_experiment`, `deploy_safety_workflow`) wrapped in `FunctionTool(..., require_confirmation=True)`.
- **Static, Injection-Free Watchdog (`safety_watchdog.yaml`):** Packaged as a standalone YAML file loaded via `importlib.resources` with zero string interpolation. Every experiment parameter (including PromQL query, threshold, comparison operator, stop timeout, and post-experiment recovery polling budget) is passed via runtime JSON `args`.
- **Fail-Closed, Reversibility-Aware Safety Watchdog:**
  - Evaluates pre-flight PromQL steady state before `:start`, aborting on empty vectors (`PROMQL_EMPTY_VECTOR`) or `NaN`/`Inf` samples (`PROMQL_NON_FINITE`).
  - **Reversible traffic faults (`l7LbHttpFault`):** Continuously polls PromQL during the fault window and automatically issues `POST :stop` on threshold breach or fail-closed telemetry loss, reverting the traffic injection if the experiment is still active (and truthfully reporting when it had already reached `COMPLETED` with no `:stop` issued). Envoy/xDS activation and rollback drain typically lag FIT control-plane transitions by roughly 2 to 3 minutes; use `duration >= 300s` when validating live data-plane impact.
  - **Non-reverting discrete failovers (`cloudSqlFailover`):** Enforces the pre-flight steady-state gate, waits in a bounded poll loop for FIT `COMPLETED` without falsely tripping mid-failover rollback on transient promotion drops, and runs post-failover steady-state recovery verification. Calling `:stop` cancels or cleans up only the FIT control-plane experiment and does **not** automatically fail the primary back to its original zone (manual failback or another failover is required). Unknown or untyped experiments default to non-reverting (`reversible: false`, fail-honest).
  - **Bounded Post-Experiment Recovery Polling (Fail-Closed):** After experiment cleanup (and after pausing any `one_shot=True` Scheduler job), `steady_state_after` polls PromQL immediately and retries up to `recovery_timeout_seconds` (default `300s`, `0` for single-shot) every `recovery_poll_interval_seconds` (default `20s`) to absorb Cloud Monitoring `ingestDelay` (e.g., up to `165s` on `cloudsql.googleapis.com/database/up`) and Envoy/xDS drain lag. If steady state does not recover or telemetry stays unavailable, the workflow logs `ERROR` and raises `POST_EXPERIMENT_STEADY_STATE_FAILED` or `POST_EXPERIMENT_TELEMETRY_UNAVAILABLE` so Cloud Workflows records `state: "FAILED"`.
  - Supports immediate monitored runs (`run_now=True`, creating zero Scheduler jobs), one-shot scheduled runs (with self-pause on completion/disarm), recurring cron runs (handling `PREPARING -> PREPARED` and skipping overlapping active runs), and out-of-band `mode: "alert_rollback"` triggers.
  - Cleans up cleanly (`GET -> POST :stop -> poll until COMPLETED -> DELETE ?force=true`) with a configurable stop timeout (default 180s for Cloud SQL HA failovers) and structured `stop_issued` / `initial_state` reporting.
- **Defense-in-Depth Guardrails:**
  - Fail-closed App Hub `PRODUCTION` and `MISSION_CRITICAL` protection across caller, target, and attached Host Projects (`PRODUCTION_TARGET_BLOCKED` unless `CHAOS_ALLOW_PRODUCTION=true`).
  - Strict Cloud SQL `REGIONAL` HA enforcement (`NON_HA_CLOUDSQL_INSTANCE`).
  - Outbound `https://*.googleapis.com` SSRF allowlisting on `GcpHttpSession`.
  - Ownership checks refusing to overwrite unmanaged Cloud Workflows or Cloud Scheduler jobs.
  - Consistent structured `{"status": "success" | "error", ...}` return contracts across all 10 ADK tools.

---

## Quickstart

Clone the repository and navigate to this example directory:

```bash
git clone https://github.com/GoogleCloudPlatform/professional-services.git
cd professional-services/examples/chaos-agent
```

### 1. Install

Python 3.11 or newer is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Configure Environment & Authentication

Copy `.env.example` to `.env` and populate your sandbox project details:

```bash
cp .env.example .env
```

Required variables in `.env`:

```bash
GOOGLE_CLOUD_PROJECT="your-sandbox-project-id"
# Vertex AI endpoint for Gemini 4 Standard PayGo ("global", "us", or "eu")
GOOGLE_CLOUD_LOCATION="global"
# Default regional GCP location for FIT, Workflows, Scheduler & scripts
CHAOS_DEFAULT_LOCATION="us-central1"
CHAOS_WORKFLOW_SA_EMAIL="chaos-workflow-sa@your-sandbox-project-id.iam.gserviceaccount.com"

# Gemini authentication for ADK (set ONE):
# Option A: Uses Google Cloud ADC / Vertex AI (Agent Platform)
GOOGLE_GENAI_USE_VERTEXAI="TRUE"
# Option B: Alternative Gemini Developer API (Google AI Studio)
# GEMINI_API_KEY="your-api-key"
```

> **Gemini 4 Endpoint & Access Note:**
> - On Google Cloud (`GOOGLE_GENAI_USE_VERTEXAI="TRUE"`), Gemini 4 Standard PayGo models (`gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-4-argon`) are served on **`global`**, **`us`**, and **`eu`** endpoints (not single-region `us-central1`). Keep `GOOGLE_CLOUD_LOCATION="global"` (or `"us"` / `"eu"`) for model inference and set `CHAOS_DEFAULT_LOCATION` (default: `us-central1`) for regional FIT, Cloud Workflows, Cloud Scheduler, and provisioning scripts. If `CHAOS_DEFAULT_LOCATION` is unset while `GOOGLE_CLOUD_LOCATION` is `global`, `us`, or `eu`, ChaosAgent automatically resolves regional calls to `us-central1`.
> - `gemini-4-neon` (GA, released November 18, 2026) is available to verified enterprise customers in select regions on Google Cloud Agent Platform (and on the paid tier of the Gemini Developer API). If your project does not have access or you want lower cost / AI Studio free tier, set `CHAOS_MODEL="gemini-4-hydrogen"` (publicly available GA, official upgrade from `gemini-3.8-flash`) or `CHAOS_MODEL="gemini-4-argon"` (publicly available GA with a 12-month support window through October 13, 2027 or later).

Authenticate locally with Google Cloud (setting the ADC quota project avoids `google.auth` warnings in `adk run` and shared-quota `429` errors):

```bash
gcloud auth login
gcloud auth application-default login
gcloud auth application-default set-quota-project "your-sandbox-project-id"
```

### 3. (Optional) Provision a Sandbox Demo App

To spin up an HA Regional Cloud SQL + Regional ALB + MIG demo app in a staging project along with the dedicated least-privilege workflow service account:

```bash
./scripts/deploy_ha_app.sh
# Tear down when finished to avoid ongoing charges:
./scripts/deploy_ha_app.sh --teardown
```

Or provision contrasting `ecommerce-staging` (testable) and `payments-prod` (blocked by default) topologies:

```bash
./scripts/setup_complex_apphub.sh
./scripts/register_apphub_resources.sh
# Tear down when finished:
./scripts/setup_complex_apphub.sh --teardown
```

### 4. Run ChaosAgent

```bash
# Interactive CLI
adk run chaos_agent/

# ADK Developer Web UI (loopback only; never bind to 0.0.0.0)
adk web chaos_agent/ --host 127.0.0.1 --port 8000
```

> **Interactive CLI HITL Confirmation (`adk run`):**
> In `adk run`, the `[HITL confirm]` prompt displays empty parentheses `()` for the pending tool call (ChaosAgent prints a plain-text summary of the exact tool parameters directly above it). Reply with exact `yes`, `y`, `true`, or `confirm` (case-insensitive) to approve; any other text, including longer sentences, rejects the tool call.

### 5. Run Offline Checks & Tests

```bash
GOOGLE_APPLICATION_CREDENTIALS=/nonexistent/missing.json python -m unittest discover -s tests -v
ruff check chaos_agent tests
mypy chaos_agent
bash -n scripts/*.sh
```

---

## Configuration Reference

All environment variables are read lazily at runtime and validated in `chaos_agent/config.py`:

| Variable | Default | Valid Range / Format | Description |
| :--- | :--- | :--- | :--- |
| `GOOGLE_CLOUD_PROJECT` | *(required if omitted)* | Valid GCP project ID (also falls back to `GCLOUD_PROJECT`) | Default project ID used by discovery and orchestration tools. |
| `GOOGLE_CLOUD_LOCATION` | `us-central1` (regional fallback) | `global`, `us`, `eu`, or valid GCP region | Vertex AI endpoint location for Gemini 4 inference (use `global`, `us`, or `eu` with `GOOGLE_GENAI_USE_VERTEXAI="TRUE"`). Used as the regional fallback only when `CHAOS_DEFAULT_LOCATION` is unset and this value is a single region. |
| `CHAOS_DEFAULT_LOCATION` | `us-central1` | Valid GCP region (rejects `global`, `us`, `eu`) | Default regional endpoint for FIT, Cloud Workflows, Cloud Scheduler, and provisioning scripts. Takes precedence over `GOOGLE_CLOUD_LOCATION`. |
| `CHAOS_WORKFLOW_SA_EMAIL` | *(required for workflows)* | `<name>@<project>.iam.gserviceaccount.com` | Customer-managed IAM service account bound to Cloud Workflows and Scheduler. |
| `CHAOS_MODEL` | `gemini-4-neon` | Gemini model ID | Overrides the Gemini model used by `build_chaos_agent()`. On Google Cloud Standard PayGo, Gemini 4 models use `global`, `us`, or `eu` endpoints; alternatives include `gemini-4-hydrogen` (public, lower cost) and `gemini-4-argon` (12+ month GA lifecycle). |
| `CHAOS_FIT_API_VERSION` | `v1alpha` | `^v[0-9]+(?:alpha[0-9]*\|beta[0-9]*)?$` | Google Cloud FIT REST API version segment. |
| `CHAOS_APPHUB_LOCATION` | `global` | Valid GCP location or `global` | Default App Hub location used by `get_app_topology`. |
| `CHAOS_ALLOW_PRODUCTION` | `false` | `true` / `false` | Permits targeting App Hub `PRODUCTION` or `MISSION_CRITICAL` resources. |
| `CHAOS_MAX_DURATION_SECONDS` | `3600` | `60..864000` | Upper blast-radius cap for experiment duration (seconds). |
| `CHAOS_MAX_FAULT_PERCENTAGE` | `100` | `1..100` | Upper cap for `l7LbHttpFault` traffic percentage (per-test default is `5%`). |
| `CHAOS_MAX_POLL_INTERVAL_SECONDS` | `300` | `5..3600` | Upper cap on watchdog PromQL polling interval (seconds). |
| `CHAOS_STOP_TIMEOUT_SECONDS` | `180` | `30..1800` | Maximum wait budget for FIT rollback to reach `COMPLETED`. |
| `CHAOS_RECOVERY_TIMEOUT_SECONDS` | `300` | `0..1800` | Post-experiment steady-state recovery polling budget in seconds (`0` runs a single immediate check). Absorbs Cloud Monitoring `ingestDelay` and Envoy/xDS drain lag. |
| `CHAOS_RECOVERY_POLL_INTERVAL_SECONDS` | `20` | `1..300` | Sleep interval between post-experiment steady-state recovery retries in seconds (clamped so total attempts stay `<= 120`). |
| `CHAOS_HTTP_TIMEOUT_SECONDS` | `30.0` | `1.0..300.0` | Per-request timeout for Google Cloud REST calls. |
| `CHAOS_POLL_DELAY_SECONDS` | `2.0` | `0.0..60.0` | Base retry/poll interval for FIT rollback and Workflow LRO polling. |
| `CHAOS_MAX_APPHUB_PAGES` | `25` | `1..500` | Maximum App Hub list pages before failing closed. |
| `CHAOS_MAX_EXPERIMENT_LIST_PAGES` | `25` | `1..500` | Maximum FIT `ListExperiments` pages before failing closed. |
| `CHAOS_TIMEZONE` | `TZ` / host / `UTC` | Valid IANA timezone | Explicit timezone override for `get_current_time()`. |

---

## Repository Structure

```text
chaos_agent/
├── __init__.py                     # NullHandler logging setup; exports root_agent & build_chaos_agent
├── agent.py                        # Gemini 4 Neon ADK agent, concise prompt, 10 tools (3 HITL)
├── config.py                       # Lazy validated environment configuration getters
├── gcp_client.py                   # GcpHttpSession (SSRF allowlist), structured error parsing & DI hooks
├── promql.py                       # GMP/DISTRIBUTION PromQL selector translation & query validation
├── resource_uri.py                 # Structured GCP URI parser and metadata sanitizer
├── validators.py                   # Strict project, SA, 5-field cron, duration & FIT validators
├── workflows/
│   └── safety_watchdog.yaml        # Static, parameterized Cloud Workflows safety watchdog state machine
└── tools/
    ├── apphub_tools.py             # App Hub discovery, host-project lookup & fail-closed prod guards
    ├── asset_tools.py              # Paginated Cloud Asset Inventory search & Cloud SQL HA enrichment
    ├── fit_client.py               # Low-level FIT REST client, template upsert & rollback lifecycle
    ├── fit_tools.py                # FIT capability discovery, experiment creation, listing & rollback tools
    ├── monitoring_tools.py         # Cloud Monitoring / GMP metric discovery & IANA time tool
    ├── workflow_client.py          # Workflows, Workflow Executions & Scheduler REST helpers
    └── workflow_tools.py           # deploy_safety_workflow tool & static YAML loader
scripts/
├── deploy_ha_app.sh                # FIT-ready HA staging lab + least-privilege SA + --teardown
├── setup_complex_apphub.sh         # Contrasting staging vs. protected prod topologies + --teardown
└── register_apphub_resources.sh    # GA gcloud apphub resource registration helper
```

---

## Required IAM Roles (Least Privilege)

| Layer | Principal | Required Roles |
| :--- | :--- | :--- |
| **Workflow Runtime** | `CHAOS_WORKFLOW_SA_EMAIL` | `roles/workflows.invoker`, `roles/faulttesting.operator`, `roles/monitoring.viewer`, `roles/logging.logWriter`, plus custom role granting `cloudscheduler.jobs.pause` |
| **Interactive Agent** | Local User / ADC | `roles/apphub.viewer`, `roles/cloudasset.viewer`, `roles/cloudsql.viewer`, `roles/monitoring.viewer`, `roles/faulttesting.operator`, `roles/serviceusage.serviceUsageConsumer`, `roles/workflows.editor`, `roles/workflows.invoker`, `roles/cloudscheduler.admin`, `roles/iam.serviceAccountUser` (scoped to `CHAOS_WORKFLOW_SA_EMAIL`) |
| **Demo Lab Provisioning** | Sandbox Admin | `roles/editor`, `roles/serviceusage.serviceUsageAdmin`, `roles/resourcemanager.projectIamAdmin`, `roles/iam.roleAdmin` |

---

## Google Cloud FIT Support Matrix

| Target Resource | FIT Action | Status | Notes |
| :--- | :--- | :---: | :--- |
| **Cloud SQL (HA)** | `cloudSqlFailover` | **Supported** | Requires `availabilityType: REGIONAL`. Fails closed on lookup errors or `ZONAL` instances. **Non-reverting one-way zonal promotion:** stopping or completing the FIT experiment cancels only the FIT resource and does not automatically fail the primary back to its original zone (manual failback required). |
| **L7 Application Load Balancer** | `l7LbHttpFault` | **Supported** | Continuous, **reversible** fault supporting HTTP `abort` (`500..599`, default `503`) and `delay` (`0 < delay <= 10s`, default `3.5s`). Auto-resolves `backendService`. Reverts on `POST :stop` or duration expiry. Envoy/xDS activation and rollback drain typically lag FIT control-plane transitions by 2 to 3 minutes; use `duration >= 300s` for live data-plane tests (`create_fault_injection_test` returns a non-blocking warning below `180s`). |
| **Compute Engine VMs / MIGs** | `gceFailCompute` | **Unsupported** | Blocked at tool boundary (`UNSUPPORTED_FAULT_TYPE`); unsupported by the FIT `v1alpha` Preview backend (`501 UNIMPLEMENTED`) and no ChaosAgent payload builder is implemented yet. |
| **GKE Clusters** | `gkeFailCompute` | **Unsupported** | Blocked at tool boundary (`UNSUPPORTED_FAULT_TYPE`); unsupported by the FIT `v1alpha` Preview backend and no ChaosAgent payload builder is implemented yet. |

---

## Safety, Security & License

Please read [SAFETY.md](SAFETY.md) before operating ChaosAgent in shared environments. ChaosAgent is licensed under the [Apache License 2.0](../../LICENSE).
