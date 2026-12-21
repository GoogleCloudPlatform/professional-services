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
"""Unit tests for the pure reservation reconciliation engine."""

from __future__ import annotations

import io
import json

from reservation_manager.config import Config
from reservation_manager.logging_utils import configure_logging
from reservation_manager.models import ActionType, ReservationSpec, UsageDemand
from reservation_manager.reconciler import build_reconciliation_plan
from tests.conftest import make_existing_reservation

CENTRAL_NUM = "100000000001"


def test_groups_cross_project_usage_into_single_shared_reservation(
        base_config: Config) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    usage = {
        spec:
            UsageDemand(
                spec=spec,
                count_by_project={
                    CENTRAL_NUM: 2,
                    "200": 5,
                    "300": 3
                },
            )
    }

    actions = build_reconciliation_plan(usage, [], CENTRAL_NUM, base_config)
    assert len(actions) == 1
    action = actions[0]
    assert action.action_type == ActionType.CREATE
    assert action.target_count == 10
    assert action.target_share_type == "SPECIFIC_PROJECTS"
    # Central owner project must NOT be listed in consumer_projects
    assert action.consumer_projects == frozenset({"200", "300"})


def test_central_project_only_usage_creates_local_reservation(
        base_config: Config) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    usage = {spec: UsageDemand(spec=spec, count_by_project={CENTRAL_NUM: 4})}

    actions = build_reconciliation_plan(usage, [], CENTRAL_NUM, base_config)
    assert len(actions) == 1
    assert actions[0].action_type == ActionType.CREATE
    assert actions[0].target_count == 4
    assert actions[0].target_share_type == "LOCAL"
    assert actions[0].consumer_projects == frozenset()


def test_deducts_unmanaged_reservations_respecting_share_scope(
        base_config: Config) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    usage = {
        spec:
            UsageDemand(
                spec=spec,
                count_by_project={
                    CENTRAL_NUM: 2,
                    "200": 6,
                    "300": 4
                },
            )
    }
    existing = [
        # LOCAL unmanaged (4): can only cover central project's 2 VMs, NOT 200 or 300!
        make_existing_reservation(
            name="manual-local-res",
            spec=spec,
            count=4,
            share_type="LOCAL",
            is_managed=False,
        ),
        # Unmanaged shared ONLY with project 200 (6): fully covers project 200.
        make_existing_reservation(
            name="cud-proj-200",
            spec=spec,
            count=6,
            commitment="projects/central/regions/us-central1/commitments/cud-1",
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
            is_managed=False,
        ),
        # Unmanaged specific_reservation_required=True: MUST be ignored for ANY_RESERVATION usage!
        make_existing_reservation(
            name="targeted-res",
            spec=spec,
            count=10,
            specific_reservation_required=True,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"300"}),
            is_managed=False,
        ),
    ]

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM,
                                        base_config)
    assert len(actions) == 1
    assert actions[0].action_type == ActionType.CREATE
    assert actions[0].target_count == 4
    assert actions[0].target_share_type == "SPECIFIC_PROJECTS"
    # Only project 300 still needs coverage (200 was exclusively covered by cud-proj-200).
    assert actions[0].consumer_projects == frozenset({"300"})


def test_unmanaged_shared_pool_overlap_keeps_all_pool_consumers_shared(
    base_config: Config,) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    usage = {
        spec: UsageDemand(spec=spec, count_by_project={
            "200": 4,
            "300": 4
        })
    }
    existing = [
        make_existing_reservation(
            name="unmanaged-shared-pool",
            spec=spec,
            count=4,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200", "300"}),
            is_managed=False,
        ),
    ]

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM,
                                        base_config)
    assert len(actions) == 1
    assert actions[0].target_count == 4
    # Both 200 and 300 share the unmanaged pool, so both must be able to consume the managed one.
    assert actions[0].consumer_projects == frozenset({"200", "300"})


