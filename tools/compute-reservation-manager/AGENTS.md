# AGENTS.md

## Overview
Python service that queries running Compute Engine instances (`compute.googleapis.com/Instance`) and optional GKE Autopilot custom Compute Class nodes (`container.googleapis.com/NodePool` + `k8s.io/Node`) via Cloud Asset Inventory and reconciles matching Compute Engine capacity reservations in a central GCP project.

## Layout
- `src/` — Pure Python deployable source (bundled directly by `cloud-function-v2` and copied by `Dockerfile`). Keep non-Python files out of `src/`.
  - `src/main.py` — HTTP entrypoint (`@functions_framework.http sync_reservations`) and CLI fallback (`__main__`).
  - `src/reservation_manager/` — `config.py`, `models.py`, `inventory.py`, `reconciler.py`, `compute_client.py`, `errors.py`, `logging_utils.py`, `service.py`, `cli.py`.
- `docker-entrypoint.sh` & `Dockerfile` — Single container image for both Cloud Run Jobs and Cloud Run Services/Functions. Mode detection: `CLOUD_RUN_JOB` set → `python main.py`; `K_SERVICE` or `PORT` set → `functions-framework --source=main.py --target=sync_reservations --host=0.0.0.0 --port=${PORT:-8080}`; default → `python main.py`.
- `tests/` — Mocked `pytest` suite covering all modules + `docker-entrypoint.sh`.
- `terraform/` — Cloud Foundation Fabric `v60.0.0` deployment example.

## Configuration
- Single JSON environment variable: `RESERVATION_MANAGER_CONFIG` (used identically by CLI/Job and HTTP modes; optional `--config-file` for CLI and `POST` JSON overrides for HTTP).
- Unknown config keys must raise `ConfigError`.
- Key defaults: `dry_run=true`, `reconcile_mode="grow_and_shrink"`, `max_scale_down_percent=10.0`, `scale_down_guard_min_drop=2`, `max_reservations_per_zone=100`, `project_include=[".*"]`, `project_exclude=[]`, `included_zones=[".*"]`, `excluded_zones=[]`.
- Optional `extra_capacity` map of machine-type regexps (`re.search`) to `{percent, minimum_extra, maximum_extra, rounding}` rules (defaults: `percent=0.0`, `minimum_extra=0`, `maximum_extra=null` uncapped, `rounding="floor"`, supporting `"floor"`/`"ceil"`/`"round"`). Unknown keys inside rules or `minimum_extra > maximum_extra` raise `ConfigError`.
- Optional `gke` object (`gke.enabled` defaults to `false` when `gke` is omitted, or `true` when `gke` is present unless explicitly `false`) with independent `project_include` (`[".*"]`), `project_exclude` (`[]`), `included_zones` (`[".*"]`), `excluded_zones` (`[]`), and `excluded_machine_types` (`[]`). Unknown keys in `gke` also raise `ConfigError`.
- Project & zone filters are arrays of regexps (`re.search`, any-pattern match; inclusion first, then exclusion): project filters match VM/cluster project ID (`asset.name` → `selfLink` → `zone` → project number fallback; `project_not_included` / `project_excluded`), zone filters match short zone name (`zone_excluded`).

