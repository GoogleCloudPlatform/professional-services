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
"""Unit tests for JSON-wrapped environment configuration loading and validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reservation_manager.config import CONFIG_ENV_VAR, Config, ConfigError


def test_from_env_defaults() -> None:
    raw = json.dumps({
        "cai_parent": "organizations/123456789012",
        "central_project_id": "central-reservations",
    })
    cfg = Config.from_env({CONFIG_ENV_VAR: raw})

    assert cfg.cai_parent == "organizations/123456789012"
    assert cfg.central_project_id == "central-reservations"
    assert cfg.reservation_prefix == "auto-res-"
    assert cfg.dry_run is True
    assert cfg.max_scale_down_percent == 10.0
    assert cfg.scale_down_guard_min_drop == 2
    assert cfg.force_scale_down is False
    assert cfg.max_reservations_per_zone == 100
    assert cfg.operation_timeout_seconds == 300
    assert cfg.project_include == (".*",)
    assert cfg.project_exclude == ()
    assert cfg.included_zones == (".*",)
    assert cfg.excluded_zones == ()
    assert cfg.excluded_machine_types == frozenset()
    assert cfg.log_level == "INFO"


def test_from_file_full_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "cai_parent": "folders/555555",
            "central_project_id": "central-res-01",
            "reservation_prefix": "mgr-",
            "dry_run": False,
            "max_scale_down_percent": 15.5,
            "scale_down_guard_min_drop": 3,
            "force_scale_down": True,
            "max_reservations_per_zone": 80,
            "operation_timeout_seconds": 600,
            "project_include": [r"^prod-.*", r"^shared-.*"],
            "project_exclude": [r".*-sandbox$", r".*-dev$"],
            "included_zones": [r"^us-central1-.*", r"^europe-west1-.*"],
            "excluded_zones": [r".*-b$"],
            "excluded_machine_types": ["e2-standard-2", "c3-*"],
            "log_level": "debug",
        }),
        encoding="utf-8",
    )

    cfg = Config.from_file(cfg_file)
    assert cfg.cai_parent == "folders/555555"
    assert cfg.dry_run is False
    assert cfg.max_scale_down_percent == 15.5
    assert cfg.scale_down_guard_min_drop == 3
    assert cfg.force_scale_down is True
    assert cfg.max_reservations_per_zone == 80
    assert cfg.operation_timeout_seconds == 600
    assert cfg.project_include == (r"^prod-.*", r"^shared-.*")
    assert cfg.project_exclude == (r".*-sandbox$", r".*-dev$")
    assert cfg.included_zones == (r"^us-central1-.*", r"^europe-west1-.*")
    assert cfg.excluded_zones == (r".*-b$",)
    assert cfg.excluded_machine_types == frozenset({"e2-standard-2", "c3-*"})
    assert cfg.log_level == "DEBUG"


def test_missing_env_var_raises() -> None:
    with pytest.raises(ConfigError, match=CONFIG_ENV_VAR):
        Config.from_env({})


def test_malformed_json_raises() -> None:
    with pytest.raises(ConfigError, match="Invalid JSON"):
        Config.from_env({CONFIG_ENV_VAR: "{bad-json"})


def test_non_object_json_raises() -> None:
    with pytest.raises(ConfigError, match="JSON object|decode to an object"):
        Config.from_env({CONFIG_ENV_VAR: '["not", "an", "object"]'})


def test_unknown_keys_rejected() -> None:
    raw = json.dumps({
        "cai_parent": "projects/my-proj",
        "central_project_id": "central-reservations",
        "unknown_typo_key": True,
    })
    with pytest.raises(ConfigError,
                       match="Unknown configuration keys: unknown_typo_key"):
        Config.from_env({CONFIG_ENV_VAR: raw})


@pytest.mark.parametrize(
    "bad_payload,expected_msg",
    [
        ({
            "cai_parent": "invalid/123",
            "central_project_id": "central-proj"
        }, "cai_parent"),
        ({
            "cai_parent": "organizations/123",
            "central_project_id": "BAD"
        }, "central_project_id"),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "reservation_prefix": "UPPER-",
            },
            "reservation_prefix",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "dry_run": "true",
            },
            "dry_run",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "max_scale_down_percent": 150,
            },
            "max_scale_down_percent",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "max_scale_down_percent": True,
            },
            "max_scale_down_percent",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "max_reservations_per_zone": 101,
            },
            "max_reservations_per_zone",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "log_level": "VERBOSE",
            },
            "log_level",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "included_zones": "us-central1-a",
            },
            "included_zones",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "included_zones": ["[unclosed"],
            },
            "included_zones",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "included_zones": [],
            },
            "included_zones",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "excluded_zones": ["(invalid"],
            },
            "excluded_zones",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_include": ".*",
            },
            "project_include",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_include": ["[unclosed"],
            },
            "project_include",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_include": [],
            },
            "project_include",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_exclude": ["(invalid"],
            },
            "project_exclude",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_exclude": [123],
            },
            "project_exclude",
        ),
        (
            {
                "cai_parent": "organizations/123",
                "central_project_id": "central-proj",
                "project_exclude": [""],
            },
            "project_exclude",
        ),
    ],
)
def test_validation_errors(bad_payload: dict, expected_msg: str) -> None:
    with pytest.raises(ConfigError, match=expected_msg):
        Config.from_dict(bad_payload)


def test_project_and_zone_regex_defaults_and_empty_exclude_override() -> None:
    cfg_default = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
    })
    assert cfg_default.project_include == (".*",)
    assert cfg_default.project_exclude == ()
    assert cfg_default.included_zones == (".*",)
    assert cfg_default.excluded_zones == ()

    cfg_custom = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
        "project_include": [r"^prod-.*", r"^shared-.*"],
        "project_exclude": [r".*-sandbox$"],
        "included_zones": [r"^europe-.*"],
        "excluded_zones": [r"-c$"],
    })
    assert cfg_custom.project_include == (r"^prod-.*", r"^shared-.*")
    assert cfg_custom.project_exclude == (r".*-sandbox$",)
    assert cfg_custom.included_zones == (r"^europe-.*",)
    assert cfg_custom.excluded_zones == (r"-c$",)

    # Empty list for exclude fields disables exclusion filters cleanly.
    cfg_cleared = cfg_custom.with_overrides({
        "project_exclude": [],
        "excluded_zones": []
    })
    assert cfg_cleared.project_exclude == ()
    assert cfg_cleared.excluded_zones == ()


def test_with_overrides(base_config: Config) -> None:
    updated = base_config.with_overrides({
        "dry_run": False,
        "max_scale_down_percent": 20,
        "force_scale_down": None
    })
    assert updated.dry_run is False
    assert updated.max_scale_down_percent == 20.0
    assert updated.force_scale_down is False
    assert updated.cai_parent == base_config.cai_parent


def test_with_overrides_rejects_unknown_keys(base_config: Config) -> None:
    with pytest.raises(ConfigError,
                       match="Unknown configuration override keys"):
        base_config.with_overrides({"bogus": 1})


def test_reconcile_mode_defaults_normalization_and_validation() -> None:
    from reservation_manager.config import ReconcileMode

    cfg_default = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
    })
    assert cfg_default.reconcile_mode == ReconcileMode.GROW_AND_SHRINK
    assert cfg_default.to_dict()["reconcile_mode"] == "grow_and_shrink"

    cfg_grow = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
        "reconcile_mode": "  GROW_ONLY ",
    })
    assert cfg_grow.reconcile_mode == ReconcileMode.GROW_ONLY
    assert cfg_grow.to_dict()["reconcile_mode"] == "grow_only"

    cfg_overridden = cfg_default.with_overrides({"reconcile_mode": "grow_only"})
    assert cfg_overridden.reconcile_mode == ReconcileMode.GROW_ONLY

    with pytest.raises(ConfigError, match="reconcile_mode"):
        Config.from_dict({
            "cai_parent": "organizations/123",
            "central_project_id": "central-proj",
            "reconcile_mode": "shrink_only",
        })

    with pytest.raises(ConfigError, match="reconcile_mode"):
        Config.from_dict({
            "cai_parent": "organizations/123",
            "central_project_id": "central-proj",
            "reconcile_mode": 123,
        })


def test_gke_defaults_when_omitted_and_roundtrip() -> None:
    cfg = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
    })
    assert cfg.gke.enabled is False
    assert cfg.gke.project_include == (".*",)
    assert cfg.gke.project_exclude == ()
    assert cfg.gke.included_zones == (".*",)
    assert cfg.gke.excluded_zones == ()
    assert cfg.gke.excluded_machine_types == frozenset()

    # Round-tripping to_dict() preserves gke.enabled=False.
    roundtripped = Config.from_dict(cfg.to_dict())
    assert roundtripped.gke.enabled is False
    assert roundtripped == cfg


def test_gke_enabled_defaults_when_section_present() -> None:
    cfg_empty_gke = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
        "gke": {},
    })
    assert cfg_empty_gke.gke.enabled is True
    assert cfg_empty_gke.gke.project_include == (".*",)
    assert cfg_empty_gke.gke.project_exclude == ()
    assert cfg_empty_gke.gke.included_zones == (".*",)
    assert cfg_empty_gke.gke.excluded_zones == ()
    assert cfg_empty_gke.gke.excluded_machine_types == frozenset()

    cfg_disabled = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
        "gke": {
            "enabled": False,
            "project_include": [r"^gke-prod-.*"],
        },
    })
    assert cfg_disabled.gke.enabled is False
    assert cfg_disabled.gke.project_include == (r"^gke-prod-.*",)


def test_gke_full_config_is_independent_of_gce_filters() -> None:
    cfg = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
        "project_include": [r"^vm-prod-.*"],
        "project_exclude": [r"-sandbox$"],
        "included_zones": [r"^us-central1-.*"],
        "excluded_zones": [r"-b$"],
        "excluded_machine_types": ["e2-*"],
        "gke": {
            "project_include": [r"^gke-prod-.*", r"^gke-shared-.*"],
            "project_exclude": [r"-dev$"],
            "included_zones": [r"^europe-west1-.*"],
            "excluded_zones": [r"-d$"],
            "excluded_machine_types": ["c3-*", "n2-standard-2"],
        },
    })
    assert cfg.project_include == (r"^vm-prod-.*",)
    assert cfg.excluded_machine_types == frozenset({"e2-*"})
    assert cfg.gke.enabled is True
    assert cfg.gke.project_include == (r"^gke-prod-.*", r"^gke-shared-.*")
    assert cfg.gke.project_exclude == (r"-dev$",)
    assert cfg.gke.included_zones == (r"^europe-west1-.*",)
    assert cfg.gke.excluded_zones == (r"-d$",)
    assert cfg.gke.excluded_machine_types == frozenset(
        {"c3-*", "n2-standard-2"})


@pytest.mark.parametrize(
    "gke_payload,expected_msg",
    [
        ("not-an-object", "Field 'gke' must be a JSON object"),
        ({
            "unknown_gke_key": True
        }, "Unknown configuration keys in 'gke'"),
        ({
            "enabled": "yes"
        }, "gke.enabled"),
        ({
            "project_include": []
        }, "gke.project_include"),
        ({
            "project_include": ["[invalid"]
        }, "gke.project_include"),
        ({
            "project_exclude": ["(invalid"]
        }, "gke.project_exclude"),
        ({
            "included_zones": []
        }, "gke.included_zones"),
        ({
            "included_zones": "us-central1-a"
        }, "gke.included_zones"),
        ({
            "excluded_zones": ["[invalid"]
        }, "gke.excluded_zones"),
        ({
            "excluded_machine_types": "c3-*"
        }, "gke.excluded_machine_types"),
        ({
            "excluded_machine_types": [""]
        }, "gke.excluded_machine_types"),
    ],
)
def test_gke_validation_errors(gke_payload, expected_msg: str) -> None:
    with pytest.raises(ConfigError, match=expected_msg):
        Config.from_dict({
            "cai_parent": "organizations/123",
            "central_project_id": "central-proj",
            "gke": gke_payload,
        })


def test_gke_with_overrides(base_config: Config) -> None:
    # Non-GKE override keeps GKE disabled.
    still_disabled = base_config.with_overrides({"dry_run": False})
    assert still_disabled.gke.enabled is False

    # Passing a gke override enables GKE by default and merges fields.
    enabled = base_config.with_overrides({
        "gke": {
            "project_include": [r"^gke-prod-.*"],
            "excluded_machine_types": ["c3-*"],
        }
    })
    assert enabled.gke.enabled is True
    assert enabled.gke.project_include == (r"^gke-prod-.*",)
    assert enabled.gke.excluded_machine_types == frozenset({"c3-*"})

    # Partial follow-up override preserves previous GKE fields.
    merged = enabled.with_overrides({"gke": {"excluded_zones": [r"-c$"]}})
    assert merged.gke.enabled is True
    assert merged.gke.project_include == (r"^gke-prod-.*",)
    assert merged.gke.excluded_zones == (r"-c$",)

    # Explicit enabled=False disables GKE.
    disabled = merged.with_overrides({"gke": {"enabled": False}})
    assert disabled.gke.enabled is False
    assert disabled.gke.project_include == (r"^gke-prod-.*",)

    with pytest.raises(ConfigError,
                       match="Unknown configuration override keys"):
        base_config.with_overrides({"gke": {"bogus": 1}})

    with pytest.raises(ConfigError, match="Field 'gke' must be a JSON object"):
        base_config.with_overrides({"gke": ["bad"]})


def test_extra_capacity_defaults_parsing_roundtrip_and_overrides(
        base_config: Config) -> None:
    from reservation_manager.config import ExtraCapacityRule, RoundingMode

    cfg_default = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
    })
    assert cfg_default.extra_capacity == ()
    assert cfg_default.to_dict()["extra_capacity"] == {}

    cfg = Config.from_dict({
        "cai_parent": "organizations/123",
        "central_project_id": "central-proj",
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
                "rounding": " CEIL ",
            },
            "^c3-": {
                "percent": 20,
                "rounding": "Round",
            },
        },
    })
    rules_by_pattern = dict(cfg.extra_capacity)
    assert rules_by_pattern["^e2-"] == ExtraCapacityRule(
        percent=10.0,
        minimum_extra=0,
        maximum_extra=2,
        rounding=RoundingMode.FLOOR,
    )
    assert rules_by_pattern["^n2-"] == ExtraCapacityRule(
        percent=5.0,
        minimum_extra=1,
        maximum_extra=5,
        rounding=RoundingMode.CEIL,
    )
    assert rules_by_pattern["^c3-"] == ExtraCapacityRule(
        percent=20.0,
        minimum_extra=0,
        maximum_extra=None,
        rounding=RoundingMode.ROUND,
    )
    assert Config.from_dict(cfg.to_dict()) == cfg

    # Non-extra_capacity override preserves rules; passing {} clears them.
    kept = cfg.with_overrides({"dry_run": False})
    assert kept.extra_capacity == cfg.extra_capacity

    replaced = base_config.with_overrides(
        {"extra_capacity": {
            "^n2d-": {
                "minimum_extra": 2
            }
        }})
    assert dict(replaced.extra_capacity)["^n2d-"] == ExtraCapacityRule(
        percent=0.0,
        minimum_extra=2,
        maximum_extra=None,
        rounding=RoundingMode.FLOOR,
    )
    cleared = replaced.with_overrides({"extra_capacity": {}})
    assert cleared.extra_capacity == ()


@pytest.mark.parametrize(
    "extra_payload,expected_msg",
    [
        (["not-an-object"], "Field 'extra_capacity' must be a JSON object"),
        ({
            "": {
                "percent": 10.0
            }
        }, "non-empty regex strings"),
        ({
            "[unclosed": {
                "percent": 10.0
            }
        }, "invalid regular expression"),
        ({
            "^e2-": "bad-rule"
        }, "must be a JSON object"),
        ({
            "^e2-": {
                "unknown_field": 1
            }
        }, "Unknown configuration keys"),
        ({
            "^e2-": {
                "percent": -1.0
            }
        }, "percent"),
        ({
            "^e2-": {
                "percent": True
            }
        }, "percent"),
        ({
            "^e2-": {
                "percent": float("inf")
            }
        }, "finite number"),
        ({
            "^e2-": {
                "minimum_extra": -1
            }
        }, "minimum_extra"),
        ({
            "^e2-": {
                "minimum_extra": 1.5
            }
        }, "minimum_extra"),
        ({
            "^e2-": {
                "maximum_extra": -1
            }
        }, "maximum_extra"),
        ({
            "^e2-": {
                "maximum_extra": True
            }
        }, "maximum_extra"),
        ({
            "^e2-": {
                "minimum_extra": 5,
                "maximum_extra": 2
            }
        }, "minimum_extra.*<=.*maximum_extra"),
        ({
            "^e2-": {
                "rounding": "truncate"
            }
        }, "rounding"),
        ({
            "^e2-": {
                "rounding": 123
            }
        }, "rounding"),
    ],
)
def test_extra_capacity_validation_errors(extra_payload,
                                          expected_msg: str) -> None:
    with pytest.raises(ConfigError, match=expected_msg):
        Config.from_dict({
            "cai_parent": "organizations/123",
            "central_project_id": "central-proj",
            "extra_capacity": extra_payload,
        })