def test_scale_up_and_scale_down_within_10_percent_guardrail(
        base_config: Config) -> None:
    spec_up = ReservationSpec(zone="us-central1-a",
                              machine_type="n2-standard-4")
    spec_down_ok = ReservationSpec(zone="us-central1-a",
                                   machine_type="n2-standard-8")
    spec_down_blocked = ReservationSpec(zone="us-central1-a",
                                        machine_type="n2-standard-16")

    existing = [
        make_existing_reservation(
            name=spec_up.reservation_name("auto-res-"),
            spec=spec_up,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
        make_existing_reservation(
            name=spec_down_ok.reservation_name("auto-res-"),
            spec=spec_down_ok,
            count=20,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
        make_existing_reservation(
            name=spec_down_blocked.reservation_name("auto-res-"),
            spec=spec_down_blocked,
            count=20,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200", "300"}),
        ),
    ]

    usage = {
        # 10 -> 15 (scale up)
        spec_up:
            UsageDemand(spec=spec_up, count_by_project={"200": 15}),
        # 20 -> 18 (10.0% drop -> allowed by default 10% guardrail)
        spec_down_ok:
            UsageDemand(spec=spec_down_ok, count_by_project={"200": 18}),
        # 20 -> 17 (15.0% drop > 10% -> blocked! And consumer 300 removal must be withheld)
        spec_down_blocked:
            UsageDemand(spec=spec_down_blocked, count_by_project={"200": 17}),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM,
                                        base_config)
    by_name = {a.reservation_name: a for a in actions}

    assert by_name[spec_up.reservation_name(
        "auto-res-")].action_type == ActionType.RESIZE_UP
    assert by_name[spec_up.reservation_name("auto-res-")].target_count == 15

    assert by_name[spec_down_ok.reservation_name(
        "auto-res-")].action_type == ActionType.RESIZE_DOWN
    assert by_name[spec_down_ok.reservation_name(
        "auto-res-")].target_count == 18

    blocked_actions = [
        a for a in actions
        if a.reservation_name == spec_down_blocked.reservation_name("auto-res-")
    ]
    assert len(blocked_actions) == 1
    assert blocked_actions[0].action_type == ActionType.SKIP_SAFETY_GUARD
    assert blocked_actions[0].drop_percent == 15.0


def test_delete_at_zero_usage_respects_min_drop_and_guardrail(
        base_config: Config) -> None:
    spec_small = ReservationSpec(zone="us-central1-a",
                                 machine_type="n2-standard-4")
    spec_large = ReservationSpec(zone="us-central1-a",
                                 machine_type="n2-standard-8")

    existing = [
        # count=1 < scale_down_guard_min_drop(2) -> allowed to delete when usage hits 0
        make_existing_reservation(
            name=spec_small.reservation_name("auto-res-"),
            spec=spec_small,
            count=1,
            share_type="LOCAL",
        ),
        # count=10 >= 2 and 100% > 10% -> blocked by safety guard
        make_existing_reservation(
            name=spec_large.reservation_name("auto-res-"),
            spec=spec_large,
            count=10,
            share_type="LOCAL",
        ),
    ]

    actions = build_reconciliation_plan({}, existing, CENTRAL_NUM, base_config)
    by_name = {a.reservation_name: a for a in actions}
    assert by_name[spec_small.reservation_name(
        "auto-res-")].action_type == ActionType.DELETE
    assert (by_name[spec_large.reservation_name("auto-res-")].action_type ==
            ActionType.SKIP_SAFETY_GUARD)

    # With force_scale_down=True, both are deleted.
    forced_cfg = base_config.with_overrides({"force_scale_down": True})
    forced_actions = build_reconciliation_plan({}, existing, CENTRAL_NUM,
                                               forced_cfg)
    assert all(a.action_type == ActionType.DELETE for a in forced_actions)
    assert len(forced_actions) == 2


def test_sharing_transitions_local_and_specific_projects(
        base_config: Config) -> None:
    spec_l2s = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-2")
    spec_s2l = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-4")
    spec_diff = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-8")

    existing = [
        make_existing_reservation(
            name=spec_l2s.reservation_name("auto-res-"),
            spec=spec_l2s,
            count=5,
            share_type="LOCAL",
        ),
        make_existing_reservation(
            name=spec_s2l.reservation_name("auto-res-"),
            spec=spec_s2l,
            count=5,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
        make_existing_reservation(
            name=spec_diff.reservation_name("auto-res-"),
            spec=spec_diff,
            count=5,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200", "300"}),
        ),
    ]
    usage = {
        spec_l2s:
            UsageDemand(spec=spec_l2s, count_by_project={"200": 5}),
        spec_s2l:
            UsageDemand(spec=spec_s2l, count_by_project={CENTRAL_NUM: 5}),
        spec_diff:
            UsageDemand(spec=spec_diff, count_by_project={
                "200": 2,
                "400": 3
            }),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM,
                                        base_config)
    assert all(a.action_type == ActionType.UPDATE_SHARING for a in actions)

    l2s = [
        a for a in actions
        if a.reservation_name == spec_l2s.reservation_name("auto-res-")
    ][0]
    assert l2s.current_share_type == "LOCAL"
    assert l2s.target_share_type == "SPECIFIC_PROJECTS"
    assert l2s.consumer_projects_to_add == frozenset({"200"})

    s2l = [
        a for a in actions
        if a.reservation_name == spec_s2l.reservation_name("auto-res-")
    ][0]
    assert s2l.current_share_type == "SPECIFIC_PROJECTS"
    assert s2l.target_share_type == "LOCAL"

    diff_actions = [
        a for a in actions
        if a.reservation_name == spec_diff.reservation_name("auto-res-")
    ]
    assert len(diff_actions) == 2
    assert diff_actions[0].consumer_projects_to_add == frozenset({"400"})
    assert diff_actions[1].consumer_projects_to_remove == frozenset({"300"})


def test_minimal_bin_packed_sharding_for_over_1000_vms_and_100_projects(
    base_config: Config,) -> None:
    # 125 consumer projects with 10 VMs each = 1,250 VMs -> needs only 2 shards
    # (100 projects / 1,000 VMs in shard 0, 25 projects / 250 VMs in shard 1),
    # plus 50 VMs in central owner project piggybacking onto shard 1 -> still only 2 shards!
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    counts = {f"{2000 + i}": 10 for i in range(125)}
    counts[CENTRAL_NUM] = 50
    usage = {spec: UsageDemand(spec=spec, count_by_project=counts)}

    actions = build_reconciliation_plan(usage, [], CENTRAL_NUM, base_config)
    creates = [a for a in actions if a.action_type == ActionType.CREATE]
    assert len(creates) == 2
    assert sum(a.target_count for a in creates) == 1300
    assert all(a.target_count <= 1000 for a in creates)
    assert all(len(a.consumer_projects) <= 100 for a in creates)
    assert creates[0].reservation_name == spec.reservation_name("auto-res-",
                                                                shard_index=0)
    assert creates[1].reservation_name == spec.reservation_name("auto-res-",
                                                                shard_index=1)


def test_per_zone_100_reservation_limit_prioritizes_largest_and_logs_error(
    base_config: Config,) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    cfg = base_config.with_overrides({"max_reservations_per_zone": 3})

    # 1 unmanaged reservation already in zone -> headroom for only 2 new managed reservations
    existing = [
        make_existing_reservation(
            name="unmanaged-1",
            zone="us-central1-a",
            machine_type="c2-standard-4",
            count=2,
            is_managed=False,
        )
    ]

    spec_small = ReservationSpec(zone="us-central1-a",
                                 machine_type="n2-standard-2")
    spec_med = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-4")
    spec_big = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-8")

    usage = {
        spec_small: UsageDemand(spec=spec_small, count_by_project={"200": 1}),
        spec_med: UsageDemand(spec=spec_med, count_by_project={"200": 5}),
        spec_big: UsageDemand(spec=spec_big, count_by_project={"200": 20}),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)
    creates = [a for a in actions if a.action_type == ActionType.CREATE]
    skipped = [
        a for a in actions if a.action_type == ActionType.SKIP_LIMIT_EXCEEDED
    ]

    assert [a.spec.machine_type for a in creates
           ] == ["n2-standard-8", "n2-standard-4"]
    assert len(skipped) == 1
    assert skipped[0].spec.machine_type == "n2-standard-2"

    log_events = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    limit_logs = [
        e for e in log_events if e.get("event") == "reservation_limit_exceeded"
    ]
    assert len(limit_logs) == 1
    assert limit_logs[0]["severity"] == "ERROR"
    assert limit_logs[0]["limit_type"] == "max_reservations_per_zone"
    assert limit_logs[0]["uncovered_vm_count"] == 1


def test_zone_approaching_80_percent_limit_emits_warning_log(
        base_config: Config) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    cfg = base_config.with_overrides({"max_reservations_per_zone": 5})
    usage = {
        ReservationSpec(zone="us-central1-a",
                        machine_type=f"n2-standard-{2**i}"):
            UsageDemand(
                spec=ReservationSpec(zone="us-central1-a",
                                     machine_type=f"n2-standard-{2**i}"),
                count_by_project={"200": 2},
            ) for i in range(1, 5)  # 4 / 5 = 80%
    }

    actions = build_reconciliation_plan(usage, [], CENTRAL_NUM, cfg)
    assert len(actions) == 4
    log_events = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    warn_logs = [
        e for e in log_events
        if e.get("event") == "reservation_limit_approaching"
    ]
    assert len(warn_logs) == 1
    assert warn_logs[0]["severity"] == "WARNING"
    assert warn_logs[0]["projected_reservations"] == 4


def test_delete_ordered_before_create_when_zone_is_at_capacity(
        base_config: Config) -> None:
    cfg = base_config.with_overrides({"max_reservations_per_zone": 2})

    old_spec = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-2")
    keep_spec = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-4")
    new_spec = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-8")

    existing = [
        make_existing_reservation(
            name=old_spec.reservation_name("auto-res-"),
            spec=old_spec,
            count=1,
            share_type="LOCAL",
        ),
        make_existing_reservation(
            name=keep_spec.reservation_name("auto-res-"),
            spec=keep_spec,
            count=5,
            share_type="LOCAL",
        ),
    ]
    usage = {
        keep_spec:
            UsageDemand(spec=keep_spec, count_by_project={CENTRAL_NUM: 5}),
        new_spec:
            UsageDemand(spec=new_spec, count_by_project={CENTRAL_NUM: 3}),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)
    assert [a.action_type for a in actions
           ] == [ActionType.DELETE, ActionType.CREATE]


def test_per_spec_100_shared_reservation_limit_emits_error_and_skips(
    base_config: Config,) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-4")
    # 100 existing unmanaged shared reservations for this exact spec (shared with project 999 only)
    existing = [
        make_existing_reservation(
            name=f"unmanaged-shared-{i}",
            spec=spec,
            count=1,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"999"}),
            is_managed=False,
        ) for i in range(100)
    ]
    # Consumer project 200 cannot use those 100 reservations, so reconciler wants a new shared one
    usage = {spec: UsageDemand(spec=spec, count_by_project={"200": 5})}

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM,
                                        base_config)
    assert len(actions) == 1
    assert actions[0].action_type == ActionType.SKIP_LIMIT_EXCEEDED

    log_events = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    limit_logs = [
        e for e in log_events if e.get("event") == "reservation_limit_exceeded"
    ]
    assert len(limit_logs) == 1
    assert limit_logs[0]["limit_type"] == "max_shared_reservations_per_spec"


