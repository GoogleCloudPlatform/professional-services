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
"""Shared pytest fixtures and test factories."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from reservation_manager.config import Config
from reservation_manager.models import ExistingReservation, ReservationSpec


@dataclass
class FakeAssetResource:
    data: Any


@dataclass
class FakeAsset:
    name: str
    ancestors: list[str]
    resource: FakeAssetResource


def make_instance_asset(
    *,
    name: str = "vm-1",
    project_number: str = "222222222222",
    project_id: str | None = None,
    zone: str = "us-central1-a",
    machine_type: str = "n2-standard-4",
    status: str = "RUNNING",
    min_cpu_platform: str | None = None,
    cpu_platform: str = "Intel Cascade Lake",
    provisioning_model: str = "STANDARD",
    preemptible: bool = False,
    node_affinities: list[dict[str, Any]] | None = None,
    reservation_affinity_type: str = "ANY_RESERVATION",
    guest_accelerators: list[dict[str, Any]] | None = None,
    disks: list[dict[str, Any]] | None = None,
) -> FakeAsset:
    resolved_project_id = project_id or project_number
    data: dict[str, Any] = {
        "name":
            name,
        "status":
            status,
        "selfLink": (
            f"https://www.googleapis.com/compute/v1/projects/{resolved_project_id}/"
            f"zones/{zone}/instances/{name}"),
        "zone":
            f"https://www.googleapis.com/compute/v1/projects/{resolved_project_id}/zones/{zone}",
        "machineType": (
            f"https://www.googleapis.com/compute/v1/projects/{resolved_project_id}/zones/{zone}/"
            f"machineTypes/{machine_type}"),
        "cpuPlatform":
            cpu_platform,
        "scheduling": {
            "provisioningModel": provisioning_model,
            "preemptible": preemptible,
        },
        "reservationAffinity": {
            "consumeReservationType": reservation_affinity_type,
        },
    }
    if min_cpu_platform is not None:
        data["minCpuPlatform"] = min_cpu_platform
    if node_affinities:
        data["scheduling"]["nodeAffinities"] = node_affinities
    if guest_accelerators:
        data["guestAccelerators"] = guest_accelerators
    if disks:
        data["disks"] = disks

    return FakeAsset(
        name=
        (f"//compute.googleapis.com/projects/{resolved_project_id}/zones/{zone}/instances/{name}"
        ),
        ancestors=[f"projects/{project_number}", "organizations/999999999999"],
        resource=FakeAssetResource(data=data),
    )


def make_existing_reservation(
    *,
    name: str,
    zone: str = "us-central1-a",
    machine_type: str = "n2-standard-4",
    spec: ReservationSpec | None = None,
    count: int = 5,
    in_use_count: int = 0,
    status: str = "READY",
    specific_reservation_required: bool = False,
    commitment: str = "",
    linked_commitments: tuple[str, ...] = (),
    share_type: str = "LOCAL",
    shared_project_numbers: frozenset[str] = frozenset(),
    description: str = "",
    is_managed: bool = True,
) -> ExistingReservation:
    resolved_spec = spec or ReservationSpec(zone=zone,
                                            machine_type=machine_type)
    return ExistingReservation(
        name=name,
        zone=resolved_spec.zone,
        spec=resolved_spec,
        count=count,
        in_use_count=in_use_count,
        status=status,
        specific_reservation_required=specific_reservation_required,
        commitment=commitment,
        linked_commitments=linked_commitments,
        share_type=share_type,
        shared_project_numbers=shared_project_numbers,
        description=description,
        is_managed=is_managed,
    )


@pytest.fixture
def base_config() -> Config:
    return Config(
        cai_parent="organizations/999999999999",
        central_project_id="central-res-project",
        reservation_prefix="auto-res-",
        dry_run=True,
        max_scale_down_percent=10.0,
        scale_down_guard_min_drop=2,
        force_scale_down=False,
        max_reservations_per_zone=100,
    )
