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
"""Unit tests for Cloud Asset Inventory instance fetching and eligibility filtering."""

from __future__ import annotations

from unittest.mock import MagicMock

from google.protobuf.struct_pb2 import Struct

from reservation_manager.config import Config
from reservation_manager.inventory import (
    AssetInventoryClient,
    parse_gke_assets,
    parse_instance_assets,
    parse_inventory_assets,
)
from reservation_manager.models import AcceleratorSpec, LocalSsdSpec, ReservationSpec
from tests.conftest import (
    FakeAsset,
    FakeAssetResource,
    make_instance_asset,
    make_k8s_node_asset,
    make_node_pool_asset,
)


def test_parse_filters_non_eligible_instances_and_groups_by_exact_spec(
    base_config: Config,) -> None:
    assets = [
        # Eligible: standard RUNNING VM in proj 222
        make_instance_asset(
            name="vm-1",
            project_number="222",
            zone="us-central1-a",
            machine_type="n2-standard-4",
            cpu_platform="Intel Cascade Lake",  # runtime cpuPlatform ignored
        ),
        # Eligible: identical spec in proj 333 -> grouped together
        make_instance_asset(
            name="vm-2",
            project_number="333",
            zone="us-central1-a",
            machine_type="n2-standard-4",
            cpu_platform=
            "Intel Ice Lake",  # different runtime cpuPlatform, still no minCpuPlatform
        ),
        # Eligible: explicit minCpuPlatform + GPU + Local SSDs
        make_instance_asset(
            name="vm-gpu",
            project_number="222",
            zone="us-central1-a",
            machine_type="n1-standard-8",
            min_cpu_platform="Intel Skylake",
            guest_accelerators=[{
                "acceleratorType": (
                    "projects/p/zones/us-central1-a/acceleratorTypes/nvidia-tesla-t4"
                ),
                "acceleratorCount": 2,
            }],
            disks=[
                {
                    "type": "PERSISTENT",
                    "diskSizeGb": "100",
                    "interface": "SCSI"
                },
                {
                    "type": "SCRATCH",
                    "diskSizeGb": "375",
                    "interface": "NVME"
                },
                {
                    "type": "SCRATCH",
                    "diskSizeGb": "375",
                    "interface": "NVME"
                },
            ],
        ),
        # Excluded: TERMINATED
        make_instance_asset(name="vm-stopped", status="TERMINATED"),
        # Excluded: SPOT
        make_instance_asset(name="vm-spot", provisioning_model="SPOT"),
        # Excluded: preemptible
        make_instance_asset(name="vm-preempt", preemptible=True),
        # Excluded: sole-tenant
        make_instance_asset(name="vm-sole",
                            node_affinities=[{
                                "key": "env",
                                "values": ["prod"]
                            }]),
        # Excluded: NO_RESERVATION affinity
        make_instance_asset(name="vm-no-res",
                            reservation_affinity_type="NO_RESERVATION"),
        # Excluded: SPECIFIC_RESERVATION affinity
        make_instance_asset(name="vm-spec-res",
                            reservation_affinity_type="SPECIFIC_RESERVATION"),
        # Excluded: legacy non-reservable shared-core machine types
        make_instance_asset(name="vm-g1", machine_type="g1-small"),
        make_instance_asset(name="vm-f1", machine_type="f1-micro"),
        # Excluded: A3 High with < 8 GPUs
        make_instance_asset(
            name="vm-a3-4g",
            machine_type="a3-highgpu-4g",
            guest_accelerators=[{
                "acceleratorType": "nvidia-h100-80gb",
                "acceleratorCount": 4
            }],
        ),
        # Eligible: A3 High with 8 GPUs
        make_instance_asset(
            name="vm-a3-8g",
            project_number="444",
            zone="us-central1-a",
            machine_type="a3-highgpu-8g",
            guest_accelerators=[{
                "acceleratorType": "nvidia-h100-80gb",
                "acceleratorCount": 8
            }],
        ),
    ]

    result = parse_instance_assets(assets, base_config)
    assert result.instances_scanned == 13
    assert result.instances_eligible == 4
    assert result.skipped_instances == {
        "not_running": 1,
        "spot_or_preemptible": 2,
        "sole_tenant": 1,
        "reservation_affinity_excluded": 2,
        "unsupported_machine_type": 3,
    }

    n2_spec = ReservationSpec(zone="us-central1-a",
                              machine_type="n2-standard-4")
    assert result.usage[n2_spec].count_by_project == {"222": 1, "333": 1}

    gpu_spec = ReservationSpec(
        zone="us-central1-a",
        machine_type="n1-standard-8",
        min_cpu_platform="Intel Skylake",
        guest_accelerators=(AcceleratorSpec("nvidia-tesla-t4", 2),),
        local_ssds=(LocalSsdSpec("NVME", 375), LocalSsdSpec("NVME", 375)),
    )
    assert result.usage[gpu_spec].count_by_project == {"222": 1}

    a3_spec = ReservationSpec(
        zone="us-central1-a",
        machine_type="a3-highgpu-8g",
        guest_accelerators=(AcceleratorSpec("nvidia-h100-80gb", 8),),
    )
    assert result.usage[a3_spec].count_by_project == {"444": 1}