def test_grow_only_allows_create_resize_up_and_share_adds_while_blocking_shrink_and_delete(
        base_config: Config) -> None:
    log_buf = io.StringIO()
    configure_logging("INFO", stream=log_buf)

    # Even with force_scale_down=True, grow_only must never shrink, delete, or remove shares.
    cfg = base_config.with_overrides({
        "reconcile_mode": "grow_only",
        "force_scale_down": True,
    })

    spec_create = ReservationSpec(zone="us-central1-a",
                                  machine_type="n2-standard-2")
    spec_grow = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-4")
    spec_shrink = ReservationSpec(zone="us-central1-a",
                                  machine_type="n2-standard-8")
    spec_delete = ReservationSpec(zone="us-central1-a",
                                  machine_type="n2-standard-16")
    spec_local_to_shared = ReservationSpec(zone="us-central1-a",
                                           machine_type="c2-standard-4")
    spec_shared_to_local = ReservationSpec(zone="us-central1-a",
                                           machine_type="c2-standard-8")

    existing = [
        # Count grows (10 -> 15) AND project 300 stops while project 400 joins.
        make_existing_reservation(
            name=spec_grow.reservation_name("auto-res-"),
            spec=spec_grow,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200", "300"}),
        ),
        # Count shrinks (10 -> 9, small drop that grow_and_shrink would allow).
        make_existing_reservation(
            name=spec_shrink.reservation_name("auto-res-"),
            spec=spec_shrink,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200", "300"}),
        ),
        # Usage drops to 0 (count=1, which grow_and_shrink would delete).
        make_existing_reservation(
            name=spec_delete.reservation_name("auto-res-"),
            spec=spec_delete,
            count=1,
            share_type="LOCAL",
        ),
        # LOCAL -> SPECIFIC_PROJECTS with count unchanged.
        make_existing_reservation(
            name=spec_local_to_shared.reservation_name("auto-res-"),
            spec=spec_local_to_shared,
            count=5,
            share_type="LOCAL",
        ),
        # SPECIFIC_PROJECTS -> LOCAL (consumer 200 stopped, only central left).
        make_existing_reservation(
            name=spec_shared_to_local.reservation_name("auto-res-"),
            spec=spec_shared_to_local,
            count=5,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
        ),
    ]

    usage = {
        spec_create:
            UsageDemand(spec=spec_create, count_by_project={"200": 3}),
        spec_grow:
            UsageDemand(spec=spec_grow, count_by_project={
                "200": 8,
                "400": 7
            }),
        spec_shrink:
            UsageDemand(spec=spec_shrink, count_by_project={"200": 9}),
        spec_local_to_shared:
            UsageDemand(
                spec=spec_local_to_shared,
                count_by_project={
                    CENTRAL_NUM: 2,
                    "500": 3
                },
            ),
        spec_shared_to_local:
            UsageDemand(spec=spec_shared_to_local,
                        count_by_project={CENTRAL_NUM: 5}),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)

    action_types = {a.action_type for a in actions}
    assert ActionType.RESIZE_DOWN not in action_types
    assert ActionType.DELETE not in action_types
    assert ActionType.SKIP_SAFETY_GUARD not in action_types

    creates = [a for a in actions if a.action_type == ActionType.CREATE]
    assert len(creates) == 1
    assert creates[0].spec == spec_create
    assert creates[0].target_count == 3

    resize_ups = [a for a in actions if a.action_type == ActionType.RESIZE_UP]
    assert len(resize_ups) == 1
    assert resize_ups[0].spec == spec_grow
    assert resize_ups[0].current_count == 10
    assert resize_ups[0].target_count == 15

    share_updates = [
        a for a in actions if a.action_type == ActionType.UPDATE_SHARING
    ]
    assert len(share_updates) == 2
    by_spec = {a.spec: a for a in share_updates}

    # spec_grow adds 400 and withholds removal of 300, keeping target_count=15
    assert by_spec[spec_grow].consumer_projects_to_add == frozenset({"400"})
    assert by_spec[spec_grow].consumer_projects_to_remove == frozenset()
    assert by_spec[spec_grow].consumer_projects == frozenset(
        {"200", "300", "400"})
    assert by_spec[spec_grow].target_count == 15

    # spec_local_to_shared converts LOCAL -> SPECIFIC_PROJECTS cleanly
    assert by_spec[spec_local_to_shared].current_share_type == "LOCAL"
    assert by_spec[
        spec_local_to_shared].target_share_type == "SPECIFIC_PROJECTS"
    assert by_spec[spec_local_to_shared].consumer_projects_to_add == frozenset(
        {"500"})

    # Verify INFO grow_only_shrink_skipped events were emitted (no WARNING/ERROR)
    log_events = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    assert all(e["severity"] == "INFO" for e in log_events)
    skipped_events = [
        e for e in log_events if e.get("event") == "grow_only_shrink_skipped"
    ]
    skipped_actions = {e["skipped_action"] for e in skipped_events}
    assert skipped_actions == {"RESIZE_DOWN", "DELETE", "REMOVE_SHARING"}


