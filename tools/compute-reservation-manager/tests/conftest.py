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
    asset_type: str = "compute.googleapis.com/Instance"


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
        asset_type="compute.googleapis.com/Instance",
    )


def make_node_pool_asset(
    *,
    name: str = "nap-n2-standard-4-abc123",
    project_number: str = "222222222222",
    project_id: str | None = None,
    asset_project: str | None = None,
    cluster_location: str = "us-central1",
    cluster_name: str = "autopilot-prod",
    is_zonal_path: bool = False,
    machine_type: str | None = "n2-standard-4",
    status: str = "RUNNING",
    compute_class: str | None = "my-custom-class",
    extra_labels: dict[str, str] | None = None,
    autopilot_enabled: bool | None = None,
    instance_group_urls: list[str] | None = None,
    locations: list[str] | None = None,
    min_cpu_platform: str | None = None,
    reservation_affinity_type: str | None = "ANY_RESERVATION",
    reservation_affinity_raw: dict[str, Any] | None = None,
    spot: bool = False,
    preemptible: bool = False,
    flex_start: bool = False,
    queued_provisioning: bool = False,
    node_group: str | None = None,
    sole_tenant_affinities: list[dict[str, Any]] | None = None,
    accelerators: list[dict[str, Any]] | None = None,
    local_ssd_count: int | None = None,
    ephemeral_storage_local_ssd: dict[str, Any] | None = None,
    local_nvme_ssd_block: dict[str, Any] | None = None,
    tpu_topology: str | None = None,
    include_self_link: bool = True,
    ancestors: list[str] | None = None,
) -> FakeAsset:
    resolved_project_id = project_id or project_number
    path_project = asset_project or resolved_project_id
    loc_segment = "zones" if is_zonal_path else "locations"

    labels: dict[str, str] = {}
    if compute_class is not None:
        labels["cloud.google.com/compute-class"] = compute_class
    if extra_labels:
        labels.update(extra_labels)

    node_config: dict[str, Any] = {}
    if machine_type is not None:
        node_config["machineType"] = machine_type
    if labels:
        node_config["labels"] = labels
    if min_cpu_platform is not None:
        node_config["minCpuPlatform"] = min_cpu_platform
    if reservation_affinity_raw is not None:
        node_config["reservationAffinity"] = reservation_affinity_raw
    elif reservation_affinity_type is not None:
        node_config["reservationAffinity"] = {
            "consumeReservationType": reservation_affinity_type,
        }
    if spot:
        node_config["spot"] = True
    if preemptible:
        node_config["preemptible"] = True
    if flex_start:
        node_config["flexStart"] = True
    if node_group is not None:
        node_config["nodeGroup"] = node_group
    if sole_tenant_affinities:
        node_config["soleTenantConfig"] = {
            "nodeAffinities": sole_tenant_affinities,
        }
    if accelerators:
        node_config["accelerators"] = accelerators
    if local_ssd_count is not None:
        node_config["localSsdCount"] = local_ssd_count
    if ephemeral_storage_local_ssd is not None:
        node_config[
            "ephemeralStorageLocalSsdConfig"] = ephemeral_storage_local_ssd
    if local_nvme_ssd_block is not None:
        node_config["localNvmeSsdBlockConfig"] = local_nvme_ssd_block

    data: dict[str, Any] = {
        "name": name,
        "status": status,
        "config": node_config,
    }
    if include_self_link:
        data["selfLink"] = (
            f"https://container.googleapis.com/v1/projects/{resolved_project_id}/"
            f"{loc_segment}/{cluster_location}/clusters/{cluster_name}/nodePools/{name}"
        )
    if autopilot_enabled is not None:
        data["autopilotConfig"] = {"enabled": autopilot_enabled}
    if instance_group_urls is not None:
        data["instanceGroupUrls"] = instance_group_urls
    if locations is not None:
        data["locations"] = locations
    if queued_provisioning:
        data["queuedProvisioning"] = {"enabled": True}
    if tpu_topology is not None:
        data["placementPolicy"] = {"tpuTopology": tpu_topology}

    resolved_ancestors = (ancestors if ancestors is not None else [
        f"projects/{project_number}", "organizations/999999999999"
    ])
    return FakeAsset(
        name=(f"//container.googleapis.com/projects/{path_project}/"
              f"{loc_segment}/{cluster_location}/clusters/{cluster_name}/"
              f"nodePools/{name}"),
        ancestors=resolved_ancestors,
        resource=FakeAssetResource(data=data),
        asset_type="container.googleapis.com/NodePool",
    )


def make_k8s_node_asset(
    *,
    name: str = "gk3-autopilot-prod-nap-n2-standard-4-abc123-node1",
    project_number: str = "222222222222",
    project_id: str | None = None,
    asset_project: str | None = None,
    cluster_location: str = "us-central1",
    cluster_name: str = "autopilot-prod",
    is_zonal_path: bool = False,
    node_pool_name: str | None = "nap-n2-standard-4-abc123",
    zone: str | None = "us-central1-a",
    compute_class: str | None = "my-custom-class",
    instance_type: str | None = "n2-standard-4",
    ready_status: str | None = "True",
    phase: str | None = None,
    deletion_timestamp: str | None = None,
    provider_id: str | None = None,
    extra_labels: dict[str, str] | None = None,
    ancestors: list[str] | None = None,
) -> FakeAsset:
    resolved_project_id = project_id or project_number
    path_project = asset_project or resolved_project_id
    loc_segment = "zones" if is_zonal_path else "locations"

    labels: dict[str, str] = {}
    if node_pool_name is not None:
        labels["cloud.google.com/gke-nodepool"] = node_pool_name
    if zone is not None:
        labels["topology.kubernetes.io/zone"] = zone
    if compute_class is not None:
        labels["cloud.google.com/compute-class"] = compute_class
    if instance_type is not None:
        labels["node.kubernetes.io/instance-type"] = instance_type
    if extra_labels:
        labels.update(extra_labels)

    metadata: dict[str, Any] = {"name": name, "labels": labels}
    if deletion_timestamp is not None:
        metadata["deletionTimestamp"] = deletion_timestamp

    spec: dict[str, Any] = {}
    if provider_id is None and zone is not None:
        spec["providerID"] = f"gce://{resolved_project_id}/{zone}/{name}"
    elif provider_id:
        spec["providerID"] = provider_id

    status_obj: dict[str, Any] = {}
    if phase is not None:
        status_obj["phase"] = phase
    if ready_status is not None:
        status_obj["conditions"] = [
            {
                "type": "MemoryPressure",
                "status": "False"
            },
            {
                "type": "Ready",
                "status": ready_status
            },
        ]

    data: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": metadata,
        "spec": spec,
        "status": status_obj,
    }
    resolved_ancestors = (ancestors if ancestors is not None else [
        f"projects/{project_number}", "organizations/999999999999"
    ])
    return FakeAsset(
        name=(f"//container.googleapis.com/projects/{path_project}/"
              f"{loc_segment}/{cluster_location}/clusters/{cluster_name}/"
              f"k8s/nodes/{name}"),
        ancestors=resolved_ancestors,
        resource=FakeAssetResource(data=data),
        asset_type="k8s.io/Node",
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
