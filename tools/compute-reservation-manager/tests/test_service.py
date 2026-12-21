# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for ReservationSyncService orchestration, dry-run, and error isolation."""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock

from reservation_manager.config import Config
from reservation_manager.errors import ReservationApiError
from reservation_manager.logging_utils import configure_logging
from reservation_manager.models import (
    ActionType,
    InventoryResult,
    ReservationSpec,
    UsageDemand,
)
from reservation_manager.service import ReservationSyncService


def test_dry_run_plans_without_mutating_api(base_config: Config) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    inventory_mock = MagicMock()
    inventory_mock.fetch_running_usage.return_value = InventoryResult(
        usage={spec: UsageDemand(spec=spec, count_by_project={"200": 3})},
        instances_scanned=4,
        instances_eligible=3,
        skipped_instances={"spot_or_preemptible": 1},
    )

    compute_mock = MagicMock()
    compute_mock.get_project_number.return_value = "100"
    compute_mock.list_reservations.return_value = []

    service = ReservationSyncService(inventory_client=inventory_mock,
                                     compute_client=compute_mock)
    report = service.run(base_config)

    assert report.dry_run is True
    assert report.has_errors is False
    assert len(report.actions_planned) == 1
    assert len(report.actions_executed) == 0
    compute_mock.create_reservation.assert_not_called()


def test_stockout_error_is_logged_as_json_to_stderr_and_isolated(
        base_config: Config) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    live_cfg = base_config.with_overrides({"dry_run": False})
    spec_a = ReservationSpec(zone="us-central1-a", machine_type="a2-highgpu-1g")
    spec_b = ReservationSpec(zone="europe-west1-b",
                             machine_type="n2-standard-4")

    inventory_mock = MagicMock()
    inventory_mock.fetch_running_usage.return_value = InventoryResult(
        usage={
            spec_a: UsageDemand(spec=spec_a, count_by_project={"200": 2}),
            spec_b: UsageDemand(spec=spec_b, count_by_project={"200": 5}),
        },
        instances_scanned=7,
        instances_eligible=7,
        skipped_instances={},
    )

    compute_mock = MagicMock()
    compute_mock.get_project_number.return_value = "100"
    compute_mock.list_reservations.return_value = []

    def _create_side_effect(project_id: str, action) -> None:
        if action.zone == "us-central1-a":
            raise ReservationApiError(
                "Zone us-central1-a does not have enough resources available",
                category="stockout",
                action_type=ActionType.CREATE.value,
                zone=action.zone,
                reservation_name=action.reservation_name,
                gcp_error_code="ZONE_RESOURCE_POOL_EXHAUSTED",
                operation_id="op-stockout-1",
            )

    compute_mock.create_reservation.side_effect = _create_side_effect

    service = ReservationSyncService(inventory_client=inventory_mock,
                                     compute_client=compute_mock)
    report = service.run(live_cfg)

    # Stockout on zone A did not prevent zone B from succeeding!
    assert report.has_errors is True
    assert len(report.errors) == 1
    assert report.errors[0]["category"] == "stockout"
    assert report.errors[0]["zone"] == "us-central1-a"
    assert len(report.actions_executed) == 1
    assert report.actions_executed[0].zone == "europe-west1-b"

    # Verify structured JSON error event was emitted.
    log_entries = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    api_err_logs = [
        e for e in log_entries if e.get("event") == "reservation_api_error"
    ]
    assert len(api_err_logs) == 1
    assert api_err_logs[0]["severity"] == "ERROR"
    assert api_err_logs[0]["error_category"] == "stockout"
    assert api_err_logs[0]["gcp_error_code"] == "ZONE_RESOURCE_POOL_EXHAUSTED"


