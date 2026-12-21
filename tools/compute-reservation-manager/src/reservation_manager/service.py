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
"""End-to-end orchestration service for Compute Engine reservation synchronization."""

from __future__ import annotations

import logging
from typing import Protocol

from reservation_manager.compute_client import ComputeReservationsClient
from reservation_manager.config import Config
from reservation_manager.errors import ReservationApiError
from reservation_manager.inventory import AssetInventoryClient
from reservation_manager.logging_utils import log_event
from reservation_manager.models import (
    ActionType,
    ExistingReservation,
    InventoryResult,
    ReconciliationAction,
    SyncReport,
)
from reservation_manager.reconciler import build_reconciliation_plan

logger = logging.getLogger(__name__)


class InventoryFetcher(Protocol):

    def fetch_running_usage(self, config: Config) -> InventoryResult:
        ...


class ReservationsGateway(Protocol):

    def get_project_number(self, project_id: str) -> str:
        ...

    def list_reservations(self, project_id: str,
                          managed_prefix: str) -> list[ExistingReservation]:
        ...

    def create_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        ...

    def resize_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        ...

    def update_sharing(self, project_id: str,
                       action: ReconciliationAction) -> None:
        ...

    def delete_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        ...


class ReservationSyncService:
    """Coordinates CAI discovery, Compute Engine reconciliation, and safe execution."""

    def __init__(
        self,
        inventory_client: InventoryFetcher | None = None,
        compute_client: ReservationsGateway | None = None,
    ) -> None:
        self._inventory = inventory_client
        self._compute = compute_client

    def run(self, config: Config) -> SyncReport:
        """Execute a full synchronization cycle according to config."""
        inventory_client = self._inventory or AssetInventoryClient(
            quota_project_id=config.central_project_id)
        compute_client = self._compute or ComputeReservationsClient(
            operation_timeout_seconds=config.operation_timeout_seconds)

        log_event(
            logger,
            logging.INFO,
            "sync_start",
            f"Starting Compute Engine reservation sync "
            f"(dry_run={config.dry_run}, reconcile_mode={config.reconcile_mode.value})",
            cai_parent=config.cai_parent,
            central_project_id=config.central_project_id,
            dry_run=config.dry_run,
            reconcile_mode=config.reconcile_mode.value,
            max_scale_down_percent=config.max_scale_down_percent,
            scale_down_guard_min_drop=config.scale_down_guard_min_drop,
            force_scale_down=config.force_scale_down,
            max_reservations_per_zone=config.max_reservations_per_zone,
            project_include=list(config.project_include),
            project_exclude=list(config.project_exclude),
            included_zones=list(config.included_zones),
            excluded_zones=list(config.excluded_zones),
            extra_capacity_rules=len(config.extra_capacity),
            gke_enabled=config.gke.enabled,
            gke_project_include=list(config.gke.project_include),
            gke_project_exclude=list(config.gke.project_exclude),
            gke_included_zones=list(config.gke.included_zones),
            gke_excluded_zones=list(config.gke.excluded_zones),
        )

        central_project_number = compute_client.get_project_number(
            config.central_project_id)
        inventory = inventory_client.fetch_running_usage(config)
        existing_reservations = compute_client.list_reservations(
            project_id=config.central_project_id,
            managed_prefix=config.reservation_prefix,
        )

        all_actions = build_reconciliation_plan(
            usage=inventory.usage,
            existing_reservations=existing_reservations,
            central_project_number=central_project_number,
            config=config,
        )

        report = SyncReport(
            dry_run=config.dry_run,
            reconcile_mode=config.reconcile_mode.value,
            cai_parent=config.cai_parent,
            central_project_id=config.central_project_id,
            central_project_number=central_project_number,
            instances_scanned=inventory.instances_scanned,
            instances_eligible=inventory.instances_eligible,
            skipped_instances=inventory.skipped_instances,
            gke_enabled=config.gke.enabled,
            gke_node_pools_scanned=inventory.gke_node_pools_scanned,
            gke_node_pools_eligible=inventory.gke_node_pools_eligible,
            gke_node_pools_missing_reservation_affinity=inventory.
            gke_node_pools_missing_reservation_affinity,
            gke_skipped_node_pools=inventory.gke_skipped_node_pools,
            gke_nodes_scanned=inventory.gke_nodes_scanned,
            gke_nodes_eligible=inventory.gke_nodes_eligible,
            gke_skipped_nodes=inventory.gke_skipped_nodes,
        )

        for action in all_actions:
            if action.action_type == ActionType.SKIP_SAFETY_GUARD:
                report.actions_skipped_safety_guard.append(action)
                log_event(
                    logger,
                    logging.WARNING,
                    "scale_down_blocked_by_guard",
                    action.reason,
                    reservation_name=action.reservation_name,
                    zone=action.zone,
                    machine_type=action.spec.machine_type,
                    current_count=action.current_count,
                    target_count=action.target_count,
                    drop_percent=round(action.drop_percent or 0.0, 2),
                    max_scale_down_percent=config.max_scale_down_percent,
                )
            elif action.action_type == ActionType.SKIP_LIMIT_EXCEEDED:
                report.actions_skipped_limit_exceeded.append(action)
            elif action.is_mutating:
                report.actions_planned.append(action)

        for action in report.actions_planned:
            if config.dry_run:
                log_event(
                    logger,
                    logging.INFO,
                    "dry_run_planned_action",
                    f"[DRY-RUN] {action.action_type.value} '{action.reservation_name}' "
                    f"in {action.zone}: {action.reason}",
                    action_type=action.action_type.value,
                    zone=action.zone,
                    reservation_name=action.reservation_name,
                    machine_type=action.spec.machine_type,
                    current_count=action.current_count,
                    target_count=action.target_count,
                    target_share_type=action.target_share_type,
                )
                continue

            try:
                self._execute_action(compute_client, config.central_project_id,
                                     action)
            except ReservationApiError as api_err:
                error_payload = api_err.to_dict()
                error_payload["machine_type"] = action.spec.machine_type
                error_payload["requested_count"] = action.target_count
                report.errors.append(error_payload)
                log_event(
                    logger,
                    logging.ERROR,
                    "reservation_api_error",
                    f"Compute Engine API error ({api_err.category}) during "
                    f"{action.action_type.value} on '{action.reservation_name}' in "
                    f"{action.zone}: {api_err.message}",
                    error_category=api_err.category,
                    action_type=action.action_type.value,
                    zone=action.zone,
                    reservation_name=action.reservation_name,
                    machine_type=action.spec.machine_type,
                    requested_count=action.target_count,
                    gcp_error_code=api_err.gcp_error_code,
                    http_status=api_err.http_status,
                    operation_id=api_err.operation_id,
                    details=api_err.details,
                )
            else:
                report.actions_executed.append(action)
                log_event(
                    logger,
                    logging.INFO,
                    "reservation_action_executed",
                    f"Executed {action.action_type.value} on '{action.reservation_name}' "
                    f"in {action.zone}: {action.reason}",
                    action_type=action.action_type.value,
                    zone=action.zone,
                    reservation_name=action.reservation_name,
                    machine_type=action.spec.machine_type,
                    current_count=action.current_count,
                    target_count=action.target_count,
                    target_share_type=action.target_share_type,
                )

        log_event(
            logger,
            logging.ERROR if report.has_errors else logging.INFO,
            "sync_complete",
            (f"Reservation sync completed with {len(report.errors)} error(s): "
             f"planned={len(report.actions_planned)}, "
             f"executed={len(report.actions_executed)}, "
             f"guarded={len(report.actions_skipped_safety_guard)}, "
             f"limit_skipped={len(report.actions_skipped_limit_exceeded)}"),
            **report.to_dict()["summary"],
            dry_run=config.dry_run,
            reconcile_mode=config.reconcile_mode.value,
        )
        return report

    @staticmethod
    def _execute_action(
        compute_client: ReservationsGateway,
        central_project_id: str,
        action: ReconciliationAction,
    ) -> None:
        if action.action_type == ActionType.CREATE:
            compute_client.create_reservation(central_project_id, action)
        elif action.action_type in (ActionType.RESIZE_UP,
                                    ActionType.RESIZE_DOWN):
            compute_client.resize_reservation(central_project_id, action)
        elif action.action_type == ActionType.UPDATE_SHARING:
            compute_client.update_sharing(central_project_id, action)
        elif action.action_type == ActionType.DELETE:
            compute_client.delete_reservation(central_project_id, action)
