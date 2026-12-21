# Compute Engine Reservation Manager

A Python service that reconciles Google Cloud Compute Engine capacity reservations in a **central project** against live running Compute Engine VM and optional **GKE Autopilot custom Compute Class** node usage discovered across an organization, folder, or project via **Cloud Asset Inventory (CAI)**.

It runs in three modes from the exact same codebase:
1. **Cloud Run Function (2nd gen)** — HTTP trigger (`src/main.py:sync_reservations`) deployed directly from `src/`.
2. **Cloud Run v2 Service** — Containerized HTTP service (`Dockerfile` + `functions-framework`).
3. **Cloud Run v2 Job / Local CLI** — Containerized batch execution (`Dockerfile` default entrypoint) or local CLI (`python src/main.py` / `python -m reservation_manager`).

---

## Key Capabilities

- **Exact Compute Engine SKU Matching**: Groups running eligible instances by `(zone, machine_type, min_cpu_platform, guest_accelerators, local_ssds)` using explicit `minCpuPlatform` (never runtime `cpuPlatform`), short accelerator names, and `SCRATCH` Local SSD configurations (`interface` + `diskSizeGb`).
- **Eligibility Filtering**: Counts only `RUNNING` VMs and automatically skips Spot/preemptible/Flex-start VMs, sole-tenant VMs, `NO_RESERVATION` / `SPECIFIC_RESERVATION` affinity VMs, and non-reservable machine types (`f1-micro`, `g1-small`, `a4x-*`, `a4-*`, `a3-ultra*`, `a3-highgpu-*` with `< 8` GPUs, `tpu*`). Every excluded VM is tracked in `summary.skipped_instances`.
- **GKE Autopilot Custom Compute Class Support (CAI-Only)**: Optionally discovers GKE Autopilot custom Compute Class nodes using only Cloud Asset Inventory (`container.googleapis.com/NodePool` for node configuration and `k8s.io/Node` for live `RUNNING` node counts per zone — no GKE or Kubernetes API calls required). Counts only `RUNNING` Autopilot custom Compute Class node pools with `reservationAffinity.consumeReservationType` set to `ANY_RESERVATION` or `ANY_RESERVATION_THEN_FAIL`, consolidates demand with matching Compute Engine VMs, avoids double-counting GKE Standard (`gke-*`) nodes, and emits a structured `WARNING` (`event="gke_node_pool_missing_reservation_affinity"`) for otherwise-eligible Autopilot custom Compute Class node pools filtered because `consumeReservationType` is unset, `UNSPECIFIED`, or `NO_RESERVATION`.
- **Automatic Shared Reservations**: Automatically shares each reservation with the exact consumer projects discovered in CAI (`share_type="SPECIFIC_PROJECTS"`), or uses `share_type="LOCAL"` when only the central owner project runs that SKU. Handles transitions between `LOCAL` and `SPECIFIC_PROJECTS` as well as consumer project additions and removals.
- **Unmanaged & Commitment-Attached Reservation Deduction**: Subtracts existing unmanaged or commitment-attached `ANY_RESERVATION` capacity in the central project (respecting each unmanaged reservation's `LOCAL` vs `SPECIFIC_PROJECTS` scope) so managed reservations cover only the net gap without double-reserving. Reservations attached to commitments (`commitment` / `linked_commitments`) are never modified or deleted.
- **Configurable Extra Capacity (Over-Reservation)**: Optionally over-reserves headroom per machine type regex (`extra_capacity`) on top of net managed demand (after unmanaged/CUD deduction), with percentage headroom (`percent`), configurable rounding (`"floor"` default, `"ceil"`, or `"round"`), lower/upper bounds (`minimum_extra`, optional `maximum_extra`), and order-independent largest-match resolution when multiple patterns match.
- **Maximal Grouping & 100-Reservation Limit Protection**:
  - Consolidates all matching VMs across all projects in a zone into a **single shared reservation** per exact `(zone, spec)`.
  - Shards only when forced by GCP's per-reservation limits (`1,000` VMs or `100` consumer projects) using greedy First-Fit Decreasing bin-packing.
  - Enforces both GCP's **100 shared reservations per unique SKU** limit and **per-zone reservation limit (`max_reservations_per_zone`, default `100`)**: emits a structured `WARNING` at `>= 80%` utilization, prioritizes highest-VM-count SKUs when constrained, and logs a structured `ERROR` to `stderr` (`event="reservation_limit_exceeded"`) for any skipped overflow.
- **Reconciliation Modes (`grow_and_shrink` vs `grow_only`)**: Supports full bidirectional reconciliation (`reconcile_mode: "grow_and_shrink"`, default) as well as strictly additive growth-only mode (`reconcile_mode: "grow_only"`), which creates new reservations, scales up existing reservations, and adds new consumer projects while never shrinking counts, deleting unused reservations, or removing existing consumer projects.
- **10% Scale-Down Safety Guardrail**: In `grow_and_shrink` mode, creates, scales up, scales down, and deletes managed reservations when usage reaches `0`. Any scale-down or deletion where `drop >= scale_down_guard_min_drop` (default `2`) and `drop_percent > max_scale_down_percent` (default `10.0%`) is **blocked** and logged as a structured `WARNING` to `stderr` (`event="scale_down_blocked_by_guard"`). Pass `force_scale_down: true` to bypass intentionally.
- **Well-Defined JSON Logging to `stderr`**: All logs are emitted exclusively as single-line Cloud Logging–compatible JSON objects to `sys.stderr` (`timestamp`, `severity`, `logger`, `event`, `message`, plus structured context). In CLI mode, `stdout` emits only the final JSON `SyncReport`.
- **Compute Engine API Error Classification (Stockouts, Quotas, Conflicts)**: Synchronous API errors and asynchronous LRO failures are classified (`stockout`, `quota_exceeded`, `permission_or_policy_denied`, `reservation_limit_exceeded`, `conflict_or_in_use`, `not_found`, `operation_timeout`, `transient_api_error`, `api_error`), logged as structured JSON `ERROR` events to `stderr`, recorded in `SyncReport.errors`, and isolated per action so other zones/SKUs still reconcile.

---

## Configuration (`RESERVATION_MANAGER_CONFIG`)

All runtime configuration is wrapped in a single JSON environment variable: **`RESERVATION_MANAGER_CONFIG`**.

```json
{
  "cai_parent": "organizations/123456789012",
  "central_project_id": "central-reservations-proj",
  "reservation_prefix": "auto-res-",
  "dry_run": true,
  "reconcile_mode": "grow_and_shrink",
  "max_scale_down_percent": 10.0,
  "scale_down_guard_min_drop": 2,
  "force_scale_down": false,
  "max_reservations_per_zone": 100,
  "operation_timeout_seconds": 300,
  "project_include": [".*"],
  "project_exclude": [],
  "included_zones": [".*"],
  "excluded_zones": [],
  "excluded_machine_types": [],
  "extra_capacity": {
    "^e2-": {
      "percent": 10.0,
      "maximum_extra": 2,
      "minimum_extra": 0,
      "rounding": "floor"
    },
    "^n2-": {
      "percent": 5.0,
      "maximum_extra": 5,
      "minimum_extra": 1
    }
  },
  "gke": {
    "enabled": true,
    "project_include": [".*"],
    "project_exclude": [],
    "included_zones": [".*"],
    "excluded_zones": [],
    "excluded_machine_types": []
  },
  "log_level": "INFO"
}
```

| Field | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `cai_parent` | Yes | — | CAI parent scope: `organizations/<ID>`, `folders/<ID>`, or `projects/<ID>`. |
| `central_project_id` | Yes | — | Central GCP project ID hosting the managed reservations. |
| `reservation_prefix` | No | `"auto-res-"` | RFC1035 lowercase prefix (`1–20` chars) identifying managed reservations. |
| `dry_run` | No | `true` | When `true`, computes and logs the reconciliation plan without mutating Compute Engine APIs. |
| `reconcile_mode` | No | `"grow_and_shrink"` | `"grow_and_shrink"` for full bidirectional sync, or `"grow_only"` for strictly additive sync (only creates, scales up, and adds consumer projects; never shrinks, deletes, or removes consumer projects). |
| `max_scale_down_percent` | No | `10.0` | Maximum allowed single-run reduction percentage (`0.0–100.0`) before the safety guard blocks and logs a warning (`grow_and_shrink` mode). |
| `scale_down_guard_min_drop` | No | `2` | Minimum absolute VM reduction before the percentage guardrail triggers (allows `1 -> 0` cleanup when usage stops). |
| `force_scale_down` | No | `false` | Set `true` to bypass the scale-down guardrail for planned decommissioning (`grow_and_shrink` mode only; does not override `grow_only`). |
| `max_reservations_per_zone` | No | `100` | Maximum total reservations allowed per zone in the central project (`1–100`). |
| `operation_timeout_seconds` | No | `300` | Timeout in seconds when waiting on Compute Engine long-running operations. |
| `project_include` | No | `[".*"]` | Non-empty list of regexps (`re.search`) matched against each VM's project ID first; project is included if any pattern matches. |
| `project_exclude` | No | `[]` | List of regexps (`re.search`) matched against included project IDs; project is excluded if any pattern matches (applied after `project_include`). |
| `included_zones` | No | `[".*"]` | Non-empty list of regexps (`re.search`) matched against each VM's zone first; zone is included if any pattern matches. |
| `excluded_zones` | No | `[]` | List of regexps (`re.search`) matched against included zones; zone is excluded if any pattern matches (applied after `included_zones`). |
| `excluded_machine_types` | No | `[]` | Optional extra machine types or wildcard prefixes (e.g. `["c3-*"]`) to ignore for Compute Engine VMs. |
| `extra_capacity` | No | `{}` | Optional map of machine-type regexps (`re.search`) to over-reservation rules (`percent` default `0.0`, `minimum_extra` default `0`, optional `maximum_extra`, and `rounding`: `"floor"` default, `"ceil"`, or `"round"`). Computed on net managed demand (after deducting unmanaged/CUD reservations) for active specs; if multiple regexps match a machine type, the largest computed extra wins. |
| `gke` | No | disabled (`enabled: false`) | Optional object enabling GKE Autopilot custom Compute Class discovery via CAI (`container.googleapis.com/NodePool` + `k8s.io/Node`). When the `gke` object is provided, `gke.enabled` defaults to `true` (set `"enabled": false` to disable explicitly); omitted filter fields default independently (`[".*"]` / `[]`). |
| `gke.enabled` | No | `false` when `gke` omitted; `true` when `gke` present | Enables or disables GKE Autopilot custom Compute Class discovery. |
| `gke.project_include` | No | `[".*"]` | Non-empty list of regexps (`re.search`) matched against GKE cluster project IDs first. |
| `gke.project_exclude` | No | `[]` | List of regexps (`re.search`) matched against included GKE cluster project IDs. |
| `gke.included_zones` | No | `[".*"]` | Non-empty list of regexps (`re.search`) matched against each GKE node's zone first. |
| `gke.excluded_zones` | No | `[]` | List of regexps (`re.search`) matched against included GKE node zones. |
| `gke.excluded_machine_types` | No | `[]` | Optional extra machine types or wildcard prefixes (e.g. `["c3-*"]`) to ignore for GKE Autopilot node pools. |
| `log_level` | No | `"INFO"` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |

### Per-Invocation HTTP Overrides

When invoking the HTTP trigger via `POST`, you may optionally pass a JSON body containing any subset of configuration keys to override the environment defaults for that request (for example `{"dry_run": false}`, `{"reconcile_mode": "grow_only"}`, or `{"force_scale_down": true}`).

---

## Local Execution & Development

### Install & Run Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Unit tests with coverage
.venv/bin/pytest -v --cov=reservation_manager --cov=main --cov-report=term-missing

# Linting
.venv/bin/ruff check src tests
```

### Run Locally (CLI / Cloud Run Job Mode)

```bash
export RESERVATION_MANAGER_CONFIG='{
  "cai_parent": "organizations/123456789012",
  "central_project_id": "central-reservations-proj",
  "dry_run": true
}'

