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
"""Compute Engine Reservations API client with LRO waiting and error classification."""

from __future__ import annotations

import logging
from typing import Any

from google.cloud import compute_v1

from reservation_manager.errors import ReservationApiError, classify_api_error
from reservation_manager.logging_utils import log_event
from reservation_manager.models import (
    AcceleratorSpec,
    ExistingReservation,
    LocalSsdSpec,
    ReconciliationAction,
    ReservationSpec,
)

logger = logging.getLogger(__name__)


def _short_name(url_or_name: str) -> str:
    if not url_or_name:
        return ""
    return url_or_name.rstrip("/").rsplit("/", 1)[-1]


def _parse_existing_reservation(
    reservation: compute_v1.Reservation,
    fallback_zone: str,
    managed_prefix: str,
) -> ExistingReservation | None:
    """Convert a compute_v1.Reservation protobuf into an ExistingReservation model."""
    specific = reservation.specific_reservation
    props = getattr(specific, "instance_properties", None) if specific else None
    machine_type = _short_name(getattr(props, "machine_type", "") or
                               "") if props else ""
    if not specific or not machine_type:
        # Skip non-specific reservations (e.g., aggregate reservations).
        return None

    zone = _short_name(reservation.zone or "") or _short_name(fallback_zone)
    min_cpu_platform = (getattr(props, "min_cpu_platform", "") or "").strip()

    accelerators: list[AcceleratorSpec] = []
    for acc in getattr(props, "guest_accelerators", None) or []:
        acc_type = _short_name(acc.accelerator_type or "")
        acc_count = int(acc.accelerator_count or 0)
        if acc_type and acc_count > 0:
            accelerators.append(
                AcceleratorSpec(accelerator_type=acc_type,
                                accelerator_count=acc_count))

    local_ssds: list[LocalSsdSpec] = []
    for disk in getattr(props, "local_ssds", None) or []:
        interface = (disk.interface or "SCSI").upper()
        disk_size_gb = int(disk.disk_size_gb or 375)
        local_ssds.append(
            LocalSsdSpec(interface=interface, disk_size_gb=disk_size_gb))

    spec = ReservationSpec(
        zone=zone,
        machine_type=machine_type,
        min_cpu_platform=min_cpu_platform,
        guest_accelerators=tuple(accelerators),
        local_ssds=tuple(local_ssds),
    )

    share_settings = reservation.share_settings
    share_type = ((share_settings.share_type or "LOCAL").upper()
                  if share_settings else "LOCAL")
    shared_projects: set[str] = set()
    if share_settings and share_settings.project_map:
        for proj_key, proj_cfg in share_settings.project_map.items():
            # Compute Engine stores consumer project numbers as project_map keys.
            project_num = str(proj_key or getattr(proj_cfg, "project_id", "") or
                              "").strip()
            if project_num:
                shared_projects.add(project_num)

    commitment = (reservation.commitment or "").strip()
    linked_commitments = tuple(
        str(c).strip()
        for c in (reservation.linked_commitments or [])
        if str(c).strip())
    is_managed = bool(
        reservation.name.startswith(managed_prefix) and not commitment and
        not linked_commitments)

    return ExistingReservation(
        name=reservation.name,
        zone=zone,
        spec=spec,
        count=int(specific.count or 0),
        in_use_count=int(specific.in_use_count or 0),
        status=(reservation.status or "").upper(),
        specific_reservation_required=bool(
            reservation.specific_reservation_required),
        commitment=commitment,
        linked_commitments=linked_commitments,
        share_type=share_type,
        shared_project_numbers=frozenset(shared_projects),
        description=reservation.description or "",
        is_managed=is_managed,
    )


