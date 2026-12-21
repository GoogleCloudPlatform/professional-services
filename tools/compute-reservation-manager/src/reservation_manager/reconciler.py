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
"""Pure reconciliation engine for Compute Engine capacity reservations."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from reservation_manager.config import (
    Config,
    ExtraCapacityRule,
    ReconcileMode,
    RoundingMode,
)
from reservation_manager.logging_utils import log_event
from reservation_manager.models import (
    ActionType,
    ExistingReservation,
    ReconciliationAction,
    ReservationSpec,
    UsageDemand,
)

logger = logging.getLogger(__name__)

MAX_VMS_PER_RESERVATION = 1000
MAX_CONSUMER_PROJECTS_PER_RESERVATION = 100
MAX_SHARED_RESERVATIONS_PER_SPEC = 100
ZONE_LIMIT_WARNING_RATIO = 0.8

_ACTIVE_RESERVATION_STATUSES = frozenset({"READY", "CREATING", "UPDATING"})
_DECIMAL_ROUNDING = {
    RoundingMode.FLOOR: ROUND_FLOOR,
    RoundingMode.CEIL: ROUND_CEILING,
    RoundingMode.ROUND: ROUND_HALF_UP,
}


@dataclass
class _DesiredShard:
    spec: ReservationSpec
    shard_index: int
    name: str
    count: int
    consumer_projects: frozenset[str]
    extra_capacity_note: str = ""

    @property
    def share_type(self) -> str:
        return "SPECIFIC_PROJECTS" if self.consumer_projects else "LOCAL"


@dataclass
class _MutableBin:
    count: int = 0
    consumers: set[str] = field(default_factory=set)


def compute_extra_capacity(
    machine_type: str,
    base_count: int,
    rules: tuple[tuple[str, ExtraCapacityRule], ...],
) -> tuple[int, list[str]]:
    """Compute extra instances to over-reserve for a machine type and base VM count.

    When multiple regex patterns match ``machine_type``, the largest computed
    extra count across all matching rules wins (order-independent).

    Returns:
        (extra_count, matched_patterns)
    """
    if base_count <= 0 or not rules:
        return 0, []

    best_extra = 0
    matched_patterns: list[str] = []
    base_dec = Decimal(base_count)

    for pattern, rule in rules:
        if not re.search(pattern, machine_type):
            continue
        matched_patterns.append(pattern)
        raw_dec = (base_dec * Decimal(str(rule.percent))) / Decimal(100)
        rounded = int(
            raw_dec.to_integral_value(
                rounding=_DECIMAL_ROUNDING[rule.rounding]))
        candidate = max(rule.minimum_extra, rounded)
        if rule.maximum_extra is not None:
            candidate = min(rule.maximum_extra, candidate)
        if candidate > best_extra:
            best_extra = candidate

    return best_extra, matched_patterns


def _apply_extra_capacity_to_remaining(
    remaining: dict[str, int],
    extra: int,
) -> dict[str, int]:
    """Distribute extra capacity proportionally across active net-demand projects."""
    if extra <= 0 or not remaining:
        return dict(remaining)

    total = sum(remaining.values())
    if total <= 0:
        return dict(remaining)

    adjusted = dict(remaining)
    allocations: list[tuple[int, str]] = []
    allocated = 0
    for proj in sorted(remaining.keys()):
        exact_num = remaining[proj] * extra
        whole, rem = divmod(exact_num, total)
        adjusted[proj] += whole
        allocated += whole
        allocations.append((rem, proj))

    leftover = extra - allocated
    allocations.sort(key=lambda item: (-item[0], item[1]))
    for _, proj in allocations[:leftover]:
        adjusted[proj] += 1

    return adjusted


def _deduct_unmanaged_capacity(
    demand: UsageDemand,
    unmanaged_for_spec: list[ExistingReservation],
    central_project_number: str,
) -> tuple[dict[str, int], frozenset[str]]:
    """Subtract unmanaged ANY_RESERVATION capacity respecting each reservation's share scope.

    Returns:
        (remaining_count_by_project, active_consumer_projects_for_managed)
    """
    remaining: dict[str, int] = dict(demand.count_by_project)
    active_projects = set(demand.count_by_project.keys())

    # Pass 1: LOCAL unmanaged reservations only cover VMs in the central owner project.
    local_unmanaged = [r for r in unmanaged_for_spec if r.share_type == "LOCAL"]
    for res in local_unmanaged:
        central_rem = remaining.get(central_project_number, 0)
        if central_rem <= 0:
            break
        absorbed = min(central_rem, res.count)
        remaining[central_project_number] = central_rem - absorbed

    # Pass 2: SPECIFIC_PROJECTS unmanaged reservations (narrowest share scope first).
    shared_unmanaged = sorted(
        (r for r in unmanaged_for_spec if r.share_type == "SPECIFIC_PROJECTS"),
        key=lambda r: (len(r.shared_project_numbers), r.name),
    )
    touched_pools: list[set[str]] = []

    for res in shared_unmanaged:
        eligible = (set(res.shared_project_numbers) |
                    {central_project_number}) & active_projects
        if not eligible:
            continue
        capacity = res.count
        absorbed_any = False
        for proj in sorted(eligible):
            proj_rem = remaining.get(proj, 0)
            if proj_rem <= 0 or capacity <= 0:
                continue
            take = min(proj_rem, capacity)
            remaining[proj] = proj_rem - take
            capacity -= take
            absorbed_any = True
        if absorbed_any:
            touched_pools.append(eligible)

    # Remove zero entries cleanly while checking total remaining demand.
    remaining = {p: c for p, c in remaining.items() if c > 0}
    if not remaining:
        return {}, frozenset()

    # Fixed-point expansion: if an unmanaged shared pool overlaps any project with remaining
    # demand, all active projects in that pool may dynamically consume either the unmanaged or
    # managed reservation at runtime, so include them all in the managed share list.
    needed_projects = set(remaining.keys())
    changed = True
    while changed:
        changed = False
        for pool in touched_pools:
            if pool & needed_projects and not pool.issubset(needed_projects):
                needed_projects |= pool
                changed = True

    consumer_projects = frozenset(needed_projects - {central_project_number})
    return remaining, consumer_projects


def _pack_into_minimal_shards(
    spec: ReservationSpec,
    remaining_by_project: dict[str, int],
    consumer_projects: frozenset[str],
    central_project_number: str,
    prefix: str,
) -> list[_DesiredShard]:
    """Group demand into as few reservations as possible respecting GCP per-reservation limits.

    GCP hard limits per reservation:
      - Up to 1,000 VMs
      - Up to 100 consumer projects (owner project does not count against this limit)
    """
    total_vms = sum(remaining_by_project.values())
    if total_vms <= 0:
        return []

    # Fast path: single consolidated reservation per (zone, spec).
    if (total_vms <= MAX_VMS_PER_RESERVATION and
            len(consumer_projects) <= MAX_CONSUMER_PROJECTS_PER_RESERVATION):
        return [
            _DesiredShard(
                spec=spec,
                shard_index=0,
                name=spec.reservation_name(prefix, shard_index=0),
                count=total_vms,
                consumer_projects=consumer_projects,
            )
        ]

    # Greedy First-Fit Decreasing bin packing across consumer projects.
    central_vms = remaining_by_project.get(central_project_number, 0)
    consumer_demands: list[tuple[str, int]] = [
        (proj, remaining_by_project.get(proj, 0)) for proj in consumer_projects
    ]
    consumer_demands.sort(key=lambda item: (-item[1], item[0]))

    bins: list[_MutableBin] = []

    def _place_consumer_chunk(proj: str, count: int) -> None:
        for b in bins:
            fits_vms = b.count + count <= MAX_VMS_PER_RESERVATION
            fits_projects = proj in b.consumers or (len(
                b.consumers) < MAX_CONSUMER_PROJECTS_PER_RESERVATION)
            if fits_vms and fits_projects:
                b.count += count
                b.consumers.add(proj)
                return
        bins.append(_MutableBin(count=count, consumers={proj}))

    for proj, proj_count in consumer_demands:
        if proj_count == 0:
            # Peer consumer project needing shared access without adding extra VM count.
            _place_consumer_chunk(proj, 0)
            continue
        remaining_for_proj = proj_count
        while remaining_for_proj > MAX_VMS_PER_RESERVATION:
            bins.append(
                _MutableBin(count=MAX_VMS_PER_RESERVATION, consumers={proj}))
            remaining_for_proj -= MAX_VMS_PER_RESERVATION
        if remaining_for_proj > 0:
            _place_consumer_chunk(proj, remaining_for_proj)

    # Pack central owner project VMs into spare VM slots of existing shards first
    # (owner project never consumes one of the 100 consumer project slots).
    central_rem = central_vms
    for b in bins:
        if central_rem <= 0:
            break
        spare = MAX_VMS_PER_RESERVATION - b.count
        if spare > 0:
            take = min(spare, central_rem)
            b.count += take
            central_rem -= take

    # Any remaining central-only VMs go into LOCAL shards.
    while central_rem > 0:
        take = min(MAX_VMS_PER_RESERVATION, central_rem)
        bins.append(_MutableBin(count=take, consumers=set()))
        central_rem -= take

    # Drop any hypothetical 0-VM bins (can only occur if total_vms > 0 and peer projects overflowed
    # 100 consumers with 0 VMs; avoid creating invalid 0-count reservations).
    non_empty_bins = [b for b in bins if b.count > 0]
    non_empty_bins.sort(key=lambda b: (-b.count, sorted(b.consumers)))

    shards: list[_DesiredShard] = []
    for idx, b in enumerate(non_empty_bins):
        shards.append(
            _DesiredShard(
                spec=spec,
                shard_index=idx,
                name=spec.reservation_name(prefix, shard_index=idx),
                count=b.count,
                consumer_projects=frozenset(b.consumers),
            ))
    return shards


def _is_scale_down_blocked(
    current_count: int,
    target_count: int,
    config: Config,
) -> tuple[bool, float]:
    """Evaluate the percentage scale-down safety guard.

    Returns:
        (is_blocked, drop_percent)
    """
    drop = current_count - target_count
    if drop <= 0 or current_count <= 0:
        return False, 0.0
    drop_pct = (drop / current_count) * 100.0
    if config.force_scale_down:
        return False, drop_pct
    if drop >= config.scale_down_guard_min_drop and drop_pct > config.max_scale_down_percent:
        return True, drop_pct
    return False, drop_pct


def build_reconciliation_plan(
    usage: dict[ReservationSpec, UsageDemand],
    existing_reservations: list[ExistingReservation],
    central_project_number: str,
    config: Config,
) -> list[ReconciliationAction]:
    """Compute an ordered, safety-checked reconciliation plan.

    Enforces:
      - Unmanaged & commitment-attached reservation deduction (respecting share scope).
      - Maximal grouping & minimal sharding (<= 1,000 VMs & <= 100 consumers per reservation).
      - 100-reservation limit enforcement (per unique shared SKU and per zone).
      - Reconcile mode: 'grow_only' (strictly additive) vs 'grow_and_shrink' (full sync).
      - Scale-down percentage safety guardrail (default 10%, in 'grow_and_shrink' mode).
    """
    grow_only = config.reconcile_mode == ReconcileMode.GROW_ONLY

    managed_by_key: dict[tuple[str, str], ExistingReservation] = {}
    unmanaged_eligible_by_spec: dict[
        ReservationSpec, list[ExistingReservation]] = defaultdict(list)
    unmanaged_count_by_zone: dict[str, int] = defaultdict(int)
    unmanaged_shared_by_spec: dict[ReservationSpec, int] = defaultdict(int)

    for res in existing_reservations:
        if res.status not in _ACTIVE_RESERVATION_STATUSES:
            continue
        if res.is_managed:
            managed_by_key[(res.zone, res.name)] = res
        else:
            unmanaged_count_by_zone[res.zone] += 1
            if not res.specific_reservation_required:
                unmanaged_eligible_by_spec[res.spec].append(res)
                if res.share_type == "SPECIFIC_PROJECTS":
                    unmanaged_shared_by_spec[res.spec] += 1

    desired_by_key: dict[tuple[str, str], _DesiredShard] = {}
    limit_exceeded_actions: list[ReconciliationAction] = []

    # 1. Compute net demand and minimal shards for every active ReservationSpec.
    for spec in sorted(usage.keys(),
                       key=lambda s: (s.zone, s.machine_type, s.fingerprint())):
        demand = usage[spec]
        remaining, consumers = _deduct_unmanaged_capacity(
            demand=demand,
            unmanaged_for_spec=unmanaged_eligible_by_spec.get(spec, []),
            central_project_number=central_project_number,
        )
        if not remaining:
            continue

        base_managed_count = sum(remaining.values())
        extra_count, matched_patterns = compute_extra_capacity(
            spec.machine_type,
            base_managed_count,
            config.extra_capacity,
        )
        effective_remaining = _apply_extra_capacity_to_remaining(
            remaining, extra_count)
        if extra_count > 0:
            log_event(
                logger,
                logging.DEBUG,
                "extra_capacity_applied",
                (f"Applying +{extra_count} extra capacity for "
                 f"{spec.machine_type} in {spec.zone} "
                 f"(base={base_managed_count}, "
                 f"target={base_managed_count + extra_count})"),
                zone=spec.zone,
                machine_type=spec.machine_type,
                base_count=base_managed_count,
                extra_count=extra_count,
                target_count=base_managed_count + extra_count,
                matched_patterns=matched_patterns,
            )

        shards = _pack_into_minimal_shards(
            spec=spec,
            remaining_by_project=effective_remaining,
            consumer_projects=consumers,
            central_project_number=central_project_number,
            prefix=config.reservation_prefix,
        )
        if extra_count > 0:
            extra_note = (f" (includes +{extra_count} extra capacity)"
                          if len(shards) == 1 else
                          f" (spec includes +{extra_count} extra capacity "
                          f"across {len(shards)} shards)")
            for shard in shards:
                shard.extra_capacity_note = extra_note

        # Enforce GCP's hard limit of 100 shared reservations per unique VM properties.
        existing_unmanaged_shared = unmanaged_shared_by_spec.get(spec, 0)
        shared_headroom = max(
            0, MAX_SHARED_RESERVATIONS_PER_SPEC - existing_unmanaged_shared)
        shared_used = 0

        for shard in shards:
            if shard.share_type == "SPECIFIC_PROJECTS":
                if shared_used >= shared_headroom:
                    reason = (
                        f"Exceeds GCP limit of {MAX_SHARED_RESERVATIONS_PER_SPEC} shared "
                        f"reservations for spec {spec.machine_type} in {spec.zone} "
                        f"(existing unmanaged shared={existing_unmanaged_shared}, "
                        f"planned managed shared={shared_used + 1}).")
                    log_event(
                        logger,
                        logging.ERROR,
                        "reservation_limit_exceeded",
                        reason,
                        limit_type="max_shared_reservations_per_spec",
                        limit=MAX_SHARED_RESERVATIONS_PER_SPEC,
                        zone=spec.zone,
                        reservation_name=shard.name,
                        machine_type=spec.machine_type,
                        uncovered_vm_count=shard.count,
                        existing_unmanaged_shared=existing_unmanaged_shared,
                    )
                    limit_exceeded_actions.append(
                        ReconciliationAction(
                            action_type=ActionType.SKIP_LIMIT_EXCEEDED,
                            zone=spec.zone,
                            reservation_name=shard.name,
                            spec=spec,
                            current_count=0,
                            target_count=shard.count,
                            target_share_type=shard.share_type,
                            consumer_projects=shard.consumer_projects,
                            reason=reason,
                        ))
                    continue
                shared_used += 1

            desired_by_key[(spec.zone, shard.name)] = shard

    # 2. Diff desired managed reservations vs existing managed reservations.
    creates_by_zone: dict[str, list[ReconciliationAction]] = defaultdict(list)
    resize_ups: list[ReconciliationAction] = []
    resize_downs: list[ReconciliationAction] = []
    share_adds: list[ReconciliationAction] = []
    share_removes: list[ReconciliationAction] = []
    deletes_by_zone: dict[str, list[ReconciliationAction]] = defaultdict(list)
    safety_blocked_actions: list[ReconciliationAction] = []
    retained_managed_by_zone: dict[str, int] = defaultdict(int)

    # 2a. Handle desired reservations (CREATE or UPDATE existing).
    for key, shard in desired_by_key.items():
        existing = managed_by_key.get(key)
        if existing is None:
            creates_by_zone[shard.spec.zone].append(
                ReconciliationAction(
                    action_type=ActionType.CREATE,
                    zone=shard.spec.zone,
                    reservation_name=shard.name,
                    spec=shard.spec,
                    current_count=0,
                    target_count=shard.count,
                    target_share_type=shard.share_type,
                    consumer_projects=shard.consumer_projects,
                    reason=(f"Create managed {shard.share_type} reservation "
                            f"for {shard.count} VM(s)"
                            f"{shard.extra_capacity_note}."),
                ))
            continue

        retained_managed_by_zone[existing.zone] += 1
        scale_down_blocked = False

        # Count reconciliation
        if shard.count > existing.count:
            resize_ups.append(
                ReconciliationAction(
                    action_type=ActionType.RESIZE_UP,
                    zone=existing.zone,
                    reservation_name=existing.name,
                    spec=shard.spec,
                    current_count=existing.count,
                    target_count=shard.count,
                    reason=(f"Scale up from {existing.count} to {shard.count} "
                            f"VM(s){shard.extra_capacity_note}."),
                ))
        elif shard.count < existing.count:
            if grow_only:
                log_event(
                    logger,
                    logging.INFO,
                    "grow_only_shrink_skipped",
                    (f"Skipping scale-down of '{existing.name}' in {existing.zone} "
                     f"from {existing.count} to {shard.count} VM(s) (reconcile_mode=grow_only)."
                    ),
                    skipped_action="RESIZE_DOWN",
                    zone=existing.zone,
                    reservation_name=existing.name,
                    machine_type=shard.spec.machine_type,
                    current_count=existing.count,
                    target_count=shard.count,
                )
            else:
                blocked, drop_pct = _is_scale_down_blocked(
                    existing.count, shard.count, config)
                if blocked:
                    scale_down_blocked = True
                    reason = (
                        f"Scale-down of '{existing.name}' in {existing.zone} from {existing.count} "
                        f"to {shard.count} ({drop_pct:.1f}% reduction) exceeds guardrail "
                        f"max_scale_down_percent={config.max_scale_down_percent:.1f}%. "
                        f"Skipping scale-down; set force_scale_down=true to override."
                    )
                    safety_blocked_actions.append(
                        ReconciliationAction(
                            action_type=ActionType.SKIP_SAFETY_GUARD,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=shard.count,
                            drop_percent=drop_pct,
                            reason=reason,
                        ))
                else:
                    resize_downs.append(
                        ReconciliationAction(
                            action_type=ActionType.RESIZE_DOWN,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=shard.count,
                            drop_percent=drop_pct,
                            reason=(f"Scale down from {existing.count} to "
                                    f"{shard.count} VM(s) "
                                    f"({drop_pct:.1f}% reduction)"
                                    f"{shard.extra_capacity_note}."),
                        ))

        # Share-settings reconciliation
        current_consumers = existing.shared_project_numbers
        target_consumers = shard.consumer_projects
        to_add = target_consumers - current_consumers
        to_remove = current_consumers - target_consumers

        if existing.share_type != shard.share_type or to_add or to_remove:
            effective_target_count = (
                max(existing.count, shard.count) if grow_only else
                (existing.count if scale_down_blocked else shard.count))
            if grow_only or scale_down_blocked:
                # Never strip consumer projects in grow_only mode or while guarded.
                hold_label = ("reconcile_mode=grow_only"
                              if grow_only else "scale-down is guarded")
                if existing.share_type == "LOCAL" and shard.share_type == "SPECIFIC_PROJECTS":
                    share_adds.append(
                        ReconciliationAction(
                            action_type=ActionType.UPDATE_SHARING,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=effective_target_count,
                            current_share_type="LOCAL",
                            target_share_type="SPECIFIC_PROJECTS",
                            consumer_projects=target_consumers,
                            consumer_projects_to_add=target_consumers,
                            reason=
                            (f"Convert LOCAL to SPECIFIC_PROJECTS ({hold_label})."
                            ),
                        ))
                elif to_add:
                    share_adds.append(
                        ReconciliationAction(
                            action_type=ActionType.UPDATE_SHARING,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=effective_target_count,
                            current_share_type=existing.share_type,
                            target_share_type="SPECIFIC_PROJECTS",
                            consumer_projects=current_consumers | to_add,
                            consumer_projects_to_add=to_add,
                            reason=
                            (f"Add {len(to_add)} consumer project(s); removals withheld "
                             f"({hold_label})."),
                        ))
                if grow_only and (to_remove or
                                  (existing.share_type == "SPECIFIC_PROJECTS"
                                   and shard.share_type == "LOCAL")):
                    log_event(
                        logger,
                        logging.INFO,
                        "grow_only_shrink_skipped",
                        (f"Withholding consumer project removal on '{existing.name}' in "
                         f"{existing.zone} (reconcile_mode=grow_only)."),
                        skipped_action="REMOVE_SHARING",
                        zone=existing.zone,
                        reservation_name=existing.name,
                        machine_type=shard.spec.machine_type,
                        current_share_type=existing.share_type,
                        desired_share_type=shard.share_type,
                        consumer_projects_withheld=sorted(to_remove),
                    )
            else:
                if existing.share_type == "LOCAL" and shard.share_type == "SPECIFIC_PROJECTS":
                    share_adds.append(
                        ReconciliationAction(
                            action_type=ActionType.UPDATE_SHARING,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=shard.count,
                            current_share_type="LOCAL",
                            target_share_type="SPECIFIC_PROJECTS",
                            consumer_projects=target_consumers,
                            consumer_projects_to_add=target_consumers,
                            reason=
                            (f"Convert LOCAL reservation to SPECIFIC_PROJECTS with "
                             f"{len(target_consumers)} consumer project(s)."),
                        ))
                elif existing.share_type == "SPECIFIC_PROJECTS" and shard.share_type == "LOCAL":
                    share_removes.append(
                        ReconciliationAction(
                            action_type=ActionType.UPDATE_SHARING,
                            zone=existing.zone,
                            reservation_name=existing.name,
                            spec=shard.spec,
                            current_count=existing.count,
                            target_count=shard.count,
                            current_share_type="SPECIFIC_PROJECTS",
                            target_share_type="LOCAL",
                            consumer_projects=frozenset(),
                            consumer_projects_to_remove=current_consumers,
                            reason=
                            "Convert SPECIFIC_PROJECTS reservation back to LOCAL.",
                        ))
                else:
                    # Both are SPECIFIC_PROJECTS: split add vs remove for safe ordering.
                    if to_add:
                        share_adds.append(
                            ReconciliationAction(
                                action_type=ActionType.UPDATE_SHARING,
                                zone=existing.zone,
                                reservation_name=existing.name,
                                spec=shard.spec,
                                current_count=existing.count,
                                target_count=shard.count,
                                current_share_type="SPECIFIC_PROJECTS",
                                target_share_type="SPECIFIC_PROJECTS",
                                consumer_projects=target_consumers,
                                consumer_projects_to_add=to_add,
                                reason=
                                (f"Add {len(to_add)} consumer project(s) to shared reservation."
                                ),
                            ))
                    if to_remove:
                        share_removes.append(
                            ReconciliationAction(
                                action_type=ActionType.UPDATE_SHARING,
                                zone=existing.zone,
                                reservation_name=existing.name,
                                spec=shard.spec,
                                current_count=existing.count,
                                target_count=shard.count,
                                current_share_type="SPECIFIC_PROJECTS",
                                target_share_type="SPECIFIC_PROJECTS",
                                consumer_projects=target_consumers,
                                consumer_projects_to_remove=to_remove,
                                reason=
                                (f"Remove {len(to_remove)} unused consumer project(s) "
                                 f"from shared reservation."),
                            ))

    # 2b. Handle existing managed reservations with zero desired usage (DELETE or GUARD).
    for key, existing in sorted(managed_by_key.items()):
        if key in desired_by_key:
            continue
        if grow_only:
            retained_managed_by_zone[existing.zone] += 1
            log_event(
                logger,
                logging.INFO,
                "grow_only_shrink_skipped",
                (f"Skipping deletion of unused managed reservation '{existing.name}' in "
                 f"{existing.zone} ({existing.count} -> 0 VM(s), reconcile_mode=grow_only)."
                ),
                skipped_action="DELETE",
                zone=existing.zone,
                reservation_name=existing.name,
                machine_type=existing.spec.machine_type,
                current_count=existing.count,
                target_count=0,
            )
            continue

        blocked, drop_pct = _is_scale_down_blocked(existing.count, 0, config)
        if blocked:
            retained_managed_by_zone[existing.zone] += 1
            reason = (
                f"Deletion of '{existing.name}' in {existing.zone} ({existing.count} -> 0, "
                f"100.0% reduction) exceeds guardrail "
                f"max_scale_down_percent={config.max_scale_down_percent:.1f}%. "
                f"Skipping deletion; set force_scale_down=true to override.")
            safety_blocked_actions.append(
                ReconciliationAction(
                    action_type=ActionType.SKIP_SAFETY_GUARD,
                    zone=existing.zone,
                    reservation_name=existing.name,
                    spec=existing.spec,
                    current_count=existing.count,
                    target_count=0,
                    drop_percent=drop_pct,
                    reason=reason,
                ))
        else:
            deletes_by_zone[existing.zone].append(
                ReconciliationAction(
                    action_type=ActionType.DELETE,
                    zone=existing.zone,
                    reservation_name=existing.name,
                    spec=existing.spec,
                    current_count=existing.count,
                    target_count=0,
                    drop_percent=drop_pct,
                    reason=
                    f"Delete unused managed reservation ({existing.count} -> 0 VM(s)).",
                ))

    # 3. Enforce per-zone 100-reservation limit & determine safe delete-before-create ordering.
    all_zones = sorted(
        set(unmanaged_count_by_zone.keys()) |
        set(retained_managed_by_zone.keys()) | set(creates_by_zone.keys()) |
        set(deletes_by_zone.keys()))

    early_deletes: list[ReconciliationAction] = []
    late_deletes: list[ReconciliationAction] = []
    approved_creates: list[ReconciliationAction] = []

    for zone in all_zones:
        unmanaged_cnt = unmanaged_count_by_zone.get(zone, 0)
        retained_cnt = retained_managed_by_zone.get(zone, 0)
        zone_deletes = deletes_by_zone.get(zone, [])
        zone_creates = sorted(
            creates_by_zone.get(zone, []),
            key=lambda a: (-a.target_count, a.reservation_name),
        )

        baseline_after_deletes = unmanaged_cnt + retained_cnt
        baseline_before_deletes = baseline_after_deletes + len(zone_deletes)
        projected_total = baseline_after_deletes + len(zone_creates)

        headroom = max(
            0, config.max_reservations_per_zone - baseline_after_deletes)
        allowed_creates = zone_creates[:headroom]
        overflow_creates = zone_creates[headroom:]

        if overflow_creates:
            for skipped in overflow_creates:
                reason = (
                    f"Creating '{skipped.reservation_name}' in zone {zone} would exceed "
                    f"max_reservations_per_zone={config.max_reservations_per_zone} "
                    f"(baseline={baseline_after_deletes}, planned_creates={len(zone_creates)}). "
                    f"Skipping creation leaving {skipped.target_count} VM(s) unreserved."
                )
                log_event(
                    logger,
                    logging.ERROR,
                    "reservation_limit_exceeded",
                    reason,
                    limit_type="max_reservations_per_zone",
                    limit=config.max_reservations_per_zone,
                    zone=zone,
                    baseline_reservations=baseline_after_deletes,
                    projected_reservations=projected_total,
                    reservation_name=skipped.reservation_name,
                    machine_type=skipped.spec.machine_type,
                    uncovered_vm_count=skipped.target_count,
                )
                limit_exceeded_actions.append(
                    ReconciliationAction(
                        action_type=ActionType.SKIP_LIMIT_EXCEEDED,
                        zone=zone,
                        reservation_name=skipped.reservation_name,
                        spec=skipped.spec,
                        current_count=0,
                        target_count=skipped.target_count,
                        target_share_type=skipped.target_share_type,
                        consumer_projects=skipped.consumer_projects,
                        reason=reason,
                    ))
        elif (projected_total > 0 and projected_total >= int(
                config.max_reservations_per_zone * ZONE_LIMIT_WARNING_RATIO)):
            log_event(
                logger,
                logging.WARNING,
                "reservation_limit_approaching",
                (f"Zone {zone} projected reservation count ({projected_total}) is approaching "
                 f"limit ({config.max_reservations_per_zone})."),
                zone=zone,
                projected_reservations=projected_total,
                limit=config.max_reservations_per_zone,
            )

        approved_creates.extend(allowed_creates)

        # If creating before deleting would transiently breach the zone limit, delete first.
        if baseline_before_deletes + len(
                allowed_creates) > config.max_reservations_per_zone:
            early_deletes.extend(zone_deletes)
        else:
            late_deletes.extend(zone_deletes)

    # 4. Assemble deterministic execution order.
    return [
        *early_deletes,
        *approved_creates,
        *resize_ups,
        *share_adds,
        *resize_downs,
        *late_deletes,
        *share_removes,
        *safety_blocked_actions,
        *limit_exceeded_actions,
    ]
