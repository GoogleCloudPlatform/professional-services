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
from reservation_manager.inventory import AssetInventoryClient, parse_instance_assets
from reservation_manager.models import AcceleratorSpec, LocalSsdSpec, ReservationSpec
from tests.conftest import FakeAsset, FakeAssetResource, make_instance_asset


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
