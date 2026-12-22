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
"""Immutable domain models for Compute Engine reservation synchronization."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

MAX_RESERVATION_NAME_LENGTH = 63
_NON_RFC1035_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_HYPHEN_RE = re.compile(r"-+")


@dataclass(frozen=True, order=True)
class AcceleratorSpec:
    """Normalized GPU/accelerator specification for reservation matching."""

    accelerator_type: str
    accelerator_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "accelerator_type": self.accelerator_type,
            "accelerator_count": self.accelerator_count,
        }


@dataclass(frozen=True, order=True)
class LocalSsdSpec:
    """Normalized Local SSD scratch disk specification for reservation matching."""

    interface: str
    disk_size_gb: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "interface": self.interface,
            "disk_size_gb": self.disk_size_gb,
        }


@dataclass(frozen=True)
class ReservationSpec:
    """Exact Compute Engine hardware criteria required for VM-to-reservation matching."""

    zone: str
    machine_type: str
    min_cpu_platform: str = ""
    guest_accelerators: tuple[AcceleratorSpec, ...] = ()
    local_ssds: tuple[LocalSsdSpec, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "guest_accelerators",
            tuple(sorted(self.guest_accelerators)),
        )
        object.__setattr__(
            self,
            "local_ssds",
            tuple(sorted(self.local_ssds)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone": self.zone,
            "machine_type": self.machine_type,
            "min_cpu_platform": self.min_cpu_platform,
            "guest_accelerators": [
                a.to_dict() for a in self.guest_accelerators
            ],
            "local_ssds": [d.to_dict() for d in self.local_ssds],
        }

    def fingerprint(self) -> str:
        """Return a deterministic 12-char hex digest of all matching attributes."""
        canonical = json.dumps(self.to_dict(),
                               sort_keys=True,
                               separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]

    def reservation_name(self, prefix: str, shard_index: int = 0) -> str:
        """Build a deterministic RFC1035-compliant reservation name (<= 63 chars).

        Reservations are zonal, so zone uniqueness is inherent to the API scope.
        """
        digest = self.fingerprint()
        shard_suffix = f"-s{shard_index}" if shard_index > 0 else ""
        tail = f"-{digest}{shard_suffix}"

        sanitized_mt = _NON_RFC1035_RE.sub("-", self.machine_type.lower())
        sanitized_mt = _MULTI_HYPHEN_RE.sub("-", sanitized_mt).strip("-")
        if not sanitized_mt:
            sanitized_mt = "vm"

        base_prefix = f"{prefix.rstrip('-')}-"
        max_mt_len = MAX_RESERVATION_NAME_LENGTH - len(base_prefix) - len(tail)
        if max_mt_len < 1:
            trimmed_prefix = prefix[:MAX_RESERVATION_NAME_LENGTH -
                                    len(tail)].rstrip("-")
            return f"{trimmed_prefix}{tail}"

        truncated_mt = sanitized_mt[:max_mt_len].rstrip("-")
        if not truncated_mt:
            truncated_mt = "vm"[:max_mt_len]

        return f"{base_prefix}{truncated_mt}{tail}"


@dataclass(frozen=True)
class UsageDemand:
    """Aggregated running eligible VM usage for a single ReservationSpec."""

    spec: ReservationSpec
    count_by_project: dict[str, int] = field(default_factory=dict)

    @property
    def total_count(self) -> int:
        return sum(self.count_by_project.values())


@dataclass(frozen=True)
class InventoryResult:
    """Result of fetching and filtering Compute Engine and GKE assets from CAI."""

    usage: dict[ReservationSpec, UsageDemand]
    instances_scanned: int
    instances_eligible: int
    skipped_instances: dict[str, int]
    gke_node_pools_scanned: int = 0
    gke_node_pools_eligible: int = 0
    gke_node_pools_missing_reservation_affinity: int = 0
    gke_skipped_node_pools: dict[str, int] = field(default_factory=dict)
    gke_nodes_scanned: int = 0
    gke_nodes_eligible: int = 0
    gke_skipped_nodes: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ExistingReservation:
    """Existing Compute Engine reservation in the central project."""

    name: str
    zone: str
    spec: ReservationSpec
    count: int
    in_use_count: int
    status: str
    specific_reservation_required: bool
    commitment: str
    linked_commitments: tuple[str, ...]
    share_type: str
    shared_project_numbers: frozenset[str]
    description: str
    is_managed: bool


class ActionType(StrEnum):
    """Reconciliation action categories."""

    CREATE = "CREATE"
    RESIZE_UP = "RESIZE_UP"
    RESIZE_DOWN = "RESIZE_DOWN"
    UPDATE_SHARING = "UPDATE_SHARING"
    DELETE = "DELETE"
    SKIP_SAFETY_GUARD = "SKIP_SAFETY_GUARD"
    SKIP_LIMIT_EXCEEDED = "SKIP_LIMIT_EXCEEDED"


@dataclass(frozen=True)
class ReconciliationAction:
    """A planned mutation or guarded skip produced by the reconciliation engine."""

    action_type: ActionType
    zone: str
    reservation_name: str
    spec: ReservationSpec
    current_count: int = 0
    target_count: int = 0
    current_share_type: str | None = None
    target_share_type: str | None = None
    consumer_projects: frozenset[str] = frozenset()
    consumer_projects_to_add: frozenset[str] = frozenset()
    consumer_projects_to_remove: frozenset[str] = frozenset()
    reason: str = ""
    drop_percent: float | None = None

    @property
    def is_mutating(self) -> bool:
        return self.action_type in {
            ActionType.CREATE,
            ActionType.RESIZE_UP,
            ActionType.RESIZE_DOWN,
            ActionType.UPDATE_SHARING,
            ActionType.DELETE,
        }

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action_type": self.action_type.value,
            "zone": self.zone,
            "reservation_name": self.reservation_name,
            "spec": self.spec.to_dict(),
            "current_count": self.current_count,
            "target_count": self.target_count,
            "reason": self.reason,
        }
        if self.current_share_type is not None:
            payload["current_share_type"] = self.current_share_type
        if self.target_share_type is not None:
            payload["target_share_type"] = self.target_share_type
        if self.consumer_projects:
            payload["consumer_projects"] = sorted(self.consumer_projects)
        if self.consumer_projects_to_add:
            payload["consumer_projects_to_add"] = sorted(
                self.consumer_projects_to_add)
        if self.consumer_projects_to_remove:
            payload["consumer_projects_to_remove"] = sorted(
                self.consumer_projects_to_remove)
        if self.drop_percent is not None:
            payload["drop_percent"] = round(self.drop_percent, 2)
        return payload


@dataclass
class SyncReport:
    """Complete structured outcome of a reservation synchronization run."""

    dry_run: bool
    cai_parent: str
    central_project_id: str
    central_project_number: str
    instances_scanned: int
    instances_eligible: int
    skipped_instances: dict[str, int]
    reconcile_mode: str = "grow_and_shrink"
    gke_enabled: bool = False
    gke_node_pools_scanned: int = 0
    gke_node_pools_eligible: int = 0
    gke_node_pools_missing_reservation_affinity: int = 0
    gke_skipped_node_pools: dict[str, int] = field(default_factory=dict)
    gke_nodes_scanned: int = 0
    gke_nodes_eligible: int = 0
    gke_skipped_nodes: dict[str, int] = field(default_factory=dict)
    actions_planned: list[ReconciliationAction] = field(default_factory=list)
    actions_executed: list[ReconciliationAction] = field(default_factory=list)
    actions_skipped_safety_guard: list[ReconciliationAction] = field(
        default_factory=list)
    actions_skipped_limit_exceeded: list[ReconciliationAction] = field(
        default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return len(self.errors) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "error" if self.has_errors else "ok",
            "dry_run": self.dry_run,
            "reconcile_mode": self.reconcile_mode,
            "cai_parent": self.cai_parent,
            "central_project_id": self.central_project_id,
            "central_project_number": self.central_project_number,
            "summary": {
                "instances_scanned":
                    self.instances_scanned,
                "instances_eligible":
                    self.instances_eligible,
                "skipped_instances":
                    dict(sorted(self.skipped_instances.items())),
                "gke": {
                    "enabled":
                        self.gke_enabled,
                    "node_pools_scanned":
                        self.gke_node_pools_scanned,
                    "node_pools_eligible":
                        self.gke_node_pools_eligible,
                    "node_pools_missing_reservation_affinity":
                        self.gke_node_pools_missing_reservation_affinity,
                    "skipped_node_pools":
                        dict(sorted(self.gke_skipped_node_pools.items())),
                    "nodes_scanned":
                        self.gke_nodes_scanned,
                    "nodes_eligible":
                        self.gke_nodes_eligible,
                    "skipped_nodes":
                        dict(sorted(self.gke_skipped_nodes.items())),
                },
                "actions_planned":
                    len(self.actions_planned),
                "actions_executed":
                    len(self.actions_executed),
                "actions_skipped_safety_guard":
                    len(self.actions_skipped_safety_guard),
                "actions_skipped_limit_exceeded":
                    len(self.actions_skipped_limit_exceeded),
                "errors":
                    len(self.errors),
            },
            "actions_planned": [a.to_dict() for a in self.actions_planned],
            "actions_executed": [a.to_dict() for a in self.actions_executed],
            "actions_skipped_safety_guard": [
                a.to_dict() for a in self.actions_skipped_safety_guard
            ],
            "actions_skipped_limit_exceeded": [
                a.to_dict() for a in self.actions_skipped_limit_exceeded
            ],
            "errors": self.errors,
        }