def test_parse_supports_protobuf_struct_and_zone_machine_filters(
        base_config: Config) -> None:
    cfg = base_config.with_overrides({
        "included_zones": [r"^us-central1-a$", r"^us-central1-b$"],
        "excluded_zones": [r"-b$", r"-f$"],
        "excluded_machine_types": ["c3-*"],
    })

    pb_struct = Struct()
    pb_struct.update({
        "status":
            "RUNNING",
        "zone":
            "projects/p/zones/us-central1-a",
        "machineType":
            "projects/p/zones/us-central1-a/machineTypes/n2d-standard-4",
    })

    assets = [
        FakeAsset(
            name=
            "//compute.googleapis.com/projects/777/zones/us-central1-a/instances/vm-pb",
            ancestors=["projects/777", "organizations/999"],
            resource=FakeAssetResource(data=pb_struct),
        ),
        make_instance_asset(zone="us-central1-b", machine_type="n2-standard-4"),
        make_instance_asset(zone="europe-west1-b",
                            machine_type="n2-standard-4"),
        make_instance_asset(zone="us-central1-a", machine_type="c3-standard-4"),
    ]

    result = parse_instance_assets(assets, cfg)
    assert result.instances_eligible == 1
    assert result.skipped_instances == {
        "zone_excluded": 2,
        "unsupported_machine_type": 1,
    }


def test_asset_inventory_client_calls_list_assets_with_resource_content_type(
    base_config: Config,) -> None:
    mock_cai = MagicMock()
    mock_cai.list_assets.return_value = [
        make_instance_asset(
            project_number="222",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        )
    ]

    client = AssetInventoryClient(client=mock_cai)
    result = client.fetch_running_usage(base_config)

    mock_cai.list_assets.assert_called_once()
    req = mock_cai.list_assets.call_args.kwargs["request"]
    assert req.parent == base_config.cai_parent
    assert list(req.asset_types) == ["compute.googleapis.com/Instance"]
    assert result.instances_eligible == 1