class ComputeReservationsClient:
    """High-level wrapper over Compute Engine ReservationsClient and ProjectsClient."""

    def __init__(
        self,
        reservations_client: compute_v1.ReservationsClient | None = None,
        projects_client: compute_v1.ProjectsClient | None = None,
        operation_timeout_seconds: int = 300,
    ) -> None:
        self._reservations = reservations_client or compute_v1.ReservationsClient(
        )
        self._projects = projects_client or compute_v1.ProjectsClient()
        self._timeout = operation_timeout_seconds

    def get_project_number(self, project_id: str) -> str:
        """Resolve a GCP project ID to its numeric project number via Compute Projects API."""
        try:
            project = self._projects.get(project=project_id)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type="GET_PROJECT",
                zone="global",
                reservation_name="",
            ) from exc
        if not getattr(project, "id", None):
            raise ReservationApiError(
                f"Compute Projects API returned empty project number for '{project_id}'.",
                category="api_error",
                action_type="GET_PROJECT",
                zone="global",
                reservation_name="",
            )
        return str(project.id)

    def list_reservations(
        self,
        project_id: str,
        managed_prefix: str,
    ) -> list[ExistingReservation]:
        """List all specific-SKU reservations across all zones in the central project."""
        log_event(
            logger,
            logging.INFO,
            "compute_list_reservations_start",
            f"Listing existing reservations in central project '{project_id}'",
            central_project_id=project_id,
        )
        try:
            request = compute_v1.AggregatedListReservationsRequest(
                project=project_id)
            pager = self._reservations.aggregated_list(request=request)
            results: list[ExistingReservation] = []
            for zone_scope, scoped_list in pager:
                if not scoped_list or not scoped_list.reservations:
                    continue
                for res in scoped_list.reservations:
                    parsed = _parse_existing_reservation(
                        reservation=res,
                        fallback_zone=zone_scope,
                        managed_prefix=managed_prefix,
                    )
                    if parsed is not None:
                        results.append(parsed)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type="LIST_RESERVATIONS",
                zone="all",
                reservation_name="",
            ) from exc

        log_event(
            logger,
            logging.INFO,
            "compute_list_reservations_complete",
            f"Found {len(results)} existing specific-SKU reservation(s) in '{project_id}'",
            central_project_id=project_id,
            total_reservations=len(results),
            managed_reservations=sum(1 for r in results if r.is_managed),
            unmanaged_reservations=sum(1 for r in results if not r.is_managed),
        )
        return results

    def _wait_for_operation(
        self,
        operation: Any,
        *,
        action_type: str,
        zone: str,
        reservation_name: str,
    ) -> Any:
        """Wait for a Compute Engine ExtendedOperation and classify any failure."""
        operation_id = getattr(operation, "name", None)
        try:
            result = operation.result(timeout=self._timeout)
        except Exception as exc:
            op_err_code = getattr(operation, "error_code", None)
            op_err_msg = getattr(operation, "error_message", None)
            raise classify_api_error(
                exc,
                action_type=action_type,
                zone=zone,
                reservation_name=reservation_name,
                operation_id=str(operation_id) if operation_id else None,
                operation_error_code=str(op_err_code) if op_err_code else None,
                operation_error_message=str(op_err_msg) if op_err_msg else None,
            ) from exc

        error_code = getattr(operation, "error_code", None)
        if error_code:
            op_exc = operation.exception() if hasattr(operation,
                                                      "exception") else None
            op_err_msg = getattr(operation, "error_message", None) or str(
                op_exc or error_code)
            raise classify_api_error(
                op_exc or RuntimeError(op_err_msg),
                action_type=action_type,
                zone=zone,
                reservation_name=reservation_name,
                operation_id=str(operation_id) if operation_id else None,
                operation_error_code=str(error_code),
                operation_error_message=str(op_err_msg),
            )

        warnings = getattr(operation, "warnings", None) or []
        for warning in warnings:
            log_event(
                logger,
                logging.WARNING,
                "compute_operation_warning",
                f"Operation warning during {action_type} on '{reservation_name}': "
                f"{getattr(warning, 'message', warning)}",
                action_type=action_type,
                zone=zone,
                reservation_name=reservation_name,
                operation_id=str(operation_id) if operation_id else None,
                warning_code=str(getattr(warning, "code", "")),
            )

        return result

    def create_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        """Create a new Compute Engine reservation matching action.spec."""
        spec = action.spec
        props_kwargs: dict[str, Any] = {"machine_type": spec.machine_type}
        if spec.min_cpu_platform:
            props_kwargs["min_cpu_platform"] = spec.min_cpu_platform
        if spec.guest_accelerators:
            props_kwargs["guest_accelerators"] = [
                compute_v1.AcceleratorConfig(
                    accelerator_type=acc.accelerator_type,
                    accelerator_count=acc.accelerator_count,
                ) for acc in spec.guest_accelerators
            ]
        if spec.local_ssds:
            props_kwargs["local_ssds"] = [
                compute_v1.
                AllocationSpecificSKUAllocationAllocatedInstancePropertiesReservedDisk(
                    disk_size_gb=disk.disk_size_gb,
                    interface=disk.interface,
                ) for disk in spec.local_ssds
            ]

        instance_properties = (
            compute_v1.
            AllocationSpecificSKUAllocationReservedInstanceProperties(
                **props_kwargs))

        if action.target_share_type == "SPECIFIC_PROJECTS" and action.consumer_projects:
            share_settings = compute_v1.ShareSettings(
                share_type="SPECIFIC_PROJECTS",
                project_map={
                    proj: compute_v1.ShareSettingsProjectConfig(project_id=proj)
                    for proj in sorted(action.consumer_projects)
                },
            )
        else:
            share_settings = compute_v1.ShareSettings(share_type="LOCAL")

        reservation_resource = compute_v1.Reservation(
            name=action.reservation_name,
            description=
            (f"Managed by compute-reservation-manager (fingerprint={spec.fingerprint()})"
            ),
            specific_reservation_required=False,
            specific_reservation=compute_v1.AllocationSpecificSKUReservation(
                count=action.target_count,
                instance_properties=instance_properties,
            ),
            share_settings=share_settings,
        )

        request = compute_v1.InsertReservationRequest(
            project=project_id,
            zone=action.zone,
            reservation_resource=reservation_resource,
        )
        try:
            operation = self._reservations.insert(request=request)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type=action.action_type.value,
                zone=action.zone,
                reservation_name=action.reservation_name,
            ) from exc

        self._wait_for_operation(
            operation,
            action_type=action.action_type.value,
            zone=action.zone,
            reservation_name=action.reservation_name,
        )

    def resize_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        """Resize an existing Compute Engine reservation to action.target_count."""
        request = compute_v1.ResizeReservationRequest(
            project=project_id,
            zone=action.zone,
            reservation=action.reservation_name,
            reservations_resize_request_resource=compute_v1.
            ReservationsResizeRequest(specific_sku_count=action.target_count,),
        )
        try:
            operation = self._reservations.resize(request=request)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type=action.action_type.value,
                zone=action.zone,
                reservation_name=action.reservation_name,
            ) from exc

        self._wait_for_operation(
            operation,
            action_type=action.action_type.value,
            zone=action.zone,
            reservation_name=action.reservation_name,
        )

    def update_sharing(self, project_id: str,
                       action: ReconciliationAction) -> None:
        """Update shareSettings (shareType and/or projectMap) on an existing reservation."""
        paths: list[str]
        reservation_resource: compute_v1.Reservation

        if (action.current_share_type == "LOCAL" and
                action.target_share_type == "SPECIFIC_PROJECTS"):
            projects_to_add = sorted(action.consumer_projects_to_add or
                                     action.consumer_projects)
            paths = [
                "shareSettings.shareType",
                *(f"shareSettings.projectMap.{proj}"
                  for proj in projects_to_add),
            ]
            reservation_resource = compute_v1.Reservation(
                name=action.reservation_name,
                share_settings=compute_v1.ShareSettings(
                    share_type="SPECIFIC_PROJECTS",
                    project_map={
                        proj:
                            compute_v1.ShareSettingsProjectConfig(
                                project_id=proj) for proj in projects_to_add
                    },
                ),
            )
        elif (action.current_share_type == "SPECIFIC_PROJECTS" and
              action.target_share_type == "LOCAL"):
            projects_to_remove = sorted(action.consumer_projects_to_remove)
            if projects_to_remove:
                paths = [
                    "shareSettings.shareType",
                    *(f"shareSettings.projectMap.{proj}"
                      for proj in projects_to_remove),
                ]
            else:
                paths = ["shareSettings.shareType", "shareSettings.projects"]
            reservation_resource = compute_v1.Reservation(
                name=action.reservation_name,
                share_settings=compute_v1.ShareSettings(share_type="LOCAL"),
            )
        elif action.consumer_projects_to_add:
            projects_to_add = sorted(action.consumer_projects_to_add)
            paths = [
                f"shareSettings.projectMap.{proj}" for proj in projects_to_add
            ]
            reservation_resource = compute_v1.Reservation(
                name=action.reservation_name,
                share_settings=compute_v1.ShareSettings(project_map={
                    proj: compute_v1.ShareSettingsProjectConfig(project_id=proj)
                    for proj in projects_to_add
                },),
            )
        elif action.consumer_projects_to_remove:
            projects_to_remove = sorted(action.consumer_projects_to_remove)
            paths = [
                f"shareSettings.projectMap.{proj}"
                for proj in projects_to_remove
            ]
            # Per Compute Engine REST docs, removing consumer projects omits shareSettings.
            reservation_resource = compute_v1.Reservation(
                name=action.reservation_name)
        else:
            return

        request = compute_v1.UpdateReservationRequest(
            project=project_id,
            zone=action.zone,
            reservation=action.reservation_name,
            paths=",".join(paths),
            reservation_resource=reservation_resource,
        )
        try:
            operation = self._reservations.update(request=request)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type=action.action_type.value,
                zone=action.zone,
                reservation_name=action.reservation_name,
            ) from exc

        self._wait_for_operation(
            operation,
            action_type=action.action_type.value,
            zone=action.zone,
            reservation_name=action.reservation_name,
        )

    def delete_reservation(self, project_id: str,
                           action: ReconciliationAction) -> None:
        """Delete an unused managed Compute Engine reservation."""
        request = compute_v1.DeleteReservationRequest(
            project=project_id,
            zone=action.zone,
            reservation=action.reservation_name,
        )
        try:
            operation = self._reservations.delete(request=request)
        except Exception as exc:
            raise classify_api_error(
                exc,
                action_type=action.action_type.value,
                zone=action.zone,
                reservation_name=action.reservation_name,
            ) from exc

        self._wait_for_operation(
            operation,
            action_type=action.action_type.value,
            zone=action.zone,
            reservation_name=action.reservation_name,
        )