def test_grow_only_counts_retained_zero_usage_reservations_toward_zone_limit(
        base_config: Config) -> None:
    cfg = base_config.with_overrides({
        "reconcile_mode": "grow_only",
        "max_reservations_per_zone": 2,
    })
    stale_spec = ReservationSpec(zone="us-central1-a",
                                 machine_type="n2-standard-4")
    keep_spec = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-8")
    new_spec = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-16")

    # 2 existing reservations in zone (stale_spec has 0 demand, but grow_only keeps it!)
    existing = [
        make_existing_reservation(
            name=stale_spec.reservation_name("auto-res-"),
            spec=stale_spec,
            count=1,
            share_type="LOCAL",
        ),
        make_existing_reservation(
            name=keep_spec.reservation_name("auto-res-"),
            spec=keep_spec,
            count=5,
            share_type="LOCAL",
        ),
    ]
    usage = {
        keep_spec:
            UsageDemand(spec=keep_spec, count_by_project={CENTRAL_NUM: 5}),
        new_spec:
            UsageDemand(spec=new_spec, count_by_project={CENTRAL_NUM: 3}),
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)
    # stale_spec is retained in grow_only mode -> zone is at 2/2 -> SKIP_LIMIT_EXCEEDED
    assert len(actions) == 1
    assert actions[0].action_type == ActionType.SKIP_LIMIT_EXCEEDED
    assert actions[0].spec == new_spec