## Core Invariants & GCP Gotchas
- **Eligibility & CAI (`inventory.py`)**: Always configure `AssetServiceClient` with `ClientOptions(quota_project_id=config.central_project_id)` (and grant `roles/serviceusage.serviceUsageConsumer` on the central project). Count only `RUNNING` VMs with `ANY_RESERVATION`/`ANY_ALLOCATION`/`UNSPECIFIED`/unset affinity (CAI exports internal proto enum `ANY_ALLOCATION`); skip Spot/preemptible/Flex-start, sole-tenant (`nodeAffinities`), and non-reservable shapes (`f1-micro`, `g1-small`, `a4x-*`, `a4-*`, `a3-ultra*`, `a3-highgpu-*` with `< 8` GPUs, `tpu*`). Match explicit `minCpuPlatform` only — never runtime `cpuPlatform`. Consumer project numbers come from `asset.ancestors` (`projects/<NUMBER>`).
- **GKE Autopilot custom Compute Classes (`inventory.py`)**: When `gke.enabled=true`, fetch `container.googleapis.com/NodePool` and `k8s.io/Node` alongside `compute.googleapis.com/Instance` in a single CAI `ListAssets` call (never call GKE or Kubernetes APIs). Identify Autopilot pools/nodes via `autopilotConfig.enabled`, `gk3-` MIG URLs, or `gk3-` node names (skip GKE Standard `gke-*` nodes and deduplicate against counted GCE instances to prevent double-counting). Filter to custom `cloud.google.com/compute-class` pools (skipping built-in classes `autopilot`, `autopilot-spot`, `general-purpose`, `balanced`, `scale-out`, `performance`, `accelerator`), `NodePool.status == "RUNNING"`, and `RUNNING` (`Ready=True`, non-terminating) `k8s.io/Node`s; skip Spot/preemptible/Flex-start/queued-provisioning, sole-tenant, TPU (`tpuTopology` / `ct4p-*`/`ct5l-*`/`ct5p-*`/`ct6e-*`/`v5e-*`/`v5p-*`), and non-reservable or `gke.excluded_machine_types` shapes. Count only pools with `reservationAffinity.consumeReservationType` in `ANY_RESERVATION` / `ANY_RESERVATION_THEN_FAIL` / `ANY_ALLOCATION`; emit a structured `WARNING` (`gke_node_pool_missing_reservation_affinity`) for otherwise-eligible pools filtered because `consumeReservationType` is unset/`UNSPECIFIED` or `NO_RESERVATION` (silently skip `SPECIFIC_RESERVATION` at `DEBUG`). Extract Local SSDs from `localSsdCount` (`SCSI`) and `ephemeralStorageLocalSsdConfig`/`localNvmeSsdBlockConfig` (`NVME`), and treat `minCpuPlatform="automatic"` as unset.
- **Reservation identity (`models.py`, `compute_client.py`)**: Compute Engine `Reservation` has no `labels` field. Managed reservations are identified by `name.startswith(reservation_prefix)` with empty `commitment` and `linked_commitments`. Names are deterministic RFC1035 (`<= 63` chars) from canonical `ReservationSpec` SHA-256 fingerprints.
- **Unmanaged deduction & extra capacity (`reconciler.py`)**: Subtract existing unmanaged/CUD `ANY_RESERVATION` reservations respecting share scope (`LOCAL` covers central project only; `SPECIFIC_PROJECTS` covers owner + `project_map`). Never modify unmanaged or commitment-attached reservations. Apply `extra_capacity` rules on net managed demand after unmanaged deduction (so specs fully covered by unmanaged reservations get no extra managed reservation); when multiple regexps match a machine type, take the largest computed extra across matching rules, and distribute extra proportionally across active net-demand projects before shard packing.
- **Grouping & limits (`reconciler.py`)**: Consolidate into 1 shared reservation per `(zone, spec)` (never include central owner project in `project_map`; use `LOCAL` when central-only). Bin-pack shards only when exceeding `1,000` VMs or `100` consumer projects. Enforce the 100-reservation cap per unique shared SKU and per zone (`WARNING` at `>= 80%`, `ERROR` + `SKIP_LIMIT_EXCEEDED` on overflow, prioritizing largest VM counts).
- **Reconcile mode & scale-down guardrail (`reconciler.py`)**: `reconcile_mode="grow_only"` is strictly additive (allows `CREATE`, `RESIZE_UP`, `LOCAL -> SPECIFIC_PROJECTS`, and adding consumers; skips `RESIZE_DOWN`, `DELETE`, and consumer removals at `INFO` `grow_only_shrink_skipped` without firing `SKIP_SAFETY_GUARD`, even if `force_scale_down=true`, while still counting retained reservations toward per-zone limits). In `reconcile_mode="grow_and_shrink"`, reductions/deletions where `drop >= scale_down_guard_min_drop` and `drop_pct > max_scale_down_percent` are skipped (`SKIP_SAFETY_GUARD` + `WARNING` log) unless `force_scale_down=true`; consumer project removals are withheld while guarded.
- **`google-cloud-compute` SDK (`compute_client.py`)**:
  - Resize uses `ResizeReservationRequest(..., reservations_resize_request_resource=ReservationsResizeRequest(specific_sku_count=...))`.
  - `UpdateReservationRequest.paths` is a **comma-separated `str`** (not a list). Removing consumer projects uses `paths="shareSettings.projectMap.<NUMBER>,..."` with `share_settings` omitted from the body.
- **Logging & error handling (`logging_utils.py`, `errors.py`, `service.py`)**:
  - All logs must emit single-line Cloud Logging JSON to `sys.stderr` (`log_event` uses positional-only leading args so context kwargs never collide). Keep CLI `stdout` strictly for the final JSON `SyncReport`.
  - Classify API/LRO errors (`stockout`, `quota_exceeded`, `permission_or_policy_denied`, `reservation_limit_exceeded`, `conflict_or_in_use`, `not_found`, `operation_timeout`, `transient_api_error`, `api_error`), log as JSON `ERROR` to `stderr`, and isolate per action.

## Terraform (`terraform/`)
- Use Cloud Foundation Fabric `v60.0.0` modules (`project`, `iam-service-account`, `cloud-run-v2`, `cloud-function-v2`) with `hashicorp/google >= 8.10.0, < 9.0.0`.
- Default `deployment_mode = "job"` (scheduled Cloud Run v2 Job); also supports `"service"` and `"function"`.
- **No organization policy resources** in Terraform (`constraints/compute.sharedReservationsOwnerProjects` is managed externally).
- Pass computed custom role IDs (`module.project.custom_role_id[...]`) via static-key `iam_project_bindings` (not `iam_project_roles`) to avoid `for_each` unknown-key plan errors.
- `monitoring.tf` defines log-based `google_monitoring_alert_policy` alerts (`sync_execution_failure`, `scheduler_failure`, `reservation_api_error`, `reservation_limit_exceeded`, `scale_down_guard_triggered`) + optional email `google_monitoring_notification_channel`s (`enable_monitoring_alerts = true` by default).

## License Headers
All source files (`.py`, `.tf`, `.tfvars.example`, `.sh`, `Dockerfile`, `pyproject.toml`) must start with the `Copyright 2026 Google LLC` Apache 2.0 header (match existing files).

## Verification
```bash
.venv/bin/pytest -v --cov=reservation_manager --cov=main
.venv/bin/ruff check src tests
yapf --diff -r --style google src tests
sh -n docker-entrypoint.sh
terraform -chdir=terraform fmt -check -recursive && terraform -chdir=terraform init -backend=false && terraform -chdir=terraform validate
```
