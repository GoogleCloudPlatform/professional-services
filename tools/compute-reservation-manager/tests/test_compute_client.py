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
"""Unit tests for ComputeReservationsClient protobuf construction and error classification."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.cloud import compute_v1

from reservation_manager.compute_client import ComputeReservationsClient
from reservation_manager.errors import ReservationApiError
from reservation_manager.models import (
    AcceleratorSpec,
    ActionType,
    LocalSsdSpec,
    ReconciliationAction,
    ReservationSpec,
)


def _ok_operation(name: str = "op-1",
                  warnings: list | None = None) -> MagicMock:
    op = MagicMock()
    op.name = name
    op.error_code = None
    op.error_message = None
    op.warnings = warnings or []
    op.result.return_value = None
    return op


def test_get_project_number() -> None:
    projects_client = MagicMock()
    projects_client.get.return_value = compute_v1.Project(id=123456789012,
                                                          name="central-proj")

    client = ComputeReservationsClient(
        reservations_client=MagicMock(),
        projects_client=projects_client,
    )
    assert client.get_project_number("central-proj") == "123456789012"


def test_list_reservations_parses_managed_unmanaged_and_commitments() -> None:
    res_managed = compute_v1.Reservation(
        name="auto-res-n2-standard-4-111111111111",
        zone=
        "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
        status="READY",
        specific_reservation_required=False,
        specific_reservation=compute_v1.AllocationSpecificSKUReservation(
            count=5,
            in_use_count=3,
            instance_properties=compute_v1.
            AllocationSpecificSKUAllocationReservedInstanceProperties(
                machine_type="n2-standard-4",
                min_cpu_platform="Intel Ice Lake",
                guest_accelerators=[
                    compute_v1.AcceleratorConfig(
                        accelerator_type="nvidia-tesla-t4",
                        accelerator_count=1,
                    )
                ],
                local_ssds=[
                    compute_v1.
                    AllocationSpecificSKUAllocationAllocatedInstancePropertiesReservedDisk(
                        disk_size_gb=375,
                        interface="NVME",
                    )
                ],
            ),
        ),
        share_settings=compute_v1.ShareSettings(
            share_type="SPECIFIC_PROJECTS",
            project_map={
                "200": compute_v1.ShareSettingsProjectConfig(project_id="200"),
            },
        ),
    )
    # Even if prefixed with auto-res-, a commitment-attached reservation MUST NOT be managed.
    res_cud = compute_v1.Reservation(
        name="auto-res-cud-attached",
        zone="us-central1-a",
        status="READY",
        commitment="projects/p/regions/us-central1/commitments/c1",
        specific_reservation=compute_v1.AllocationSpecificSKUReservation(
            count=10,
            instance_properties=compute_v1.
            AllocationSpecificSKUAllocationReservedInstanceProperties(
                machine_type="n2-standard-4",),
        ),
    )

    reservations_client = MagicMock()
    reservations_client.aggregated_list.return_value = [(
        "zones/us-central1-a",
        SimpleNamespace(reservations=[res_managed, res_cud]),
    )]

    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )
    items = client.list_reservations("central-proj", "auto-res-")
    assert len(items) == 2

    managed = items[0]
    assert managed.is_managed is True
    assert managed.count == 5
    assert managed.in_use_count == 3
    assert managed.share_type == "SPECIFIC_PROJECTS"
    assert managed.shared_project_numbers == frozenset({"200"})
    assert managed.spec.min_cpu_platform == "Intel Ice Lake"
    assert managed.spec.guest_accelerators == (AcceleratorSpec(
        "nvidia-tesla-t4", 1),)
    assert managed.spec.local_ssds == (LocalSsdSpec("NVME", 375),)

    cud = items[1]
    assert cud.is_managed is False
    assert cud.share_type == "LOCAL"


def test_create_reservation_builds_exact_shared_protobuf() -> None:
    reservations_client = MagicMock()
    reservations_client.insert.return_value = _ok_operation()

    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )
    spec = ReservationSpec(
        zone="us-central1-a",
        machine_type="n1-standard-8",
        min_cpu_platform="Intel Skylake",
        guest_accelerators=(AcceleratorSpec("nvidia-tesla-t4", 2),),
        local_ssds=(LocalSsdSpec("NVME", 375),),
    )
    action = ReconciliationAction(
        action_type=ActionType.CREATE,
        zone="us-central1-a",
        reservation_name="auto-res-n1-standard-8-abcdef123456",
        spec=spec,
        target_count=4,
        target_share_type="SPECIFIC_PROJECTS",
        consumer_projects=frozenset({"300", "200"}),
    )

    client.create_reservation("central-proj", action)

    req = reservations_client.insert.call_args.kwargs["request"]
    assert isinstance(req, compute_v1.InsertReservationRequest)
    assert req.project == "central-proj"
    assert req.zone == "us-central1-a"
    res = req.reservation_resource
    assert res.name == "auto-res-n1-standard-8-abcdef123456"
    assert res.specific_reservation_required is False
    assert res.specific_reservation.count == 4
    assert res.specific_reservation.instance_properties.machine_type == "n1-standard-8"
    assert res.specific_reservation.instance_properties.min_cpu_platform == "Intel Skylake"
    assert len(
        res.specific_reservation.instance_properties.guest_accelerators) == 1
    assert len(res.specific_reservation.instance_properties.local_ssds) == 1
    assert res.share_settings.share_type == "SPECIFIC_PROJECTS"
    assert sorted(res.share_settings.project_map.keys()) == ["200", "300"]


def test_resize_reservation_uses_reservations_resize_request() -> None:
    reservations_client = MagicMock()
    reservations_client.resize.return_value = _ok_operation()
    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )

    action = ReconciliationAction(
        action_type=ActionType.RESIZE_UP,
        zone="us-central1-a",
        reservation_name="auto-res-n2-standard-4-111111111111",
        spec=ReservationSpec(zone="us-central1-a",
                             machine_type="n2-standard-4"),
        current_count=5,
        target_count=8,
    )
    client.resize_reservation("central-proj", action)

    req = reservations_client.resize.call_args.kwargs["request"]
    assert isinstance(req, compute_v1.ResizeReservationRequest)
    assert req.reservations_resize_request_resource.specific_sku_count == 8


def test_update_sharing_paths_for_local_to_shared_and_project_removal() -> None:
    reservations_client = MagicMock()
    reservations_client.update.return_value = _ok_operation()
    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")

    # 1. LOCAL -> SPECIFIC_PROJECTS
    client.update_sharing(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.UPDATE_SHARING,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_share_type="LOCAL",
            target_share_type="SPECIFIC_PROJECTS",
            consumer_projects=frozenset({"200", "300"}),
            consumer_projects_to_add=frozenset({"200", "300"}),
        ),
    )
    req_l2s = reservations_client.update.call_args.kwargs["request"]
    assert isinstance(req_l2s, compute_v1.UpdateReservationRequest)
    assert req_l2s.paths == (
        "shareSettings.shareType,shareSettings.projectMap.200,shareSettings.projectMap.300"
    )
    assert req_l2s.reservation_resource.share_settings.share_type == "SPECIFIC_PROJECTS"

    # 2. Remove consumer project (must omit share_settings in body)
    client.update_sharing(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.UPDATE_SHARING,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_share_type="SPECIFIC_PROJECTS",
            target_share_type="SPECIFIC_PROJECTS",
            consumer_projects=frozenset({"200"}),
            consumer_projects_to_remove=frozenset({"300"}),
        ),
    )
    req_rm = reservations_client.update.call_args.kwargs["request"]
    assert req_rm.paths == "shareSettings.projectMap.300"
    assert not req_rm.reservation_resource.share_settings.share_type
    assert not req_rm.reservation_resource.share_settings.project_map


def test_lro_stockout_error_classified_as_stockout() -> None:
    failed_op = MagicMock()
    failed_op.name = "op-stockout-99"
    failed_op.error_code = "ZONE_RESOURCE_POOL_EXHAUSTED"
    failed_op.error_message = "Zone us-central1-a does not have enough resources available"
    failed_op.result.return_value = None
    failed_op.exception.return_value = RuntimeError(failed_op.error_message)

    reservations_client = MagicMock()
    reservations_client.insert.return_value = failed_op

    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )
    action = ReconciliationAction(
        action_type=ActionType.CREATE,
        zone="us-central1-a",
        reservation_name="auto-res-a2-highgpu-1g-1234567890ab",
        spec=ReservationSpec(zone="us-central1-a",
                             machine_type="a2-highgpu-1g"),
        target_count=4,
        target_share_type="LOCAL",
    )

    with pytest.raises(ReservationApiError) as exc_info:
        client.create_reservation("central-proj", action)

    assert exc_info.value.category == "stockout"
    assert exc_info.value.operation_id == "op-stockout-99"
    assert exc_info.value.gcp_error_code == "ZONE_RESOURCE_POOL_EXHAUSTED"


def test_update_sharing_shared_to_local_and_add_projects_and_delete() -> None:
    reservations_client = MagicMock()
    reservations_client.update.return_value = _ok_operation()
    reservations_client.delete.return_value = _ok_operation()
    client = ComputeReservationsClient(
        reservations_client=reservations_client,
        projects_client=MagicMock(),
    )
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")

    # SPECIFIC_PROJECTS -> LOCAL (clears consumer projects via v1 projectMap)
    client.update_sharing(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.UPDATE_SHARING,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_share_type="SPECIFIC_PROJECTS",
            target_share_type="LOCAL",
            consumer_projects_to_remove=frozenset({"300", "200"}),
        ),
    )
    req_s2l = reservations_client.update.call_args.kwargs["request"]
    assert req_s2l.paths == (
        "shareSettings.shareType,shareSettings.projectMap.200,shareSettings.projectMap.300"
    )
    assert req_s2l.reservation_resource.share_settings.share_type == "LOCAL"
    assert not req_s2l.reservation_resource.share_settings.project_map

    # SPECIFIC_PROJECTS -> LOCAL fallback when consumer_projects_to_remove is empty
    client.update_sharing(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.UPDATE_SHARING,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_share_type="SPECIFIC_PROJECTS",
            target_share_type="LOCAL",
        ),
    )
    req_s2l_fallback = reservations_client.update.call_args.kwargs["request"]
    assert req_s2l_fallback.paths == "shareSettings.shareType,shareSettings.projects"
    assert req_s2l_fallback.reservation_resource.share_settings.share_type == "LOCAL"
    assert not req_s2l_fallback.reservation_resource.share_settings.project_map

    # SPECIFIC_PROJECTS add project
    client.update_sharing(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.UPDATE_SHARING,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_share_type="SPECIFIC_PROJECTS",
            target_share_type="SPECIFIC_PROJECTS",
            consumer_projects=frozenset({"200", "400"}),
            consumer_projects_to_add=frozenset({"400"}),
        ),
    )
    req_add = reservations_client.update.call_args.kwargs["request"]
    assert req_add.paths == "shareSettings.projectMap.400"
    assert list(
        req_add.reservation_resource.share_settings.project_map.keys()) == [
            "400"
        ]

    # DELETE
    client.delete_reservation(
        "central-proj",
        ReconciliationAction(
            action_type=ActionType.DELETE,
            zone="us-central1-a",
            reservation_name="auto-res-1",
            spec=spec,
            current_count=1,
            target_count=0,
        ),
    )
    req_del = reservations_client.delete.call_args.kwargs["request"]
    assert isinstance(req_del, compute_v1.DeleteReservationRequest)
    assert req_del.reservation == "auto-res-1"