def test_extra_capacity_percent_min_max_and_default_floor(
        base_config: Config) -> None:
    log_buf = io.StringIO()
    configure_logging("DEBUG", stream=log_buf)

    cfg = base_config.with_overrides({
        "extra_capacity": {
            "^e2-": {
                "percent": 10.0,
                "maximum_extra": 2,
                "minimum_extra": 0,
            },
            "^n2-": {
                "percent": 5.0,
                "maximum_extra": 5,
                "minimum_extra": 1,
            },
        }
    })

    e2_small = ReservationSpec(zone="us-central1-a",
                               machine_type="e2-standard-2")
    e2_mid = ReservationSpec(zone="us-central1-a", machine_type="e2-standard-4")
    e2_big = ReservationSpec(zone="us-central1-a", machine_type="e2-standard-8")
    n2_small = ReservationSpec(zone="us-central1-a",
                               machine_type="n2-standard-4")
    n2_big = ReservationSpec(zone="us-central1-a", machine_type="n2-standard-8")
    c3_unmatched = ReservationSpec(zone="us-central1-a",
                                   machine_type="c3-standard-4")

    usage = {
        # floor(5 * 10%) = 0, min=0 -> 5 + 0 = 5
        e2_small:
            UsageDemand(spec=e2_small, count_by_project={"200": 5}),
        # floor(15 * 10%) = 1 -> 15 + 1 = 16
        e2_mid:
            UsageDemand(spec=e2_mid, count_by_project={"200": 15}),
        # floor(50 * 10%) = 5, capped at max=2 -> 50 + 2 = 52
        e2_big:
            UsageDemand(spec=e2_big, count_by_project={"200": 50}),
        # floor(5 * 5%) = 0, raised to min=1 -> 5 + 1 = 6
        n2_small:
            UsageDemand(spec=n2_small, count_by_project={"200": 5}),
        # floor(200 * 5%) = 10, capped at max=5 -> 200 + 5 = 205
        n2_big:
            UsageDemand(spec=n2_big, count_by_project={"200": 200}),
        # No matching regex -> 10 + 0 = 10
        c3_unmatched:
            UsageDemand(spec=c3_unmatched, count_by_project={"200": 10}),
    }

    actions = build_reconciliation_plan(usage, [], CENTRAL_NUM, cfg)
    by_mt = {a.spec.machine_type: a for a in actions}

    assert by_mt["e2-standard-2"].target_count == 5
    assert "extra capacity" not in by_mt["e2-standard-2"].reason
    assert by_mt["e2-standard-4"].target_count == 16
    assert "+1 extra capacity" in by_mt["e2-standard-4"].reason
    assert by_mt["e2-standard-8"].target_count == 52
    assert "+2 extra capacity" in by_mt["e2-standard-8"].reason
    assert by_mt["n2-standard-4"].target_count == 6
    assert "+1 extra capacity" in by_mt["n2-standard-4"].reason
    assert by_mt["n2-standard-8"].target_count == 205
    assert "+5 extra capacity" in by_mt["n2-standard-8"].reason
    assert by_mt["c3-standard-4"].target_count == 10

    log_events = [
        json.loads(line)
        for line in log_buf.getvalue().splitlines()
        if line.strip()
    ]
    applied_events = {
        e["machine_type"]: e
        for e in log_events
        if e.get("event") == "extra_capacity_applied"
    }
    assert set(applied_events.keys()) == {
        "e2-standard-4",
        "e2-standard-8",
        "n2-standard-4",
        "n2-standard-8",
    }
    assert applied_events["n2-standard-4"]["base_count"] == 5
    assert applied_events["n2-standard-4"]["extra_count"] == 1
    assert applied_events["n2-standard-4"]["target_count"] == 6


