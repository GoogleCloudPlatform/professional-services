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
"""Cloud Asset Inventory client and Compute Engine instance parser."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from google.api_core.client_options import ClientOptions
from google.cloud import asset_v1
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

from reservation_manager.config import Config
from reservation_manager.logging_utils import log_event
from reservation_manager.models import (
    AcceleratorSpec,
    InventoryResult,
    LocalSsdSpec,
    ReservationSpec,
    UsageDemand,
)

logger = logging.getLogger(__name__)

INSTANCE_ASSET_TYPE = "compute.googleapis.com/Instance"
_PROJECT_PATH_RE = re.compile(r"/projects/([^/]+)/")

# Machine types that Compute Engine does not support for standard on-demand reservations.
_NON_RESERVABLE_EXACT_TYPES = frozenset({
    "f1-micro",
    "g1-small",
})

_NON_RESERVABLE_PREFIXES = (
    "a4x-",
    "a4-",
    "a3-ultra",
    "tpu",
)


def _short_resource_name(url_or_name: str) -> str:
    """Extract the final path segment from a GCP resource URL or return as-is."""
    if not url_or_name:
        return ""
    return url_or_name.rstrip("/").rsplit("/", 1)[-1]


def _to_plain_dict(resource_data: Any) -> dict[str, Any]:
    """Convert protobuf Struct, MapComposite, or dict into a plain Python dict."""
    if resource_data is None:
        return {}
    if isinstance(resource_data, dict):
        return resource_data
    if isinstance(resource_data, Struct):
        return MessageToDict(resource_data)
    pb = getattr(resource_data, "_pb", None)
    if isinstance(pb, Struct):
        return MessageToDict(pb)
    if isinstance(resource_data, Mapping):
        return {k: _convert_value(v) for k, v in resource_data.items()}
    return dict(resource_data)


def _convert_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _convert_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_convert_value(v) for v in value]
    # proto-plus RepeatedComposite is iterable but not list/tuple/str/bytes
    if hasattr(value, "__iter__") and not isinstance(value, (str, bytes)):
        return [_convert_value(v) for v in value]
    return value


def _extract_project_number(ancestors: Iterable[str] | None) -> str | None:
    """Extract numeric project ID from CAI asset ancestors (e.g. 'projects/123456')."""
    if not ancestors:
        return None
    for ancestor in ancestors:
        if isinstance(ancestor, str) and ancestor.startswith("projects/"):
            number = ancestor.split("/", 1)[1].strip()
            if number:
                return number
    return None


def _extract_project_id(
    asset: Any,
    data: Mapping[str, Any],
    fallback_project_number: str | None,
) -> str | None:
    """Extract project ID from CAI asset name or Compute URLs, falling back to project number."""
    candidates = (
        getattr(asset, "name", None),
        data.get("selfLink"),
        data.get("zone"),
        data.get("machineType"),
    )
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        match = _PROJECT_PATH_RE.search(candidate)
        if match:
            return match.group(1)
    return fallback_project_number


def _is_non_reservable_machine_type(
    machine_type: str,
    guest_accelerators: tuple[AcceleratorSpec, ...],
    extra_excluded: frozenset[str],
) -> bool:
    mt_lower = machine_type.lower()
    if mt_lower in _NON_RESERVABLE_EXACT_TYPES:
        return True
    if any(mt_lower.startswith(prefix) for prefix in _NON_RESERVABLE_PREFIXES):
        return True
    # GCP restriction: A3 High VMs with fewer than 8 GPUs cannot be reserved.
    if mt_lower.startswith("a3-highgpu-"):
        total_gpus = sum(acc.accelerator_count for acc in guest_accelerators)
        if total_gpus < 8:
            return True
    for excluded in extra_excluded:
        ex_lower = excluded.lower()
        if ex_lower.endswith("*"):
            if mt_lower.startswith(ex_lower[:-1]):
                return True
        elif mt_lower == ex_lower:
            return True
    return False


def _extract_accelerators(
        data: Mapping[str, Any]) -> tuple[AcceleratorSpec, ...]:
    raw_accelerators = data.get("guestAccelerators") or []
    result: list[AcceleratorSpec] = []
    for item in raw_accelerators:
        if not isinstance(item, Mapping):
            continue
        acc_type = _short_resource_name(str(item.get("acceleratorType") or ""))
        count = int(item.get("acceleratorCount") or 0)
        if acc_type and count > 0:
            result.append(
                AcceleratorSpec(accelerator_type=acc_type,
                                accelerator_count=count))
    return tuple(sorted(result))


def _extract_local_ssds(data: Mapping[str, Any]) -> tuple[LocalSsdSpec, ...]:
    raw_disks = data.get("disks") or []
    result: list[LocalSsdSpec] = []
    for disk in raw_disks:
        if not isinstance(disk, Mapping):
            continue
        if str(disk.get("type") or "").upper() != "SCRATCH":
            continue
        interface = str(disk.get("interface") or "SCSI").upper()
        disk_size_gb = int(disk.get("diskSizeGb") or 375)
        result.append(
            LocalSsdSpec(interface=interface, disk_size_gb=disk_size_gb))
    return tuple(sorted(result))


_ELIGIBLE_RESERVATION_AFFINITY_TYPES = frozenset({
    "",
    "ANY_RESERVATION",
    "ANY_ALLOCATION",
    "UNSPECIFIED",
    "UNDEFINED_CONSUME_RESERVATION_TYPE",
})


def _skip_instance(
    skipped: Counter[str],
    reason: str,
    *,
    instance_name: str,
    project_id: str | None,
    project_number: str | None,
    zone: str,
    machine_type: str,
    detail: str,
    **extra: Any,
) -> None:
    skipped[reason] += 1
    log_event(
        logger,
        logging.DEBUG,
        "instance_skipped",
        f"Skipped instance '{instance_name}' ({reason}): {detail}",
        skip_reason=reason,
        instance_name=instance_name,
        project_id=project_id,
        project_number=project_number,
        zone=zone,
        machine_type=machine_type,
        **extra,
    )


def parse_instance_assets(assets: Iterable[Any],
                          config: Config) -> InventoryResult:
    """Filter CAI Compute Engine instance assets and aggregate eligible usage."""
    instances_scanned = 0
    instances_eligible = 0
    skipped: Counter[str] = Counter()
    counts: dict[ReservationSpec,
                 dict[str, int]] = defaultdict(lambda: defaultdict(int))

    project_include_res = [re.compile(p) for p in config.project_include]
    project_exclude_res = [re.compile(p) for p in config.project_exclude]
    zone_include_res = [re.compile(p) for p in config.included_zones]
    zone_exclude_res = [re.compile(p) for p in config.excluded_zones]

    for asset in assets:
        instances_scanned += 1
        resource = getattr(asset, "resource", None)
        data = _to_plain_dict(getattr(resource, "data", None))

        instance_name = str(
            data.get("name") or
            _short_resource_name(str(getattr(asset, "name", "") or "")))
        project_number = _extract_project_number(
            getattr(asset, "ancestors", None))
        project_id = _extract_project_id(asset, data, project_number)
        zone = _short_resource_name(str(data.get("zone") or ""))
        machine_type = _short_resource_name(str(data.get("machineType") or ""))

        # Apply project inclusion filters first (defaults to ['.*']), then exclusion filters.
        if project_id is not None:
            if not any(
                    pattern.search(project_id)
                    for pattern in project_include_res):
                _skip_instance(
                    skipped,
                    "project_not_included",
                    instance_name=instance_name,
                    project_id=project_id,
                    project_number=project_number,
                    zone=zone,
                    machine_type=machine_type,
                    detail=
                    f"project_id '{project_id}' did not match project_include",
                    project_include=list(config.project_include),
                )
                continue
            if any(
                    pattern.search(project_id)
                    for pattern in project_exclude_res):
                _skip_instance(
                    skipped,
                    "project_excluded",
                    instance_name=instance_name,
                    project_id=project_id,
                    project_number=project_number,
                    zone=zone,
                    machine_type=machine_type,
                    detail=f"project_id '{project_id}' matched project_exclude",
                    project_exclude=list(config.project_exclude),
                )
                continue

        status = str(data.get("status") or "").upper()
        if status != "RUNNING":
            _skip_instance(
                skipped,
                "not_running",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=f"instance status is '{status}' (must be RUNNING)",
                status=status,
            )
            continue

        scheduling = data.get("scheduling") or {}
        if isinstance(scheduling, Mapping):
            provisioning_model = str(scheduling.get("provisioningModel") or
                                     "").upper()
            preemptible = bool(scheduling.get("preemptible"))
            if provisioning_model in {"SPOT", "FLEX_START"} or preemptible:
                _skip_instance(
                    skipped,
                    "spot_or_preemptible",
                    instance_name=instance_name,
                    project_id=project_id,
                    project_number=project_number,
                    zone=zone,
                    machine_type=machine_type,
                    detail=
                    (f"provisioningModel='{provisioning_model}', preemptible={preemptible}"
                    ),
                    provisioning_model=provisioning_model,
                    preemptible=preemptible,
                )
                continue
            if scheduling.get("nodeAffinities"):
                _skip_instance(
                    skipped,
                    "sole_tenant",
                    instance_name=instance_name,
                    project_id=project_id,
                    project_number=project_number,
                    zone=zone,
                    machine_type=machine_type,
                    detail="instance has sole-tenant nodeAffinities configured",
                )
                continue

        reservation_affinity = data.get("reservationAffinity") or {}
        if isinstance(reservation_affinity, Mapping):
            consume_type = str(
                reservation_affinity.get("consumeReservationType") or
                "").upper()
            if consume_type not in _ELIGIBLE_RESERVATION_AFFINITY_TYPES:
                _skip_instance(
                    skipped,
                    "reservation_affinity_excluded",
                    instance_name=instance_name,
                    project_id=project_id,
                    project_number=project_number,
                    zone=zone,
                    machine_type=machine_type,
                    detail=
                    (f"reservationAffinity.consumeReservationType is '{consume_type}' "
                     f"(only ANY_RESERVATION/ANY_ALLOCATION/UNSPECIFIED are eligible)"
                    ),
                    consume_reservation_type=consume_type,
                    reservation_affinity=dict(reservation_affinity),
                )
                continue

        if not zone or not machine_type:
            _skip_instance(
                skipped,
                "missing_zone_or_machine_type",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=
                "missing zone or machineType field in CAI resource payload",
            )
            continue

        # Apply zone inclusion filters first (defaults to ['.*']), then exclusion filters.
        if not any(pattern.search(zone) for pattern in zone_include_res):
            _skip_instance(
                skipped,
                "zone_excluded",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=f"zone '{zone}' did not match included_zones",
                included_zones=list(config.included_zones),
            )
            continue
        if any(pattern.search(zone) for pattern in zone_exclude_res):
            _skip_instance(
                skipped,
                "zone_excluded",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=f"zone '{zone}' matched excluded_zones",
                excluded_zones=list(config.excluded_zones),
            )
            continue

        accelerators = _extract_accelerators(data)
        if _is_non_reservable_machine_type(machine_type, accelerators,
                                           config.excluded_machine_types):
            _skip_instance(
                skipped,
                "unsupported_machine_type",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=
                f"machine_type '{machine_type}' is not eligible for standard reservations",
            )
            continue

        if not project_number:
            _skip_instance(
                skipped,
                "missing_project_number",
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                zone=zone,
                machine_type=machine_type,
                detail=
                "could not extract numeric project number from CAI asset ancestors",
            )
            continue

        # Only explicit minCpuPlatform is part of Compute Engine reservation matching.
        min_cpu_platform = str(data.get("minCpuPlatform") or "").strip()
        local_ssds = _extract_local_ssds(data)

        spec = ReservationSpec(
            zone=zone,
            machine_type=machine_type,
            min_cpu_platform=min_cpu_platform,
            guest_accelerators=accelerators,
            local_ssds=local_ssds,
        )
        counts[spec][project_number] += 1
        instances_eligible += 1
        log_event(
            logger,
            logging.DEBUG,
            "instance_eligible",
            f"Counted eligible instance '{instance_name}' ({machine_type} in {zone})",
            instance_name=instance_name,
            project_id=project_id,
            project_number=project_number,
            zone=zone,
            machine_type=machine_type,
            min_cpu_platform=min_cpu_platform,
            spec_fingerprint=spec.fingerprint(),
        )

    usage = {
        spec: UsageDemand(spec=spec, count_by_project=dict(proj_counts))
        for spec, proj_counts in counts.items()
    }
    return InventoryResult(
        usage=usage,
        instances_scanned=instances_scanned,
        instances_eligible=instances_eligible,
        skipped_instances=dict(skipped),
    )


class AssetInventoryClient:
    """Fetches running Compute Engine instance usage from Cloud Asset Inventory."""

    def __init__(
        self,
        client: asset_v1.AssetServiceClient | None = None,
        *,
        quota_project_id: str | None = None,
    ) -> None:
        self._injected_client = client
        self._quota_project_id = quota_project_id

    def _resolve_client(
            self, config: Config) -> tuple[asset_v1.AssetServiceClient, str]:
        quota_project = self._quota_project_id or config.central_project_id
        if self._injected_client is not None:
            return self._injected_client, quota_project
        client = asset_v1.AssetServiceClient(client_options=ClientOptions(
            quota_project_id=quota_project))
        return client, quota_project

    def fetch_running_usage(self, config: Config) -> InventoryResult:
        """Query CAI for Compute Engine instances under config.cai_parent."""
        client, quota_project = self._resolve_client(config)
        log_event(
            logger,
            logging.INFO,
            "cai_fetch_start",
            f"Fetching Compute Engine instances from Cloud Asset Inventory for {config.cai_parent}",
            cai_parent=config.cai_parent,
            quota_project_id=quota_project,
        )
        request = asset_v1.ListAssetsRequest(
            parent=config.cai_parent,
            asset_types=[INSTANCE_ASSET_TYPE],
            content_type=asset_v1.ContentType.RESOURCE,
            page_size=1000,
        )
        pager = client.list_assets(request=request)
        result = parse_instance_assets(pager, config)
        log_event(
            logger,
            logging.INFO,
            "cai_fetch_complete",
            f"Scanned {result.instances_scanned} instances; "
            f"{result.instances_eligible} eligible across {len(result.usage)} "
            f"unique SKU/zone groups",
            cai_parent=config.cai_parent,
            quota_project_id=quota_project,
            instances_scanned=result.instances_scanned,
            instances_eligible=result.instances_eligible,
            unique_specs=len(result.usage),
            skipped_instances=result.skipped_instances,
        )
        return result