def test_project_include_and_exclude_regex_filters(base_config: Config) -> None:
    assets = [
        make_instance_asset(
            name="vm-prod-1",
            project_number="101",
            project_id="prod-payments-01",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_instance_asset(
            name="vm-prod-2",
            project_number="102",
            project_id="prod-analytics-02",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_instance_asset(
            name="vm-prod-sandbox",
            project_number="103",
            project_id="prod-payments-sandbox",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_instance_asset(
            name="vm-dev",
            project_number="104",
            project_id="dev-payments-01",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        # Also verify fallback extraction when asset.name has no /projects/ segment.
        FakeAsset(
            name="instances/vm-fallback",
            ancestors=["projects/105", "organizations/999"],
            resource=FakeAssetResource(
                data={
                    "status":
                        "RUNNING",
                    "selfLink": (
                        "https://www.googleapis.com/compute/v1/projects/prod-core-05/"
                        "zones/us-central1-a/instances/vm-fallback"),
                    "zone":
                        "zones/us-central1-a",
                    "machineType":
                        "zones/us-central1-a/machineTypes/n2-standard-4",
                }),
        ),
    ]

    # 1. Default config (project_include=[".*"], project_exclude=[]) includes all 5.
    res_default = parse_instance_assets(assets, base_config)
    assert res_default.instances_eligible == 5
    assert res_default.skipped_instances == {}

    # 2. Inclusion first (multi-pattern array), then exclusion (multi-pattern array):
    #    - dev-payments-01 fails inclusion -> project_not_included
    #    - prod-payments-sandbox passes inclusion, fails exclusion -> project_excluded
    #    - prod-payments-01, prod-analytics-02, prod-core-05 are kept!
    cfg_both = base_config.with_overrides({
        "project_include": [r"^prod-payments-", r"^prod-(analytics|core)-"],
        "project_exclude": [r"-sandbox$", r"-test$"],
    })
    res_both = parse_instance_assets(assets, cfg_both)
    assert res_both.instances_scanned == 5
    assert res_both.instances_eligible == 3
    assert res_both.skipped_instances == {
        "project_not_included": 1,
        "project_excluded": 1,
    }
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    assert res_both.usage[spec].count_by_project == {
        "101": 1,
        "102": 1,
        "105": 1
    }

    # 3. Exclusion only (default inclusion [".*"] + multiple exclusion regexes):
    cfg_excl = base_config.with_overrides(
        {"project_exclude": [r"^dev-", r"sandbox$"]})
    res_excl = parse_instance_assets(assets, cfg_excl)
    assert res_excl.instances_eligible == 3
    assert res_excl.skipped_instances == {"project_excluded": 2}


def test_asset_inventory_client_sets_quota_project_to_central_project(
    base_config: Config,
    monkeypatch,
) -> None:
    created_client = MagicMock()
    created_client.list_assets.return_value = []
    client_ctor = MagicMock(return_value=created_client)
    monkeypatch.setattr(
        "reservation_manager.inventory.asset_v1.AssetServiceClient",
        client_ctor)

    inventory_client = AssetInventoryClient()
    result = inventory_client.fetch_running_usage(base_config)

    assert result.instances_scanned == 0
    client_ctor.assert_called_once()
    client_options = client_ctor.call_args.kwargs["client_options"]
    assert client_options.quota_project_id == base_config.central_project_id


def test_unspecified_reservation_affinity_is_eligible_and_debug_logs_skips(
    base_config: Config,) -> None:
    import io
    import json

    from reservation_manager.logging_utils import configure_logging

    buf = io.StringIO()
    configure_logging("DEBUG", stream=buf)

    assets = [
        make_instance_asset(
            name="vm-unspecified",
            project_number="201",
            project_id="prod-app-1",
            reservation_affinity_type="UNSPECIFIED",
        ),
        make_instance_asset(
            name="vm-cai-any-alloc",
            project_number="201",
            project_id="prod-app-1",
            zone="europe-west4-a",
            machine_type="e2-medium",
            reservation_affinity_type="ANY_ALLOCATION",
        ),
        make_instance_asset(
            name="vm-no-res",
            project_number="202",
            project_id="prod-app-2",
            reservation_affinity_type="NO_RESERVATION",
        ),
        make_instance_asset(
            name="vm-flex",
            project_number="202",
            project_id="prod-app-2",
            provisioning_model="FLEX_START",
        ),
        make_instance_asset(
            name="vm-stopped",
            project_number="203",
            project_id="prod-app-3",
            status="TERMINATED",
        ),
    ]

    result = parse_instance_assets(assets, base_config)
    assert result.instances_eligible == 2
    assert result.skipped_instances == {
        "reservation_affinity_excluded": 1,
        "spot_or_preemptible": 1,
        "not_running": 1,
    }

    events = [
        json.loads(line)
        for line in buf.getvalue().splitlines()
        if line.strip()
    ]
    skipped_events = {
        e["instance_name"]: e
        for e in events
        if e.get("event") == "instance_skipped"
    }
    assert set(skipped_events.keys()) == {"vm-no-res", "vm-flex", "vm-stopped"}
    assert skipped_events["vm-no-res"]["severity"] == "DEBUG"
    assert skipped_events["vm-no-res"][
        "skip_reason"] == "reservation_affinity_excluded"
    assert skipped_events["vm-no-res"][
        "consume_reservation_type"] == "NO_RESERVATION"
    assert skipped_events["vm-no-res"]["project_id"] == "prod-app-2"
    assert skipped_events["vm-flex"]["provisioning_model"] == "FLEX_START"
    assert skipped_events["vm-stopped"]["status"] == "TERMINATED"

    eligible_names = {
        e["instance_name"]
        for e in events
        if e.get("event") == "instance_eligible"
    }
    assert eligible_names == {"vm-unspecified", "vm-cai-any-alloc"}


def test_asset_inventory_client_queries_gke_assets_when_enabled_and_merges_demand(
    base_config: Config,) -> None:
    gke_cfg = base_config.with_overrides({"gke": {}})

    mock_cai = MagicMock()
    mock_cai.list_assets.return_value = [
        make_instance_asset(
            name="vm-gce-1",
            project_number="222",
            project_id="prod-app-1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_node_pool_asset(
            name="nap-n2-standard-4-p1",
            project_number="222",
            project_id="prod-app-1",
            cluster_location="us-central1",
            cluster_name="autopilot-1",
            machine_type="n2-standard-4",
            compute_class="custom-web",
            reservation_affinity_type="ANY_RESERVATION",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-1-nap-n2-standard-4-p1-n1",
            project_number="222",
            project_id="prod-app-1",
            cluster_location="us-central1",
            cluster_name="autopilot-1",
            node_pool_name="nap-n2-standard-4-p1",
            zone="us-central1-a",
            compute_class="custom-web",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-1-nap-n2-standard-4-p1-n2",
            project_number="222",
            project_id="prod-app-1",
            cluster_location="us-central1",
            cluster_name="autopilot-1",
            node_pool_name="nap-n2-standard-4-p1",
            zone="us-central1-b",
            compute_class="custom-web",
        ),
    ]

    client = AssetInventoryClient(client=mock_cai)
    result = client.fetch_running_usage(gke_cfg)

    mock_cai.list_assets.assert_called_once()
    req = mock_cai.list_assets.call_args.kwargs["request"]
    assert list(req.asset_types) == [
        "compute.googleapis.com/Instance",
        "container.googleapis.com/NodePool",
        "k8s.io/Node",
    ]
    assert result.instances_scanned == 1
    assert result.instances_eligible == 1
    assert result.gke_node_pools_scanned == 1
    assert result.gke_node_pools_eligible == 1
    assert result.gke_node_pools_missing_reservation_affinity == 0
    assert result.gke_nodes_scanned == 2
    assert result.gke_nodes_eligible == 2

    spec_a = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    spec_b = ReservationSpec(zone="us-central1-b", machine_type="n2-standard-4")
    # GCE VM + GKE Autopilot node in us-central1-a consolidate into 2.
    assert result.usage[spec_a].count_by_project == {"222": 2}
    assert result.usage[spec_b].count_by_project == {"222": 1}


def test_parse_gke_eligible_pools_hardware_affinities_and_protobuf_struct(
    base_config: Config,) -> None:
    cfg = base_config.with_overrides({"gke": {}})

    # Pool 1: Autopilot cluster (detected via gk3- node), ANY_RESERVATION_THEN_FAIL,
    # explicit minCpuPlatform, GPU (string count as in protojson), SCSI + NVME local SSDs.
    np_gpu = make_node_pool_asset(
        name="nap-g2-gpu-1",
        project_number="301",
        project_id="gke-prod-1",
        cluster_location="us-central1",
        cluster_name="ap-cluster",
        machine_type="g2-standard-8",
        compute_class="gpu-serving",
        min_cpu_platform="Intel Cascade Lake",
        reservation_affinity_type="ANY_RESERVATION_THEN_FAIL",
        accelerators=[{
            "acceleratorType": "nvidia-l4",
            "acceleratorCount": "1",
        }],
        local_ssd_count=1,
        ephemeral_storage_local_ssd={
            "localSsdCount": 1,
            "dataCacheCount": 1,
        },
        local_nvme_ssd_block={"localSsdCount": 1},
    )
    node_gpu = make_k8s_node_asset(
        name="gk3-ap-cluster-nap-g2-gpu-1-aaa",
        project_number="301",
        project_id="gke-prod-1",
        cluster_location="us-central1",
        cluster_name="ap-cluster",
        node_pool_name="nap-g2-gpu-1",
        zone="us-central1-a",
        compute_class="gpu-serving",
        instance_type="g2-standard-8",
    )

    # Pool 2: Autopilot-in-Standard (autopilotConfig.enabled=True), minCpuPlatform="automatic"
    # normalized to "", ANY_ALLOCATION accepted defensively, protobuf Struct payload + list labels.
    pb_np_struct = Struct()
    pb_np_struct.update({
        "name": "ap-in-std-pool",
        "status": "RUNNING",
        "autopilotConfig": {
            "enabled": True
        },
        "config": {
            "machineType": "c3-standard-8",
            "minCpuPlatform": "automatic",
            "labels": [{
                "key": "cloud.google.com/compute-class",
                "value": "high-perf-custom",
            }],
            "reservationAffinity": {
                "consumeReservationType": "ANY_ALLOCATION",
            },
        },
    })
    np_pb = FakeAsset(
        name=("//container.googleapis.com/projects/gke-prod-2/locations/"
              "europe-west1/clusters/std-with-ap/nodePools/ap-in-std-pool"),
        ancestors=["projects/302", "organizations/999"],
        resource=FakeAssetResource(data=pb_np_struct),
        asset_type="container.googleapis.com/NodePool",
    )
    node_pb = make_k8s_node_asset(
        name="gk3-std-with-ap-ap-in-std-pool-bbb",
        project_number="302",
        project_id="gke-prod-2",
        cluster_location="europe-west1",
        cluster_name="std-with-ap",
        node_pool_name="ap-in-std-pool",
        zone="europe-west1-b",
        compute_class=None,
        instance_type="c3-standard-8",
    )

    # Pool 3: Detected via gk3- MIG URL, 0 currently running nodes -> eligible pool, 0 usage.
    np_zero_nodes = make_node_pool_asset(
        name="nap-n2-zero",
        project_number="301",
        project_id="gke-prod-1",
        cluster_location="us-central1",
        cluster_name="ap-cluster",
        machine_type="n2-standard-4",
        compute_class="custom-zero",
        instance_group_urls=[
            "https://www.googleapis.com/compute/v1/projects/gke-prod-1/"
            "zones/us-central1-a/instanceGroupManagers/gk3-ap-cluster-nap-n2-zero-grp"
        ],
        locations=["us-central1-a"],
        reservation_affinity_type="ANY_RESERVATION",
    )

    result = parse_gke_assets([np_gpu, np_pb, np_zero_nodes],
                              [node_gpu, node_pb], cfg)

    assert result.gke_node_pools_scanned == 3
    assert result.gke_node_pools_eligible == 3
    assert result.gke_node_pools_missing_reservation_affinity == 0
    assert result.gke_nodes_scanned == 2
    assert result.gke_nodes_eligible == 2
    assert result.gke_skipped_node_pools == {}
    assert result.gke_skipped_nodes == {}

    gpu_spec = ReservationSpec(
        zone="us-central1-a",
        machine_type="g2-standard-8",
        min_cpu_platform="Intel Cascade Lake",
        guest_accelerators=(AcceleratorSpec("nvidia-l4", 1),),
        local_ssds=(
            LocalSsdSpec("NVME", 375),
            LocalSsdSpec("NVME", 375),
            LocalSsdSpec("NVME", 375),
            LocalSsdSpec("SCSI", 375),
        ),
    )
    assert result.usage[gpu_spec].count_by_project == {"301": 1}

    c3_spec = ReservationSpec(
        zone="europe-west1-b",
        machine_type="c3-standard-8",
        min_cpu_platform="",
    )
    assert result.usage[c3_spec].count_by_project == {"302": 1}


def test_parse_gke_warns_only_for_otherwise_eligible_pools_missing_reservation_affinity(
    base_config: Config,) -> None:
    import io
    import json

    from reservation_manager.logging_utils import configure_logging

    buf = io.StringIO()
    configure_logging("DEBUG", stream=buf)

    cfg = base_config.with_overrides({
        "gke": {
            "project_include": [r"^gke-prod-"],
            "included_zones": [r"^us-central1-a$"],
            "excluded_machine_types": ["c3-*"],
        }
    })

    # 1. SHOULD WARN: reservationAffinity omitted entirely.
    np_unset = make_node_pool_asset(
        name="nap-custom-unset",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="n2-standard-4",
        compute_class="custom-api",
        reservation_affinity_type=None,
    )
    node_unset = make_k8s_node_asset(
        name="gk3-autopilot-prod-nap-custom-unset-1",
        project_number="401",
        project_id="gke-prod-1",
        node_pool_name="nap-custom-unset",
        zone="us-central1-a",
        compute_class="custom-api",
    )

    # 2. SHOULD WARN: consumeReservationType="UNSPECIFIED".
    np_unspec = make_node_pool_asset(
        name="nap-custom-unspec",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="n2-standard-8",
        compute_class="custom-batch",
        reservation_affinity_type="UNSPECIFIED",
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 3. SHOULD WARN: consumeReservationType="NO_RESERVATION".
    np_no_res = make_node_pool_asset(
        name="nap-custom-no-res",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="n2d-standard-4",
        compute_class="default",  # custom class named 'default' is NOT built-in
        reservation_affinity_type="NO_RESERVATION",
    )
    node_no_res = make_k8s_node_asset(
        name="gk3-autopilot-prod-nap-custom-no-res-1",
        project_number="401",
        project_id="gke-prod-1",
        node_pool_name="nap-custom-no-res",
        zone="us-central1-a",
        compute_class="default",
    )

    # 4. NO WARNING: SPECIFIC_RESERVATION -> skipped at DEBUG.
    np_specific = make_node_pool_asset(
        name="nap-custom-specific",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="n2-standard-4",
        compute_class="custom-reserved",
        reservation_affinity_type="SPECIFIC_RESERVATION",
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 5. NO WARNING: Built-in Autopilot compute classes (Balanced, general-purpose, missing).
    np_builtin_balanced = make_node_pool_asset(
        name="nap-builtin-balanced",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="Balanced",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )
    np_builtin_missing = make_node_pool_asset(
        name="nap-builtin-none",
        project_number="401",
        project_id="gke-prod-1",
        compute_class=None,
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 6. NO WARNING: GKE Standard node pool (not Autopilot).
    np_standard = make_node_pool_asset(
        name="default-pool",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-std",
        reservation_affinity_type=None,
        autopilot_enabled=False,
        locations=["us-central1-a"],
    )

    # 7. NO WARNING: Non-RUNNING node pool (PROVISIONING).
    np_provisioning = make_node_pool_asset(
        name="nap-custom-provisioning",
        project_number="401",
        project_id="gke-prod-1",
        status="PROVISIONING",
        compute_class="custom-api",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 8. NO WARNING: Spot, Preemptible, Flex-Start, Queued Provisioning.
    np_spot = make_node_pool_asset(
        name="nap-custom-spot",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-spot",
        spot=True,
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )
    np_flex = make_node_pool_asset(
        name="nap-custom-flex",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-flex",
        flex_start=True,
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )
    np_queued = make_node_pool_asset(
        name="nap-custom-queued",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-queued",
        queued_provisioning=True,
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 9. NO WARNING: Sole-tenant node pool.
    np_sole = make_node_pool_asset(
        name="nap-custom-sole",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-sole",
        sole_tenant_affinities=[{
            "key": "env",
            "values": ["prod"]
        }],
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 10. NO WARNING: TPU / excluded machine types.
    np_tpu = make_node_pool_asset(
        name="nap-custom-tpu",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="ct5lp-hightpu-4t",
        compute_class="custom-tpu",
        tpu_topology="2x4",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )
    np_excluded_mt = make_node_pool_asset(
        name="nap-custom-c3",
        project_number="401",
        project_id="gke-prod-1",
        machine_type="c3-standard-4",
        compute_class="custom-c3",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )

    # 11. NO WARNING: Excluded project or excluded zone.
    np_excluded_proj = make_node_pool_asset(
        name="nap-custom-dev",
        project_number="402",
        project_id="gke-dev-1",
        compute_class="custom-api",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-a"],
    )
    np_excluded_zone = make_node_pool_asset(
        name="nap-custom-zone-b",
        project_number="401",
        project_id="gke-prod-1",
        compute_class="custom-api",
        reservation_affinity_type=None,
        autopilot_enabled=True,
        locations=["us-central1-b"],
    )

    result = parse_gke_assets(
        [
            np_unset,
            np_unspec,
            np_no_res,
            np_specific,
            np_builtin_balanced,
            np_builtin_missing,
            np_standard,
            np_provisioning,
            np_spot,
            np_flex,
            np_queued,
            np_sole,
            np_tpu,
            np_excluded_mt,
            np_excluded_proj,
            np_excluded_zone,
        ],
        [node_unset, node_no_res],
        cfg,
    )

    assert result.gke_node_pools_scanned == 16
    assert result.gke_node_pools_eligible == 0
    assert result.gke_node_pools_missing_reservation_affinity == 3
    assert result.gke_nodes_eligible == 0
    assert result.gke_skipped_node_pools == {
        "reservation_affinity_not_set": 2,
        "reservation_affinity_no_reservation": 1,
        "reservation_affinity_excluded": 1,
        "not_custom_compute_class": 2,
        "not_autopilot": 1,
        "not_running": 1,
        "spot_or_preemptible": 3,
        "sole_tenant": 1,
        "unsupported_machine_type": 2,
        "project_not_included": 1,
        "zone_excluded": 1,
    }
    assert result.gke_skipped_nodes == {
        "reservation_affinity_not_set": 1,
        "reservation_affinity_no_reservation": 1,
    }

    events = [
        json.loads(line)
        for line in buf.getvalue().splitlines()
        if line.strip()
    ]
    warnings = {
        e["node_pool_name"]: e
        for e in events
        if e.get("event") == "gke_node_pool_missing_reservation_affinity"
    }
    assert set(warnings.keys()) == {
        "nap-custom-unset",
        "nap-custom-unspec",
        "nap-custom-no-res",
    }
    assert warnings["nap-custom-unset"]["severity"] == "WARNING"
    assert warnings["nap-custom-unset"]["consume_reservation_type"] == "UNSET"
    assert warnings["nap-custom-unset"]["running_nodes"] == 1
    assert warnings["nap-custom-unset"]["zones"] == ["us-central1-a"]
    assert warnings["nap-custom-unset"]["compute_class"] == "custom-api"

    assert warnings["nap-custom-unspec"]["severity"] == "WARNING"
    assert warnings["nap-custom-unspec"][
        "consume_reservation_type"] == "UNSPECIFIED"
    assert warnings["nap-custom-unspec"]["running_nodes"] == 0
    assert warnings["nap-custom-unspec"]["zones"] == ["us-central1-a"]

    assert warnings["nap-custom-no-res"]["severity"] == "WARNING"
    assert warnings["nap-custom-no-res"][
        "consume_reservation_type"] == "NO_RESERVATION"
    assert warnings["nap-custom-no-res"]["running_nodes"] == 1
    assert warnings["nap-custom-no-res"]["compute_class"] == "default"


def test_parse_gke_node_running_states_and_orphan_handling(
    base_config: Config,) -> None:
    cfg = base_config.with_overrides({"gke": {}})

    np = make_node_pool_asset(
        name="nap-custom-1",
        project_number="501",
        project_id="gke-prod-1",
        machine_type="n2-standard-4",
        compute_class="custom-web",
        reservation_affinity_type="ANY_RESERVATION",
    )
    nodes = [
        # Eligible: Ready=True
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-ready",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone="us-central1-a",
            ready_status="True",
        ),
        # Eligible: phase=Running without Ready condition (zonal fallback via providerID)
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-phase",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone=None,
            provider_id=
            "gce://gke-prod-1/us-central1-a/gk3-autopilot-prod-nap-custom-1-phase",
            ready_status=None,
            phase="Running",
        ),
        # Skipped: Ready=False
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-notready",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone="us-central1-a",
            ready_status="False",
        ),
        # Skipped: deletionTimestamp set (terminating)
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-deleting",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone="us-central1-a",
            ready_status="True",
            deletion_timestamp="2026-01-01T00:00:00Z",
        ),
        # Skipped: status.phase=Pending
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-pending",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone="us-central1-a",
            ready_status="True",
            phase="Pending",
        ),
        # Skipped: missing Ready condition and missing phase
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-1-nostatus",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-1",
            zone="us-central1-a",
            ready_status=None,
            phase=None,
        ),
        # Skipped: missing gke-nodepool label
        make_k8s_node_asset(
            name="gk3-autopilot-prod-no-pool-label",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name=None,
            zone="us-central1-a",
        ),
        # Skipped: orphan custom ComputeClass Autopilot node with no NodePool asset
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-orphan-1",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-orphan",
            zone="us-central1-a",
            compute_class="custom-orphan",
        ),
        # Skipped: orphan built-in Autopilot node with no NodePool asset
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-builtin-1",
            project_number="501",
            project_id="gke-prod-1",
            node_pool_name="nap-builtin",
            zone="us-central1-a",
            compute_class="Balanced",
        ),
    ]

    result = parse_gke_assets([np], nodes, cfg)
    assert result.gke_nodes_scanned == 9
    assert result.gke_nodes_eligible == 2
    assert result.gke_skipped_nodes == {
        "not_running": 4,
        "missing_node_pool_label": 1,
        "node_pool_not_found": 1,
        "not_custom_compute_class": 1,
    }
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    assert result.usage[spec].count_by_project == {"501": 2}


def test_parse_inventory_keeps_gce_and_gke_filters_separate_and_resolves_numeric_asset_names(
    base_config: Config,) -> None:
    cfg = base_config.with_overrides({
        "project_include": [r"^gce-prod-"],
        "included_zones": [r"^us-east1-"],
        "excluded_machine_types": ["n2-*"],
        "gke": {
            "project_include": [r"^gke-prod-"],
            "project_exclude": [r"-sandbox$"],
            "included_zones": [r"^us-central1-"],
            "excluded_zones": [r"-c$"],
            "excluded_machine_types": ["e2-*"],
        },
    })

    assets = [
        # Eligible GCE VM (matches GCE filters even though excluded by GKE filters).
        make_instance_asset(
            name="vm-gce-ok",
            project_number="601",
            project_id="gce-prod-1",
            zone="us-east1-b",
            machine_type="e2-standard-4",
        ),
        # Excluded GCE VM (in GKE project/zone).
        make_instance_asset(
            name="vm-in-gke-proj",
            project_number="602",
            project_id="gke-prod-1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        # Eligible GKE Autopilot pool + nodes with numeric project number in CAI asset.name
        # (resolved to human-readable 'gke-prod-1' via k8s.io/Node spec.providerID!).
        make_node_pool_asset(
            name="nap-n2-pool",
            project_number="602",
            project_id="602",
            asset_project="602",
            include_self_link=False,
            machine_type="n2-standard-4",
            compute_class="custom-svc",
            reservation_affinity_type="ANY_RESERVATION",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-n2-pool-a",
            project_number="602",
            project_id="gke-prod-1",
            asset_project="602",
            node_pool_name="nap-n2-pool",
            zone="us-central1-a",
            compute_class="custom-svc",
        ),
        # Excluded by gke.excluded_zones (-c$).
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-n2-pool-c",
            project_number="602",
            project_id="gke-prod-1",
            asset_project="602",
            node_pool_name="nap-n2-pool",
            zone="us-central1-c",
            compute_class="custom-svc",
        ),
        # Excluded by gke.project_exclude (-sandbox$).
        make_node_pool_asset(
            name="nap-sandbox",
            project_number="603",
            project_id="gke-prod-sandbox",
            machine_type="n2-standard-4",
            compute_class="custom-svc",
            reservation_affinity_type="ANY_RESERVATION",
            autopilot_enabled=True,
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-sandbox-1",
            project_number="603",
            project_id="gke-prod-sandbox",
            node_pool_name="nap-sandbox",
            zone="us-central1-a",
            compute_class="custom-svc",
        ),
    ]

    result = parse_inventory_assets(assets, cfg)
    assert result.instances_scanned == 2
    assert result.instances_eligible == 1
    assert result.skipped_instances == {"project_not_included": 1}
    assert result.gke_node_pools_scanned == 2
    assert result.gke_node_pools_eligible == 1
    assert result.gke_skipped_node_pools == {"project_excluded": 1}
    assert result.gke_nodes_scanned == 3
    assert result.gke_nodes_eligible == 1
    assert result.gke_skipped_nodes == {
        "zone_excluded": 1,
        "project_excluded": 1,
    }

    gce_spec = ReservationSpec(zone="us-east1-b", machine_type="e2-standard-4")
    gke_spec = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-4")
    assert result.usage[gce_spec].count_by_project == {"601": 1}
    assert result.usage[gke_spec].count_by_project == {"602": 1}


def test_parse_inventory_prevents_double_counting_gke_standard_and_visible_vms(
    base_config: Config,) -> None:
    cfg = base_config.with_overrides({"gke": {}})

    assets = [
        # GKE Standard node appears in BOTH compute.googleapis.com/Instance and k8s.io/Node:
        # must be counted ONCE (via Instance) and skipped as not_autopilot in GKE.
        make_instance_asset(
            name="gke-std-cluster-default-pool-001",
            project_number="701",
            project_id="prod-gke",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_node_pool_asset(
            name="default-pool",
            project_number="701",
            project_id="prod-gke",
            cluster_name="std-cluster",
            machine_type="n2-standard-4",
            compute_class="custom-std",
            autopilot_enabled=False,
            reservation_affinity_type="ANY_RESERVATION",
        ),
        make_k8s_node_asset(
            name="gke-std-cluster-default-pool-001",
            project_number="701",
            project_id="prod-gke",
            cluster_name="std-cluster",
            node_pool_name="default-pool",
            zone="us-central1-a",
            compute_class="custom-std",
        ),
        # Even if a gk3- VM somehow also appeared in compute.googleapis.com/Instance,
        # deduplication prevents double-counting it.
        make_instance_asset(
            name="gk3-ap-cluster-nap-dup-001",
            project_number="701",
            project_id="prod-gke",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        ),
        make_node_pool_asset(
            name="nap-dup",
            project_number="701",
            project_id="prod-gke",
            cluster_name="ap-cluster",
            machine_type="n2-standard-4",
            compute_class="custom-ap",
            reservation_affinity_type="ANY_RESERVATION",
        ),
        make_k8s_node_asset(
            name="gk3-ap-cluster-nap-dup-001",
            project_number="701",
            project_id="prod-gke",
            cluster_name="ap-cluster",
            node_pool_name="nap-dup",
            zone="us-central1-a",
            compute_class="custom-ap",
        ),
    ]

    result = parse_inventory_assets(assets, cfg)
    assert result.instances_eligible == 2
    assert result.gke_nodes_eligible == 0
    assert result.gke_skipped_nodes == {
        "not_autopilot": 1,
        "already_counted_as_instance": 1,
    }
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    assert result.usage[spec].count_by_project == {"701": 2}


def test_parse_gke_node_pool_reconciling_and_running_with_error_statuses(
    base_config: Config,) -> None:
    cfg = base_config.with_overrides({"gke": {}})

    # 1. RECONCILING pool (e.g., node auto-upgrade/repair): Ready=True nodes count,
    # while unready/terminating nodes are still filtered by _is_k8s_node_running.
    np_reconciling = make_node_pool_asset(
        name="nap-custom-reconciling",
        project_number="801",
        project_id="gke-prod-1",
        status="RECONCILING",
        machine_type="n2-standard-4",
        compute_class="custom-api",
        reservation_affinity_type="ANY_RESERVATION",
    )
    # 2. RUNNING_WITH_ERROR pool: partially usable, Ready=True nodes still count.
    np_running_err = make_node_pool_asset(
        name="nap-custom-rwe",
        project_number="801",
        project_id="gke-prod-1",
        status="RUNNING_WITH_ERROR",
        machine_type="n2-standard-8",
        compute_class="custom-batch",
        reservation_affinity_type="ANY_RESERVATION_THEN_FAIL",
    )
    # 3. PROVISIONING / STOPPING / ERROR pools must still be skipped along with their nodes.
    np_provisioning = make_node_pool_asset(
        name="nap-custom-provisioning",
        project_number="801",
        project_id="gke-prod-1",
        status="PROVISIONING",
        machine_type="n2-standard-4",
        compute_class="custom-api",
        reservation_affinity_type="ANY_RESERVATION",
    )

    nodes = [
        # RECONCILING: 2 Ready=True nodes + 1 Ready=False + 1 terminating (deletionTimestamp)
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-reconciling-1",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-reconciling",
            zone="us-central1-a",
            compute_class="custom-api",
            instance_type="n2-standard-4",
            ready_status="True",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-reconciling-2",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-reconciling",
            zone="us-central1-a",
            compute_class="custom-api",
            instance_type="n2-standard-4",
            ready_status="True",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-reconciling-notready",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-reconciling",
            zone="us-central1-a",
            compute_class="custom-api",
            instance_type="n2-standard-4",
            ready_status="False",
        ),
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-reconciling-deleting",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-reconciling",
            zone="us-central1-a",
            compute_class="custom-api",
            instance_type="n2-standard-4",
            ready_status="True",
            deletion_timestamp="2026-01-01T00:00:00Z",
        ),
        # RUNNING_WITH_ERROR: 1 Ready=True node
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-rwe-1",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-rwe",
            zone="us-central1-b",
            compute_class="custom-batch",
            instance_type="n2-standard-8",
            ready_status="True",
        ),
        # PROVISIONING: 1 Ready=True node (skipped because pool is PROVISIONING)
        make_k8s_node_asset(
            name="gk3-autopilot-prod-nap-custom-provisioning-1",
            project_number="801",
            project_id="gke-prod-1",
            node_pool_name="nap-custom-provisioning",
            zone="us-central1-a",
            compute_class="custom-api",
            instance_type="n2-standard-4",
            ready_status="True",
        ),
    ]

    result = parse_gke_assets(
        [np_reconciling, np_running_err, np_provisioning],
        nodes,
        cfg,
    )

    assert result.gke_node_pools_scanned == 3
    assert result.gke_node_pools_eligible == 2
    assert result.gke_skipped_node_pools == {"not_running": 1}
    assert result.gke_nodes_scanned == 6
    assert result.gke_nodes_eligible == 3
    assert result.gke_skipped_nodes == {
        "not_running": 2,
        "node_pool_not_running": 1,
    }
    spec_reconciling = ReservationSpec(zone="us-central1-a",
                                       machine_type="n2-standard-4")
    spec_rwe = ReservationSpec(zone="us-central1-b",
                               machine_type="n2-standard-8")
    assert set(result.usage.keys()) == {spec_reconciling, spec_rwe}
    assert result.usage[spec_reconciling].count_by_project == {"801": 2}
    assert result.usage[spec_rwe].count_by_project == {"801": 1}