def test_extra_capacity_rounding_modes_and_exact_decimal_precision(
        base_config: Config) -> None:
    from reservation_manager.config import ExtraCapacityRule, RoundingMode
    from reservation_manager.reconciler import compute_extra_capacity

    floor_rule = ((
        "^e2-",
        ExtraCapacityRule(percent=10.0, rounding=RoundingMode.FLOOR),
    ),)
    round_rule = ((
        "^e2-",
        ExtraCapacityRule(percent=10.0, rounding=RoundingMode.ROUND),
    ),)
    ceil_rule = ((
        "^e2-",
        ExtraCapacityRule(percent=10.0, rounding=RoundingMode.CEIL),
    ),)

    # 4 * 10% = 0.4 -> floor=0, round=0, ceil=1
    assert compute_extra_capacity("e2-standard-4", 4, floor_rule)[0] == 0
    assert compute_extra_capacity("e2-standard-4", 4, round_rule)[0] == 0
    assert compute_extra_capacity("e2-standard-4", 4, ceil_rule)[0] == 1

    # 5 * 10% = 0.5 -> floor=0, round=1 (half-up), ceil=1
    assert compute_extra_capacity("e2-standard-4", 5, floor_rule)[0] == 0
    assert compute_extra_capacity("e2-standard-4", 5, round_rule)[0] == 1
    assert compute_extra_capacity("e2-standard-4", 5, ceil_rule)[0] == 1

    # 10 * 10% = 1.0 -> exact integer across all modes
    assert compute_extra_capacity("e2-standard-4", 10, floor_rule)[0] == 1
    assert compute_extra_capacity("e2-standard-4", 10, round_rule)[0] == 1
    assert compute_extra_capacity("e2-standard-4", 10, ceil_rule)[0] == 1

    # Exact Decimal avoids binary float drift (e.g. 100 * 29.0% == 29, not 28.999999999999996)
    precise_rule = ((
        "^e2-",
        ExtraCapacityRule(percent=29.0, rounding=RoundingMode.FLOOR),
    ),)
    assert compute_extra_capacity("e2-standard-4", 100, precise_rule)[0] == 29


