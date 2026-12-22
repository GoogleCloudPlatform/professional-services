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
"""Cloud Asset Inventory client and Compute Engine / GKE Autopilot parsers."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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
NODE_POOL_ASSET_TYPE = "container.googleapis.com/NodePool"
K8S_NODE_ASSET_TYPE = "k8s.io/Node"

_PROJECT_PATH_RE = re.compile(r"/projects/([^/]+)/")
_GKE_CLUSTER_PATH_RE = re.compile(
    r"/projects/([^/]+)/(?:locations|zones)/([^/]+)/clusters/([^/]+)(?:/|$)")
_GKE_NODE_POOL_NAME_RE = re.compile(r"/nodePools/([^/]+)(?:/|$)")
_GCE_PROVIDER_ID_RE = re.compile(r"^gce://([^/]+)/([^/]+)/([^/]+)$")
_ZONE_SUFFIX_RE = re.compile(r"[0-9]-[a-z][a-z0-9]*$")

_GKE_COMPUTE_CLASS_LABEL = "cloud.google.com/compute-class"
_GKE_NODE_POOL_LABEL = "cloud.google.com/gke-nodepool"
_GKE_PROVISIONING_LABEL = "cloud.google.com/gke-provisioning"
_GKE_SPOT_LABEL = "cloud.google.com/gke-spot"

_GKE_ZONE_LABELS = (
    "topology.kubernetes.io/zone",
    "failure-domain.beta.kubernetes.io/zone",
    "topology.gke.io/zone",
)
_GKE_INSTANCE_TYPE_LABELS = (
    "node.kubernetes.io/instance-type",
    "beta.kubernetes.io/instance-type",
)

# Built-in GKE Autopilot compute classes (not custom ComputeClasses).
_BUILTIN_GKE_COMPUTE_CLASSES = frozenset({
    "autopilot",
    "autopilot-spot",
    "general-purpose",
    "balanced",
    "scale-out",
    "performance",
    "accelerator",
})

# GKE TPU machine type prefixes that cannot use standard GCE reservations.
_GKE_TPU_MACHINE_PREFIXES = (
    "ct4p-",
    "ct5l-",
    "ct5p-",
    "ct6e-",
    "v5e-",
    "v5p-",
)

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


def _prefer_project_id(*candidates: str | None) -> str | None:
    """Return the first non-numeric GCP project ID, falling back to any non-empty candidate."""
    fallback: str | None = None
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        cleaned = candidate.strip()
        if not cleaned:
            continue
        if not cleaned.isdigit():
            return cleaned
        if fallback is None:
            fallback = cleaned
    return fallback


def _extract_project_id_from_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    match = _PROJECT_PATH_RE.search(value)
    return match.group(1) if match else None


def _extract_project_id(
    asset: Any,
    data: Mapping[str, Any],
    fallback_project_number: str | None,
) -> str | None:
    """Extract project ID from CAI asset name or Compute URLs, falling back to project number."""
    extracted = [
        _extract_project_id_from_path(candidate) for candidate in (
            getattr(asset, "name", None),
            data.get("selfLink"),
            data.get("zone"),
            data.get("machineType"),
        )
    ]
    return _prefer_project_id(*extracted, fallback_project_number)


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

# GKE Autopilot custom Compute Class node pools must explicitly set an ANY
# reservation affinity type to consume auto-matched Compute Engine reservations.
_ELIGIBLE_GKE_RESERVATION_AFFINITY_TYPES = frozenset({
    "ANY_RESERVATION",
    "ANY_RESERVATION_THEN_FAIL",
    "ANY_ALLOCATION",
})

_UNSET_GKE_RESERVATION_AFFINITY_TYPES = frozenset({
    "",
    "UNSPECIFIED",
    "UNDEFINED_CONSUME_RESERVATION_TYPE",
})

# GKE NodePool statuses where existing Ready k8s.io/Nodes continue serving
# workloads and consuming reservations (e.g., upgrades/repairs or partial errors).
_ELIGIBLE_GKE_NODE_POOL_STATUSES = frozenset({
    "RUNNING",
    "RECONCILING",
    "RUNNING_WITH_ERROR",
})


@dataclass(frozen=True)
class _ParsedK8sNode:
    node_name: str
    instance_name: str
    project_id: str | None
    project_number: str
    cluster_location: str
    cluster_name: str
    node_pool_name: str
    zone: str
    compute_class: str
    instance_type: str
    is_gk3: bool


def _extract_label_map(raw: Any) -> dict[str, str]:
    """Extract Kubernetes/GKE labels from either a mapping or key/value list."""
    if isinstance(raw, Mapping):
        return {
            str(k): str(v)
            for k, v in raw.items()
            if k is not None and v is not None
        }
    if isinstance(raw, list):
        labels: dict[str, str] = {}
        for item in raw:
            if isinstance(item, Mapping):
                key = item.get("key")
                val = item.get("value")
                if key is not None and val is not None:
                    labels[str(key)] = str(val)
        return labels
    return {}


def _extract_gke_cluster_coords(
    asset: Any,
    data: Mapping[str, Any],
) -> tuple[str | None, str, str]:
    """Extract (project_id, cluster_location, cluster_name) from a GKE CAI asset."""
    for candidate in (getattr(asset, "name", None), data.get("selfLink")):
        if not isinstance(candidate, str) or not candidate:
            continue
        match = _GKE_CLUSTER_PATH_RE.search(candidate)
        if match:
            return match.group(1), match.group(2), match.group(3)
    return None, "", ""


def _extract_node_pool_name(asset: Any, data: Mapping[str, Any]) -> str:
    name = str(data.get("name") or "").strip()
    if name:
        return name
    for candidate in (getattr(asset, "name", None), data.get("selfLink")):
        if not isinstance(candidate, str) or not candidate:
            continue
        match = _GKE_NODE_POOL_NAME_RE.search(candidate)
        if match:
            return match.group(1)
    return _short_resource_name(str(getattr(asset, "name", "") or ""))


def _parse_gce_provider_id(provider_id: str) -> tuple[str, str, str]:
    """Parse 'gce://<project>/<zone>/<instance>' into (project, zone, instance)."""
    if not provider_id:
        return "", "", ""
    match = _GCE_PROVIDER_ID_RE.match(provider_id.strip())
    if not match:
        return "", "", ""
    return match.group(1), match.group(2), match.group(3)


def _extract_k8s_node_zone(
    asset: Any,
    labels: Mapping[str, str],
    provider_zone: str,
    cluster_location: str,
) -> str:
    """Resolve the Compute Engine zone for a k8s.io/Node asset."""
    for key in _GKE_ZONE_LABELS:
        zone = str(labels.get(key) or "").strip()
        if zone:
            return zone
    if provider_zone:
        return provider_zone
    asset_name = str(getattr(asset, "name", "") or "")
    if cluster_location and ("/zones/" in asset_name or
                             _ZONE_SUFFIX_RE.search(cluster_location)):
        return cluster_location
    return ""


def _is_k8s_node_running(data: Mapping[str, Any]) -> tuple[bool, str]:
    """Determine whether a k8s.io/Node asset represents an active RUNNING node."""
    metadata = data.get("metadata") or {}
    if isinstance(metadata, Mapping) and metadata.get("deletionTimestamp"):
        return False, "node has deletionTimestamp set (terminating)"

    status = data.get("status") or {}
    if not isinstance(status, Mapping):
        return False, "missing status object in k8s.io/Node payload"

    phase = str(status.get("phase") or "").strip()
    if phase and phase.upper() != "RUNNING":
        return False, f"node status.phase is '{phase}' (must be Running)"

    conditions = status.get("conditions") or []
    for cond in conditions:
        if not isinstance(cond, Mapping):
            continue
        if str(cond.get("type") or "").strip() == "Ready":
            cond_status = str(cond.get("status") or "").strip()
            if cond_status.lower() == "true":
                return True, "Ready=True"
            return (
                False,
                f"node Ready condition status is '{cond_status}' (must be True)",
            )

    if phase.upper() == "RUNNING":
        return True, "phase=Running"
    return False, "node does not have Ready=True condition or Running phase"


def _has_gk3_instance_group(node_pool_data: Mapping[str, Any]) -> bool:
    """Return True if any MIG URL in NodePool.instanceGroupUrls uses the Autopilot gk3- prefix."""
    urls = node_pool_data.get("instanceGroupUrls") or []
    for url in urls:
        if isinstance(url,
                      str) and _short_resource_name(url).startswith("gk3-"):
            return True
    return False


def _extract_node_pool_accelerators(
        node_config: Mapping[str, Any]) -> tuple[AcceleratorSpec, ...]:
    raw_accelerators = node_config.get("accelerators") or []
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


def _extract_node_pool_local_ssds(
        node_config: Mapping[str, Any]) -> tuple[LocalSsdSpec, ...]:
    """Extract Compute Engine Local SSD specs from GKE NodePool NodeConfig."""
    result: list[LocalSsdSpec] = []

    scsi_count = max(0, int(node_config.get("localSsdCount") or 0))
    for _ in range(scsi_count):
        result.append(LocalSsdSpec(interface="SCSI", disk_size_gb=375))

    nvme_count = 0
    ephemeral_cfg = (node_config.get("ephemeralStorageLocalSsdConfig") or
                     node_config.get("ephemeralStorageConfig"))
    if isinstance(ephemeral_cfg, Mapping):
        nvme_count += max(0, int(ephemeral_cfg.get("localSsdCount") or 0))
        nvme_count += max(0, int(ephemeral_cfg.get("dataCacheCount") or 0))

    block_cfg = node_config.get("localNvmeSsdBlockConfig")
    if isinstance(block_cfg, Mapping):
        nvme_count += max(0, int(block_cfg.get("localSsdCount") or 0))

    for _ in range(nvme_count):
        result.append(LocalSsdSpec(interface="NVME", disk_size_gb=375))

    return tuple(sorted(result))


def _matches_zone_filters(
    zone: str,
    zone_include_res: list[re.Pattern[str]],
    zone_exclude_res: list[re.Pattern[str]],
) -> bool:
    if not any(pattern.search(zone) for pattern in zone_include_res):
        return False
    return not any(pattern.search(zone) for pattern in zone_exclude_res)


def _skip_gke_node(
    skipped: Counter[str],
    reason: str,
    *,
    node_name: str,
    project_id: str | None,
    project_number: str | None,
    cluster_name: str,
    node_pool_name: str,
    zone: str,
    detail: str,
    **extra: Any,
) -> None:
    skipped[reason] += 1
    log_event(
        logger,
        logging.DEBUG,
        "gke_node_skipped",
        f"Skipped GKE node '{node_name}' ({reason}): {detail}",
        skip_reason=reason,
        node_name=node_name,
        project_id=project_id,
        project_number=project_number,
        cluster_name=cluster_name,
        node_pool_name=node_pool_name,
        zone=zone,
        **extra,
    )


def _skip_gke_node_pool(
    skipped: Counter[str],
    reason: str,
    *,
    node_pool_name: str,
    cluster_name: str,
    cluster_location: str,
    project_id: str | None,
    project_number: str | None,
    compute_class: str,
    machine_type: str,
    detail: str,
    **extra: Any,
) -> None:
    skipped[reason] += 1
    log_event(
        logger,
        logging.DEBUG,
        "gke_node_pool_skipped",
        f"Skipped GKE node pool '{node_pool_name}' ({reason}): {detail}",
        skip_reason=reason,
        node_pool_name=node_pool_name,
        cluster_name=cluster_name,
        cluster_location=cluster_location,
        project_id=project_id,
        project_number=project_number,
        compute_class=compute_class,
        machine_type=machine_type,
        **extra,
    )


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


def _parse_instance_assets_with_seen(
    assets: Iterable[Any],
    config: Config,
) -> tuple[InventoryResult, set[tuple[str, str, str]]]:
    """Filter CAI Compute Engine instance assets and track counted instance identities."""
    instances_scanned = 0
    instances_eligible = 0
    skipped: Counter[str] = Counter()
    counts: dict[ReservationSpec,
                 dict[str, int]] = defaultdict(lambda: defaultdict(int))
    counted_instances: set[tuple[str, str, str]] = set()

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
        if instance_name:
            counted_instances.add((project_number, zone, instance_name))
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
    return (
        InventoryResult(
            usage=usage,
            instances_scanned=instances_scanned,
            instances_eligible=instances_eligible,
            skipped_instances=dict(skipped),
        ),
        counted_instances,
    )


def parse_instance_assets(assets: Iterable[Any],
                          config: Config) -> InventoryResult:
    """Filter CAI Compute Engine instance assets and aggregate eligible usage."""
    result, _ = _parse_instance_assets_with_seen(assets, config)
    return result


def parse_gke_assets(
    node_pool_assets: Iterable[Any],
    k8s_node_assets: Iterable[Any],
    config: Config,
    *,
    counted_instances: set[tuple[str, str, str]] | None = None,
) -> InventoryResult:
    """Join CAI GKE NodePools and k8s.io/Nodes for Autopilot custom Compute Class usage."""
    gke_cfg = config.gke
    project_include_res = [re.compile(p) for p in gke_cfg.project_include]
    project_exclude_res = [re.compile(p) for p in gke_cfg.project_exclude]
    zone_include_res = [re.compile(p) for p in gke_cfg.included_zones]
    zone_exclude_res = [re.compile(p) for p in gke_cfg.excluded_zones]
    already_counted = counted_instances or set()

    gke_nodes_scanned = 0
    gke_nodes_eligible = 0
    skipped_nodes: Counter[str] = Counter()

    gke_node_pools_scanned = 0
    gke_node_pools_eligible = 0
    gke_node_pools_missing_affinity = 0
    skipped_node_pools: Counter[str] = Counter()

    counts: dict[ReservationSpec,
                 dict[str, int]] = defaultdict(lambda: defaultdict(int))

    # Pass 1: Parse k8s.io/Node assets and index running, zone-eligible nodes by pool key.
    nodes_by_pool: dict[tuple[str, str, str, str],
                        list[_ParsedK8sNode]] = defaultdict(list)
    has_any_gk3_node_by_pool: dict[tuple[str, str, str, str], bool] = {}
    project_id_by_number: dict[str, str] = {}
    node_project_id_by_pool: dict[tuple[str, str, str, str], str] = {}
    node_compute_class_by_pool: dict[tuple[str, str, str, str], str] = {}
    node_instance_type_by_pool: dict[tuple[str, str, str, str], str] = {}
    zone_excluded_nodes_by_pool: Counter[tuple[str, str, str, str]] = Counter()

    for asset in k8s_node_assets:
        gke_nodes_scanned += 1
        resource = getattr(asset, "resource", None)
        data = _to_plain_dict(getattr(resource, "data", None))

        metadata = data.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            metadata = {}
        labels = _extract_label_map(metadata.get("labels"))

        spec_obj = data.get("spec") or {}
        if not isinstance(spec_obj, Mapping):
            spec_obj = {}
        provider_id = str(spec_obj.get("providerID") or "")
        provider_project, provider_zone, provider_instance = (
            _parse_gce_provider_id(provider_id))

        node_name = str(
            metadata.get("name") or _short_resource_name(
                str(getattr(asset, "name", "") or ""))).strip()
        instance_name = provider_instance or node_name

        project_number = _extract_project_number(
            getattr(asset, "ancestors", None))
        path_project_id, cluster_location, cluster_name = (
            _extract_gke_cluster_coords(asset, data))
        project_id = _prefer_project_id(path_project_id, provider_project,
                                        project_number)
        node_pool_name = labels.get(_GKE_NODE_POOL_LABEL, "").strip()
        compute_class = labels.get(_GKE_COMPUTE_CLASS_LABEL, "").strip()
        instance_type = ""
        for mt_label in _GKE_INSTANCE_TYPE_LABELS:
            if labels.get(mt_label):
                instance_type = labels[mt_label].strip()
                break

        zone = _extract_k8s_node_zone(asset, labels, provider_zone,
                                      cluster_location)
        if project_number and project_id and not project_id.isdigit():
            project_id_by_number.setdefault(project_number, project_id)
        if node_pool_name and project_id and not project_id.isdigit():
            prelim_pool_key = (
                project_number or path_project_id or project_id,
                cluster_location,
                cluster_name,
                node_pool_name,
            )
            node_project_id_by_pool.setdefault(prelim_pool_key, project_id)

        if project_id is not None:
            if not any(
                    pattern.search(project_id)
                    for pattern in project_include_res):
                _skip_gke_node(
                    skipped_nodes,
                    "project_not_included",
                    node_name=node_name,
                    project_id=project_id,
                    project_number=project_number,
                    cluster_name=cluster_name,
                    node_pool_name=node_pool_name,
                    zone=zone,
                    detail=
                    f"project_id '{project_id}' did not match gke.project_include",
                    project_include=list(gke_cfg.project_include),
                )
                continue
            if any(
                    pattern.search(project_id)
                    for pattern in project_exclude_res):
                _skip_gke_node(
                    skipped_nodes,
                    "project_excluded",
                    node_name=node_name,
                    project_id=project_id,
                    project_number=project_number,
                    cluster_name=cluster_name,
                    node_pool_name=node_pool_name,
                    zone=zone,
                    detail=
                    f"project_id '{project_id}' matched gke.project_exclude",
                    project_exclude=list(gke_cfg.project_exclude),
                )
                continue

        is_gk3 = (node_name.startswith("gk3-") or
                  instance_name.startswith("gk3-"))
        is_standard_gke = (not is_gk3 and (node_name.startswith("gke-") or
                                           instance_name.startswith("gke-")))
        if is_standard_gke:
            _skip_gke_node(
                skipped_nodes,
                "not_autopilot",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                "GKE Standard node ('gke-' prefix) is managed via Compute Engine instances",
            )
            continue

        if not node_pool_name:
            _skip_gke_node(
                skipped_nodes,
                "missing_node_pool_label",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                f"missing '{_GKE_NODE_POOL_LABEL}' label on k8s.io/Node asset",
            )
            continue

        pool_key = (
            project_number or project_id or "",
            cluster_location,
            cluster_name,
            node_pool_name,
        )
        if is_gk3:
            has_any_gk3_node_by_pool[pool_key] = True
        if (project_id and not project_id.isdigit() and
                pool_key not in node_project_id_by_pool):
            node_project_id_by_pool[pool_key] = project_id
        if compute_class and pool_key not in node_compute_class_by_pool:
            node_compute_class_by_pool[pool_key] = compute_class
        if instance_type and pool_key not in node_instance_type_by_pool:
            node_instance_type_by_pool[pool_key] = instance_type

        is_running, status_detail = _is_k8s_node_running(data)
        if not is_running:
            _skip_gke_node(
                skipped_nodes,
                "not_running",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=status_detail,
            )
            continue

        if not zone:
            _skip_gke_node(
                skipped_nodes,
                "missing_zone",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                "could not resolve Compute Engine zone from k8s.io/Node labels or providerID",
            )
            continue

        if not _matches_zone_filters(zone, zone_include_res, zone_exclude_res):
            zone_excluded_nodes_by_pool[pool_key] += 1
            _skip_gke_node(
                skipped_nodes,
                "zone_excluded",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                f"zone '{zone}' excluded by gke.included_zones / gke.excluded_zones",
                included_zones=list(gke_cfg.included_zones),
                excluded_zones=list(gke_cfg.excluded_zones),
            )
            continue

        if not project_number:
            _skip_gke_node(
                skipped_nodes,
                "missing_project_number",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                "could not extract numeric project number from CAI asset ancestors",
            )
            continue

        if (project_number, zone, instance_name) in already_counted:
            _skip_gke_node(
                skipped_nodes,
                "already_counted_as_instance",
                node_name=node_name,
                project_id=project_id,
                project_number=project_number,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                detail=
                "node VM was already counted via compute.googleapis.com/Instance",
            )
            continue

        nodes_by_pool[pool_key].append(
            _ParsedK8sNode(
                node_name=node_name,
                instance_name=instance_name,
                project_id=project_id,
                project_number=project_number,
                cluster_location=cluster_location,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                zone=zone,
                compute_class=compute_class,
                instance_type=instance_type,
                is_gk3=is_gk3,
            ))

    # Pass 2: Evaluate container.googleapis.com/NodePool assets and join running nodes.
    seen_pool_keys: set[tuple[str, str, str, str]] = set()

    for asset in node_pool_assets:
        gke_node_pools_scanned += 1
        resource = getattr(asset, "resource", None)
        data = _to_plain_dict(getattr(resource, "data", None))

        node_config = data.get("config") or {}
        if not isinstance(node_config, Mapping):
            node_config = {}

        project_number = _extract_project_number(
            getattr(asset, "ancestors", None))
        path_project_id, cluster_location, cluster_name = (
            _extract_gke_cluster_coords(asset, data))
        node_pool_name = _extract_node_pool_name(asset, data)

        pool_key = (
            project_number or path_project_id or "",
            cluster_location,
            cluster_name,
            node_pool_name,
        )
        seen_pool_keys.add(pool_key)
        pool_nodes = nodes_by_pool.get(pool_key, [])

        ig_project_ids = [
            _extract_project_id_from_path(url)
            for url in (data.get("instanceGroupUrls") or [])
        ]
        project_id = _prefer_project_id(
            path_project_id,
            _extract_project_id_from_path(data.get("selfLink")),
            *ig_project_ids,
            node_project_id_by_pool.get(pool_key),
            project_id_by_number.get(project_number)
            if project_number else None,
            project_number,
        )

        np_labels = _extract_label_map(node_config.get("labels"))
        compute_class = (np_labels.get(_GKE_COMPUTE_CLASS_LABEL, "").strip() or
                         node_compute_class_by_pool.get(pool_key, ""))
        machine_type = _short_resource_name(
            str(node_config.get("machineType") or ""))
        if not machine_type:
            machine_type = node_instance_type_by_pool.get(pool_key, "")

        # Apply GKE project inclusion/exclusion filters.
        if project_id is not None:
            if not any(
                    pattern.search(project_id)
                    for pattern in project_include_res):
                _skip_gke_node_pool(
                    skipped_node_pools,
                    "project_not_included",
                    node_pool_name=node_pool_name,
                    cluster_name=cluster_name,
                    cluster_location=cluster_location,
                    project_id=project_id,
                    project_number=project_number,
                    compute_class=compute_class,
                    machine_type=machine_type,
                    detail=
                    f"project_id '{project_id}' did not match gke.project_include",
                    project_include=list(gke_cfg.project_include),
                )
                continue
            if any(
                    pattern.search(project_id)
                    for pattern in project_exclude_res):
                _skip_gke_node_pool(
                    skipped_node_pools,
                    "project_excluded",
                    node_pool_name=node_pool_name,
                    cluster_name=cluster_name,
                    cluster_location=cluster_location,
                    project_id=project_id,
                    project_number=project_number,
                    compute_class=compute_class,
                    machine_type=machine_type,
                    detail=
                    f"project_id '{project_id}' matched gke.project_exclude",
                    project_exclude=list(gke_cfg.project_exclude),
                )
                continue

        # Only manage GKE Autopilot node pools (avoid double-counting Standard pools).
        autopilot_cfg = data.get("autopilotConfig") or {}
        is_autopilot = ((isinstance(autopilot_cfg, Mapping) and
                         bool(autopilot_cfg.get("enabled"))) or
                        _has_gk3_instance_group(data) or
                        bool(has_any_gk3_node_by_pool.get(pool_key)))
        if not is_autopilot:
            _skip_gke_node_pool(
                skipped_node_pools,
                "not_autopilot",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail="node pool is not an Autopilot node pool",
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "not_autopilot",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail="owning node pool is not an Autopilot node pool",
                )
            continue

        # Only manage custom Compute Class pools (skip default / built-in Autopilot classes).
        if (not compute_class or
                compute_class.lower() in _BUILTIN_GKE_COMPUTE_CLASSES):
            _skip_gke_node_pool(
                skipped_node_pools,
                "not_custom_compute_class",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=(f"compute class '{compute_class or '<none>'}' is not a "
                        f"custom Compute Class"),
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "not_custom_compute_class",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail=(
                        f"compute class '{compute_class or '<none>'}' is not a "
                        f"custom Compute Class"),
                )
            continue

        status = str(data.get("status") or "").strip().upper()
        if status not in _ELIGIBLE_GKE_NODE_POOL_STATUSES:
            _skip_gke_node_pool(
                skipped_node_pools,
                "not_running",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=
                (f"node pool status is '{status}' "
                 f"(must be RUNNING, RECONCILING, or RUNNING_WITH_ERROR)"),
                status=status,
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "node_pool_not_running",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail=
                    (f"owning node pool status is '{status}' "
                     f"(must be RUNNING, RECONCILING, or RUNNING_WITH_ERROR)"),
                    status=status,
                )
            continue

        # Skip Spot, Preemptible, Flex-Start, and Queued Provisioning node pools.
        prov_label = np_labels.get(_GKE_PROVISIONING_LABEL, "").strip().lower()
        is_spot = (bool(node_config.get("spot")) or np_labels.get(
            _GKE_SPOT_LABEL, "").strip().lower() == "true" or
                   prov_label == "spot")
        is_preemptible = bool(node_config.get("preemptible"))
        is_flex_start = (bool(node_config.get("flexStart")) or
                         prov_label == "flex-start")
        queued_cfg = data.get("queuedProvisioning") or {}
        is_queued = (isinstance(queued_cfg, Mapping) and
                     bool(queued_cfg.get("enabled")))
        if is_spot or is_preemptible or is_flex_start or is_queued:
            detail = (
                f"spot={is_spot}, preemptible={is_preemptible}, "
                f"flexStart={is_flex_start}, queuedProvisioning={is_queued}")
            _skip_gke_node_pool(
                skipped_node_pools,
                "spot_or_preemptible",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=detail,
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "spot_or_preemptible",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail=detail,
                )
            continue

        # Skip sole-tenant node pools.
        sole_tenant_cfg = node_config.get("soleTenantConfig") or {}
        if node_config.get("nodeGroup") or (
                isinstance(sole_tenant_cfg, Mapping) and
                sole_tenant_cfg.get("nodeAffinities")):
            _skip_gke_node_pool(
                skipped_node_pools,
                "sole_tenant",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=
                "node pool uses sole-tenant nodeGroup or soleTenantConfig",
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "sole_tenant",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail="owning node pool uses sole-tenant nodes",
                )
            continue

        if not machine_type:
            _skip_gke_node_pool(
                skipped_node_pools,
                "missing_machine_type",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail="missing config.machineType on NodePool asset",
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "missing_machine_type",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail="owning node pool is missing machineType",
                )
            continue

        accelerators = _extract_node_pool_accelerators(node_config)
        placement_policy = data.get("placementPolicy") or {}
        has_tpu_topology = (isinstance(placement_policy, Mapping) and
                            bool(placement_policy.get("tpuTopology")))
        is_tpu_mt = machine_type.lower().startswith(_GKE_TPU_MACHINE_PREFIXES)
        if (has_tpu_topology or is_tpu_mt or _is_non_reservable_machine_type(
                machine_type, accelerators, gke_cfg.excluded_machine_types)):
            _skip_gke_node_pool(
                skipped_node_pools,
                "unsupported_machine_type",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=(f"machine_type '{machine_type}' is not eligible for "
                        f"standard GKE reservations"),
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    "unsupported_machine_type",
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail=(
                        f"machine_type '{machine_type}' is not eligible for "
                        f"standard GKE reservations"),
                )
            continue

        # Verify at least one zone for this node pool is in GKE zone scope.
        raw_locations = [
            str(loc).strip()
            for loc in (data.get("locations") or [])
            if isinstance(loc, str) and loc.strip()
        ]
        if not raw_locations and cluster_location:
            asset_name = str(getattr(asset, "name", "") or "")
            if ("/zones/" in asset_name or
                    _ZONE_SUFFIX_RE.search(cluster_location)):
                raw_locations = [cluster_location]
        eligible_locations = [
            loc for loc in raw_locations
            if _matches_zone_filters(loc, zone_include_res, zone_exclude_res)
        ]
        if not pool_nodes and (zone_excluded_nodes_by_pool.get(pool_key, 0) > 0
                               or (raw_locations and not eligible_locations)):
            _skip_gke_node_pool(
                skipped_node_pools,
                "zone_excluded",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=
                "all node pool zones/nodes excluded by gke.included_zones / gke.excluded_zones",
                locations=raw_locations,
            )
            continue

        if not project_number:
            _skip_gke_node_pool(
                skipped_node_pools,
                "missing_project_number",
                node_pool_name=node_pool_name,
                cluster_name=cluster_name,
                cluster_location=cluster_location,
                project_id=project_id,
                project_number=project_number,
                compute_class=compute_class,
                machine_type=machine_type,
                detail=
                "could not extract numeric project number from CAI asset ancestors",
            )
            continue

        # Check reservationAffinity.consumeReservationType:
        #   - ANY_RESERVATION / ANY_RESERVATION_THEN_FAIL / ANY_ALLOCATION -> eligible
        #   - unset / UNSPECIFIED / NO_RESERVATION -> filter out & emit clear WARNING
        #   - SPECIFIC_RESERVATION (or other explicit types) -> silently skip at DEBUG
        reservation_affinity = node_config.get("reservationAffinity") or {}
        consume_type = (str(
            reservation_affinity.get("consumeReservationType") or
            "").strip().upper()
                        if isinstance(reservation_affinity, Mapping) else "")

        if consume_type in _ELIGIBLE_GKE_RESERVATION_AFFINITY_TYPES:
            gke_node_pools_eligible += 1
            min_cpu_platform = str(node_config.get("minCpuPlatform") or
                                   "").strip()
            if min_cpu_platform.lower() == "automatic":
                min_cpu_platform = ""
            local_ssds = _extract_node_pool_local_ssds(node_config)

            for node in pool_nodes:
                spec = ReservationSpec(
                    zone=node.zone,
                    machine_type=machine_type,
                    min_cpu_platform=min_cpu_platform,
                    guest_accelerators=accelerators,
                    local_ssds=local_ssds,
                )
                counts[spec][node.project_number] += 1
                gke_nodes_eligible += 1
                log_event(
                    logger,
                    logging.DEBUG,
                    "gke_node_eligible",
                    (f"Counted eligible GKE Autopilot node '{node.node_name}' "
                     f"({machine_type} in {node.zone}, compute_class='{compute_class}')"
                    ),
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_location=cluster_location,
                    cluster_name=cluster_name,
                    node_pool_name=node_pool_name,
                    compute_class=compute_class,
                    zone=node.zone,
                    machine_type=machine_type,
                    min_cpu_platform=min_cpu_platform,
                    consume_reservation_type=consume_type,
                    spec_fingerprint=spec.fingerprint(),
                )
            continue

        if (consume_type in _UNSET_GKE_RESERVATION_AFFINITY_TYPES or
                consume_type == "NO_RESERVATION"):
            gke_node_pools_missing_affinity += 1
            reason = ("reservation_affinity_no_reservation" if consume_type
                      == "NO_RESERVATION" else "reservation_affinity_not_set")
            skipped_node_pools[reason] += 1
            affinity_desc = consume_type or "UNSET"
            affected_zones = (sorted({n.zone for n in pool_nodes}) or
                              sorted(eligible_locations))
            log_event(
                logger,
                logging.WARNING,
                "gke_node_pool_missing_reservation_affinity",
                (f"GKE Autopilot custom Compute Class node pool "
                 f"'{node_pool_name}' in cluster '{cluster_name}' "
                 f"({cluster_location}, project '{project_id}', "
                 f"compute_class='{compute_class}', machine_type='{machine_type}', "
                 f"running_nodes={len(pool_nodes)}) is eligible for reservations "
                 f"but was filtered because "
                 f"reservationAffinity.consumeReservationType is '{affinity_desc}'. "
                 f"Configure reservations.affinity (AnyBestEffort or AnyThenFail) "
                 f"on the ComputeClass to enable reservation management."),
                skip_reason=reason,
                project_id=project_id,
                project_number=project_number,
                cluster_location=cluster_location,
                cluster_name=cluster_name,
                node_pool_name=node_pool_name,
                compute_class=compute_class,
                machine_type=machine_type,
                consume_reservation_type=affinity_desc,
                running_nodes=len(pool_nodes),
                zones=affected_zones,
            )
            for node in pool_nodes:
                _skip_gke_node(
                    skipped_nodes,
                    reason,
                    node_name=node.node_name,
                    project_id=node.project_id,
                    project_number=node.project_number,
                    cluster_name=node.cluster_name,
                    node_pool_name=node.node_pool_name,
                    zone=node.zone,
                    detail=
                    (f"owning node pool has reservationAffinity.consumeReservationType="
                     f"'{affinity_desc}'"),
                    compute_class=compute_class,
                    machine_type=machine_type,
                    consume_reservation_type=affinity_desc,
                )
            continue

        # Explicit non-ANY affinity such as SPECIFIC_RESERVATION -> skip at DEBUG.
        _skip_gke_node_pool(
            skipped_node_pools,
            "reservation_affinity_excluded",
            node_pool_name=node_pool_name,
            cluster_name=cluster_name,
            cluster_location=cluster_location,
            project_id=project_id,
            project_number=project_number,
            compute_class=compute_class,
            machine_type=machine_type,
            detail=
            (f"reservationAffinity.consumeReservationType is '{consume_type}' "
             f"(only ANY_RESERVATION / ANY_RESERVATION_THEN_FAIL are eligible)"
            ),
            consume_reservation_type=consume_type,
        )
        for node in pool_nodes:
            _skip_gke_node(
                skipped_nodes,
                "reservation_affinity_excluded",
                node_name=node.node_name,
                project_id=node.project_id,
                project_number=node.project_number,
                cluster_name=node.cluster_name,
                node_pool_name=node.node_pool_name,
                zone=node.zone,
                detail=
                (f"owning node pool has reservationAffinity.consumeReservationType="
                 f"'{consume_type}'"),
                consume_reservation_type=consume_type,
            )

    # Pass 3: Account for any running k8s.io/Nodes whose NodePool asset was not found.
    for pool_key, pool_nodes in nodes_by_pool.items():
        if pool_key in seen_pool_keys:
            continue
        for node in pool_nodes:
            if not node.is_gk3:
                reason = "not_autopilot"
                detail = "node has no gk3- prefix and no matching Autopilot NodePool"
            elif (not node.compute_class or
                  node.compute_class.lower() in _BUILTIN_GKE_COMPUTE_CLASSES):
                reason = "not_custom_compute_class"
                detail = (
                    f"compute class '{node.compute_class or '<none>'}' is not a "
                    f"custom Compute Class")
            else:
                reason = "node_pool_not_found"
                detail = (
                    f"no matching container.googleapis.com/NodePool asset found "
                    f"for '{node.node_pool_name}' in cluster '{node.cluster_name}'"
                )
            _skip_gke_node(
                skipped_nodes,
                reason,
                node_name=node.node_name,
                project_id=node.project_id,
                project_number=node.project_number,
                cluster_name=node.cluster_name,
                node_pool_name=node.node_pool_name,
                zone=node.zone,
                detail=detail,
            )

    usage = {
        spec: UsageDemand(spec=spec, count_by_project=dict(proj_counts))
        for spec, proj_counts in counts.items()
    }
    return InventoryResult(
        usage=usage,
        instances_scanned=0,
        instances_eligible=0,
        skipped_instances={},
        gke_node_pools_scanned=gke_node_pools_scanned,
        gke_node_pools_eligible=gke_node_pools_eligible,
        gke_node_pools_missing_reservation_affinity=
        gke_node_pools_missing_affinity,
        gke_skipped_node_pools=dict(skipped_node_pools),
        gke_nodes_scanned=gke_nodes_scanned,
        gke_nodes_eligible=gke_nodes_eligible,
        gke_skipped_nodes=dict(skipped_nodes),
    )


def _classify_asset_type(asset: Any) -> str:
    """Resolve CAI asset type from asset.asset_type with asset.name fallback."""
    asset_type = str(getattr(asset, "asset_type", "") or "").strip()
    if asset_type:
        return asset_type
    name = str(getattr(asset, "name", "") or "")
    if "/nodePools/" in name:
        return NODE_POOL_ASSET_TYPE
    if "/k8s/" in name:
        return K8S_NODE_ASSET_TYPE
    return INSTANCE_ASSET_TYPE


def _merge_usage(
    *usages: Mapping[ReservationSpec, UsageDemand],
) -> dict[ReservationSpec, UsageDemand]:
    """Combine multiple ReservationSpec -> UsageDemand maps into one consolidated map."""
    merged: dict[ReservationSpec,
                 dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for usage_map in usages:
        for spec, demand in usage_map.items():
            for proj_num, count in demand.count_by_project.items():
                merged[spec][proj_num] += count
    return {
        spec: UsageDemand(spec=spec, count_by_project=dict(proj_counts))
        for spec, proj_counts in merged.items()
    }


def parse_inventory_assets(
    assets: Iterable[Any],
    config: Config,
) -> InventoryResult:
    """Parse mixed CAI assets (Compute Engine instances and optional GKE resources)."""
    if not config.gke.enabled:
        return parse_instance_assets(assets, config)

    instance_assets: list[Any] = []
    node_pool_assets: list[Any] = []
    k8s_node_assets: list[Any] = []

    for asset in assets:
        asset_type = _classify_asset_type(asset)
        if asset_type == INSTANCE_ASSET_TYPE:
            instance_assets.append(asset)
        elif asset_type == NODE_POOL_ASSET_TYPE:
            node_pool_assets.append(asset)
        elif asset_type == K8S_NODE_ASSET_TYPE:
            k8s_node_assets.append(asset)

    vm_result, counted_instances = _parse_instance_assets_with_seen(
        instance_assets, config)
    gke_result = parse_gke_assets(
        node_pool_assets,
        k8s_node_assets,
        config,
        counted_instances=counted_instances,
    )
    merged_usage = _merge_usage(vm_result.usage, gke_result.usage)
    return InventoryResult(
        usage=merged_usage,
        instances_scanned=vm_result.instances_scanned,
        instances_eligible=vm_result.instances_eligible,
        skipped_instances=vm_result.skipped_instances,
        gke_node_pools_scanned=gke_result.gke_node_pools_scanned,
        gke_node_pools_eligible=gke_result.gke_node_pools_eligible,
        gke_node_pools_missing_reservation_affinity=gke_result.
        gke_node_pools_missing_reservation_affinity,
        gke_skipped_node_pools=gke_result.gke_skipped_node_pools,
        gke_nodes_scanned=gke_result.gke_nodes_scanned,
        gke_nodes_eligible=gke_result.gke_nodes_eligible,
        gke_skipped_nodes=gke_result.gke_skipped_nodes,
    )


class AssetInventoryClient:
    """Fetches running Compute Engine and GKE Autopilot usage from Cloud Asset Inventory."""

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
        """Query CAI for Compute Engine instances (and GKE Autopilot assets if enabled)."""
        client, quota_project = self._resolve_client(config)
        asset_types = [INSTANCE_ASSET_TYPE]
        if config.gke.enabled:
            asset_types.extend([NODE_POOL_ASSET_TYPE, K8S_NODE_ASSET_TYPE])

        log_event(
            logger,
            logging.INFO,
            "cai_fetch_start",
            (f"Fetching Compute Engine/GKE assets from Cloud Asset Inventory "
             f"for {config.cai_parent}"),
            cai_parent=config.cai_parent,
            quota_project_id=quota_project,
            asset_types=asset_types,
            gke_enabled=config.gke.enabled,
        )
        request = asset_v1.ListAssetsRequest(
            parent=config.cai_parent,
            asset_types=asset_types,
            content_type=asset_v1.ContentType.RESOURCE,
            page_size=1000,
        )
        pager = client.list_assets(request=request)
        result = parse_inventory_assets(pager, config)

        msg = (f"Scanned {result.instances_scanned} instances "
               f"({result.instances_eligible} eligible)")
        if config.gke.enabled:
            msg += (f", {result.gke_node_pools_scanned} GKE node pools "
                    f"({result.gke_node_pools_eligible} eligible, "
                    f"{result.gke_node_pools_missing_reservation_affinity} "
                    f"missing reservationAffinity), "
                    f"{result.gke_nodes_scanned} GKE nodes "
                    f"({result.gke_nodes_eligible} eligible)")
        msg += f" across {len(result.usage)} unique SKU/zone groups"

        log_event(
            logger,
            logging.INFO,
            "cai_fetch_complete",
            msg,
            cai_parent=config.cai_parent,
            quota_project_id=quota_project,
            gke_enabled=config.gke.enabled,
            instances_scanned=result.instances_scanned,
            instances_eligible=result.instances_eligible,
            unique_specs=len(result.usage),
            skipped_instances=result.skipped_instances,
            gke_node_pools_scanned=result.gke_node_pools_scanned,
            gke_node_pools_eligible=result.gke_node_pools_eligible,
            gke_node_pools_missing_reservation_affinity=result.
            gke_node_pools_missing_reservation_affinity,
            gke_skipped_node_pools=result.gke_skipped_node_pools,
            gke_nodes_scanned=result.gke_nodes_scanned,
            gke_nodes_eligible=result.gke_nodes_eligible,
            gke_skipped_nodes=result.gke_skipped_nodes,
        )
        return result