# Final JSON SyncReport goes to stdout; structured JSON logs go to stderr
.venv/bin/python src/main.py --pretty
```

Or using a local JSON config file:

```bash
.venv/bin/python src/main.py --config-file config.json --pretty
# Override flags: --dry-run / --no-dry-run / --reconcile-mode grow_only / --force-scale-down / --log-level DEBUG
```

Exit codes:
- `0`: Sync completed with zero API errors.
- `1`: One or more Compute Engine API / runtime errors occurred (details logged to `stderr` and returned in `SyncReport.errors`).
- `2`: Missing or invalid configuration.

### Run Locally (HTTP Function Mode)

```bash
export RESERVATION_MANAGER_CONFIG='{"cai_parent":"organizations/123456789012","central_project_id":"central-reservations-proj","dry_run":true}'
.venv/bin/functions-framework --source=src/main.py --target=sync_reservations --port=8080
```

### Build & Run Container Image (Cloud Run Job or Cloud Run Service / Function)

The container uses [docker-entrypoint.sh](docker-entrypoint.sh) to automatically select the execution mode while reading the same single `RESERVATION_MANAGER_CONFIG` JSON environment variable:
- **Cloud Run Job / CLI mode** (`python main.py`): triggered when `CLOUD_RUN_JOB` is set, or when neither `K_SERVICE` nor `PORT` is set.
- **HTTP Function / Service mode** (`functions-framework --source=main.py --target=sync_reservations`): triggered when `K_SERVICE` or `PORT` is set (and `CLOUD_RUN_JOB` is unset).

```bash
docker build -t compute-reservation-manager:latest .