def test_grow_only_mode_executes_only_additive_actions_and_reports_mode(
        base_config: Config) -> None:
    from tests.conftest import make_existing_reservation

    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    cfg = base_config.with_overrides({
        "dry_run": False,
        "reconcile_mode": "grow_only",
    })
    spec_up = ReservationSpec(zone="us-central1-a",
                              machine_type="n2-standard-4")
    spec_down = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-8")
    spec_unused = ReservationSpec(zone="us-central1-a",
                                  machine_type="n2-standard-16")

    inventory_mock = MagicMock()
    inventory_mock.fetch_running_usage.return_value = InventoryResult(
        usage={
            spec_up: UsageDemand(spec=spec_up, count_by_project={"200": 8}),
            spec_down: UsageDemand(spec=spec_down, count_by_project={"200": 2}),
        },
        instances_scanned=10,
        instances_eligible=10,
        skipped_instances={},
    )

    compute_mock = MagicMock()
    compute_mock.get_project_number.return_value = "100"
    compute_mock.list_reservations.return_value = [
        make_existing_reservation(
            name=spec_up.reservation_name("auto-res-"),
            spec=spec_up,
            count=5,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
        make_existing_reservation(
            name=spec_down.reservation_name("auto-res-"),
            spec=spec_down,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
        make_existing_reservation(
            name=spec_unused.reservation_name("auto-res-"),
            spec=spec_unused,
            count=4,
            share_type="LOCAL",
        ),
    ]

    service = ReservationSyncService(inventory_client=inventory_mock,
                                     compute_client=compute_mock)
    report = service.run(cfg)

    assert report.reconcile_mode == "grow_only"
    assert report.to_dict()["reconcile_mode"] == "grow_only"
    assert report.has_errors is False
    assert len(report.actions_executed) == 1
    assert report.actions_executed[0].action_type == ActionType.RESIZE_UP
    assert report.actions_skipped_safety_guard == []

    compute_mock.resize_reservation.assert_called_once()
    compute_mock.delete_reservation.assert_not_called()

    log_entries = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    assert not any(
        e.get("event") == "scale_down_blocked_by_guard" for e in log_entries)
    start_log = next(e for e in log_entries if e.get("event") == "sync_start")
    assert start_log["reconcile_mode"] == "grow_only"


def test_service_reports_gke_summary_and_reconciles_gke_demand(
        base_config: Config) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    cfg = base_config.with_overrides({
        "dry_run": True,
        "gke": {
            "project_include": [r"^gke-prod-"],
            "included_zones": [r"^us-central1-"],
        },
    })
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    inventory_mock = MagicMock()
    inventory_mock.fetch_running_usage.return_value = InventoryResult(
        usage={spec: UsageDemand(spec=spec, count_by_project={"300": 4})},
        instances_scanned=1,
        instances_eligible=1,
        skipped_instances={},
        gke_node_pools_scanned=3,
        gke_node_pools_eligible=1,
        gke_node_pools_missing_reservation_affinity=1,
        gke_skipped_node_pools={
            "reservation_affinity_not_set": 1,
            "not_custom_compute_class": 1,
        },
        gke_nodes_scanned=4,
        gke_nodes_eligible=3,
        gke_skipped_nodes={"reservation_affinity_not_set": 1},
    )

    compute_mock = MagicMock()
    compute_mock.get_project_number.return_value = "100"
    compute_mock.list_reservations.return_value = []

    service = ReservationSyncService(inventory_client=inventory_mock,
                                     compute_client=compute_mock)
    report = service.run(cfg)

    assert len(report.actions_planned) == 1
    assert report.actions_planned[0].action_type == ActionType.CREATE
    assert report.actions_planned[0].target_count == 4
    assert report.actions_planned[0].target_share_type == "SPECIFIC_PROJECTS"
    assert report.actions_planned[0].consumer_projects == frozenset({"300"})

    summary_gke = report.to_dict()["summary"]["gke"]
    assert summary_gke == {
        "enabled": True,
        "node_pools_scanned": 3,
        "node_pools_eligible": 1,
        "node_pools_missing_reservation_affinity": 1,
        "skipped_node_pools": {
            "reservation_affinity_not_set": 1,
            "not_custom_compute_class": 1,
        },
        "nodes_scanned": 4,
        "nodes_eligible": 3,
        "skipped_nodes": {
            "reservation_affinity_not_set": 1,
        },
    }

    log_entries = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    start_log = next(e for e in log_entries if e.get("event") == "sync_start")
    assert start_log["gke_enabled"] is True
    assert start_log["gke_project_include"] == [r"^gke-prod-"]
    assert start_log["gke_included_zones"] == [r"^us-central1-"]
    assert start_log["extra_capacity_rules"] == 0