def test_extra_capacity_multiple_matching_patterns_picks_largest_order_independently(
        base_config: Config) -> None:
    spec = ReservationSpec(zone="us-central1-a", machine_type="n2-highmem-8")
    usage = {spec: UsageDemand(spec=spec, count_by_project={"200": 40})}

    # Rule A gives floor(40 * 5%) = 2; Rule B gives floor(40 * 20%) = 8 -> 8 wins in any order.
    cfg_order_1 = base_config.with_overrides({
        "extra_capacity": {
            "^n2-": {
                "percent": 5.0,
                "maximum_extra": 5,
                "minimum_extra": 1,
            },
            "^n2-highmem-": {
                "percent": 20.0,
                "maximum_extra": 10,
                "minimum_extra": 1,
            },
        }
    })
    cfg_order_2 = base_config.with_overrides({
        "extra_capacity": {
            "^n2-highmem-": {
                "percent": 20.0,
                "maximum_extra": 10,
                "minimum_extra": 1,
            },
            "^n2-": {
                "percent": 5.0,
                "maximum_extra": 5,
                "minimum_extra": 1,
            },
        }
    })

    actions_1 = build_reconciliation_plan(usage, [], CENTRAL_NUM, cfg_order_1)
    actions_2 = build_reconciliation_plan(usage, [], CENTRAL_NUM, cfg_order_2)
    assert actions_1[0].target_count == 48
    assert actions_2[0].target_count == 48