# Run one-shot Job / CLI mode (PORT unset):
docker run --rm -e RESERVATION_MANAGER_CONFIG='...' compute-reservation-manager:latest --pretty

# Run HTTP Function / Service mode (PORT set):
docker run --rm -p 8080:8080 -e PORT=8080 -e RESERVATION_MANAGER_CONFIG='...' compute-reservation-manager:latest
```

---

## Terraform Deployment Example (Cloud Foundation Fabric)

The [`terraform/`](terraform/) directory contains a complete Terraform example built with **Cloud Foundation Fabric (`v60.0.0`)** modules (defaulting to a **scheduled Cloud Run v2 Job**, `deployment_mode = "job"`):
- `modules/project` — Enables required APIs and creates a least-privilege `computeReservationManager` custom IAM role (reuses an existing project by default via `project_reuse = {}`, or creates one when `project_create = true`).
- `modules/iam-service-account` — Creates the runtime service account (with parent-scoped `roles/cloudasset.viewer` and central-project custom reservation permissions) and the Cloud Scheduler invoker service account.
- `modules/cloud-run-v2` — Deploys a containerized **Cloud Run v2 Job** (`deployment_mode = "job"`, default) or **Cloud Run v2 Service** (`deployment_mode = "service"`).
- `modules/cloud-function-v2` — Optionally deploys a Cloud Run Function (2nd gen) directly from `../src` when `deployment_mode = "function"`.
- `google_cloud_scheduler_job` — Triggers the workload on a cron schedule using OAuth (`job`, default) or OIDC (`service`/`function`).
- `google_monitoring_alert_policy` (`monitoring.tf`) — Creates five log-based Cloud Monitoring alert policies (`enable_monitoring_alerts = true` by default) covering fatal sync/runtime failures (`CRITICAL`), Cloud Scheduler trigger failures (`CRITICAL`), Compute Engine reservation API errors (`ERROR`), GCP 100-reservation limit overflows (`ERROR`), and scale-down safety guard blocks (`WARNING`). Configure `alert_email_addresses` (auto-creates email notification channels) and/or existing `alert_notification_channels` to receive notifications.

### Prerequisites (Configured Outside Terraform)

1. **Shared Reservations Organization Policy**: No organization policy resources are managed in `terraform/`. Before enabling live shared reservation creation (`dry_run = false`), ensure the central project is allowlisted in the organization policy constraint **`constraints/compute.sharedReservationsOwnerProjects`**.
2. **Compute Engine Quota**: The central project must have sufficient regional/zonal Compute Engine quota (CPUs, GPUs, Local SSDs) to hold the reserved capacity.

### Deploying with Terraform

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your central_project_id, cai_parent, region, container_image,
# and optional deployment_mode ("job" by default, or "service" / "function")

terraform init
terraform plan
terraform apply
```

Start with `dry_run = true` in `reservation_manager_config`, trigger a run and inspect the structured JSON logs in Cloud Logging, then switch `dry_run = false` when ready.

---

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details.