def test_extra_capacity_applies_to_net_managed_demand_after_unmanaged_deduction(
        base_config: Config) -> None:
    cfg = base_config.with_overrides({
        "extra_capacity": {
            "^n2-": {
                "percent": 10.0,
                "maximum_extra": 5,
                "minimum_extra": 1,
            }
        }
    })

    spec_covered = ReservationSpec(zone="us-central1-a",
                                   machine_type="n2-standard-4")
    spec_partial = ReservationSpec(zone="us-central1-a",
                                   machine_type="n2-standard-8")

    # spec_covered: 10 running, 10 unmanaged -> net managed = 0 -> NO managed reservation
    # (even though minimum_extra=1).
    # spec_partial: 20 running, 10 unmanaged -> net managed = 10 -> extra = floor(10 * 10%) = 1
    # -> managed reservation = 11 (NOT 10 + floor(20 * 10%) = 12).
    usage = {
        spec_covered:
            UsageDemand(spec=spec_covered, count_by_project={"200": 10}),
        spec_partial:
            UsageDemand(spec=spec_partial, count_by_project={"200": 20}),
    }
    existing = [
        make_existing_reservation(
            name="cud-covered",
            spec=spec_covered,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
            is_managed=False,
        ),
        make_existing_reservation(
            name="cud-partial",
            spec=spec_partial,
            count=10,
            share_type="SPECIFIC_PROJECTS",
            shared_project_numbers=frozenset({"200"}),
            is_managed=False,
        ),
    ]

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)
    assert len(actions) == 1
    assert actions[0].spec == spec_partial
    assert actions[0].action_type == ActionType.CREATE
    assert actions[0].target_count == 11


def test_extra_capacity_respects_1000_vm_shard_limit_and_zero_usage_cleanup(
        base_config: Config) -> None:
    cfg = base_config.with_overrides({
        "extra_capacity": {
            "^n2-": {
                "percent": 5.0,
                "maximum_extra": 50,
                "minimum_extra": 1,
            }
        }
    })

    # 995 VMs + floor(995 * 5%) = 49 extra -> 1044 total -> 2 valid shards (<= 1000 each).
    spec_large = ReservationSpec(zone="us-central1-a",
                                 machine_type="n2-standard-4")
    spec_gone = ReservationSpec(zone="us-central1-a",
                                machine_type="n2-standard-2")
    existing = [
        # Existing managed reservation whose usage dropped to 0 -> must still
        # delete (count=1 < min_drop=2), NOT keep minimum_extra=1 alive!
        make_existing_reservation(
            name=spec_gone.reservation_name("auto-res-"),
            spec=spec_gone,
            count=1,
            share_type="LOCAL",
        ),
    ]
    usage = {
        spec_large:
            UsageDemand(spec=spec_large,
                        count_by_project={
                            "200": 600,
                            "300": 395
                        })
    }

    actions = build_reconciliation_plan(usage, existing, CENTRAL_NUM, cfg)
    creates = [a for a in actions if a.action_type == ActionType.CREATE]
    deletes = [a for a in actions if a.action_type == ActionType.DELETE]

    assert len(creates) == 2
    assert sum(a.target_count for a in creates) == 1044
    assert all(a.target_count <= 1000 for a in creates)
    assert all("across 2 shards" in a.reason for a in creates)
    assert len(deletes) == 1
    assert deletes[0].spec == spec_gone
