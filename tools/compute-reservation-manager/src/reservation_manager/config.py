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
"""JSON-based configuration loading and strict validation."""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

CONFIG_ENV_VAR = "RESERVATION_MANAGER_CONFIG"


class ReconcileMode(StrEnum):
    """Supported reservation reconciliation modes."""

    GROW_AND_SHRINK = "grow_and_shrink"
    GROW_ONLY = "grow_only"


class RoundingMode(StrEnum):
    """Supported rounding modes for percentage-based extra capacity."""

    FLOOR = "floor"
    CEIL = "ceil"
    ROUND = "round"


_CAI_PARENT_RE = re.compile(r"^(organizations|folders|projects)/[^/\s]+$")
_PREFIX_RE = re.compile(r"^[a-z][-a-z0-9]{0,19}$")
_PROJECT_ID_RE = re.compile(r"^[a-z][-a-z0-9]{4,28}[a-z0-9]$")
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_VALID_RECONCILE_MODES = frozenset(mode.value for mode in ReconcileMode)
_VALID_ROUNDING_MODES = frozenset(mode.value for mode in RoundingMode)

_ALLOWED_CONFIG_KEYS = frozenset({
    "cai_parent",
    "central_project_id",
    "reservation_prefix",
    "dry_run",
    "reconcile_mode",
    "max_scale_down_percent",
    "scale_down_guard_min_drop",
    "force_scale_down",
    "max_reservations_per_zone",
    "operation_timeout_seconds",
    "project_include",
    "project_exclude",
    "included_zones",
    "excluded_zones",
    "excluded_machine_types",
    "extra_capacity",
    "gke",
    "log_level",
})

_ALLOWED_EXTRA_CAPACITY_RULE_KEYS = frozenset({
    "percent",
    "minimum_extra",
    "maximum_extra",
    "rounding",
})

_ALLOWED_GKE_CONFIG_KEYS = frozenset({
    "enabled",
    "project_include",
    "project_exclude",
    "included_zones",
    "excluded_zones",
    "excluded_machine_types",
})


class ConfigError(ValueError):
    """Raised when configuration JSON is missing, malformed, or invalid."""


def _require_bool(
    data: Mapping[str, Any],
    key: str,
    default: bool,
    *,
    label: str | None = None,
) -> bool:
    field_name = label or key
    if key not in data or data[key] is None:
        return default
    value = data[key]
    if not isinstance(value, bool):
        raise ConfigError(
            f"Field '{field_name}' must be a boolean, got {type(value).__name__}."
        )
    return value


def _require_int(
    data: Mapping[str, Any],
    key: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
    label: str | None = None,
) -> int:
    field_name = label or key
    if key not in data or data[key] is None:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(
            f"Field '{field_name}' must be an integer, got {type(value).__name__}."
        )
    if min_value is not None and value < min_value:
        raise ConfigError(
            f"Field '{field_name}' must be >= {min_value}, got {value}.")
    if max_value is not None and value > max_value:
        raise ConfigError(
            f"Field '{field_name}' must be <= {max_value}, got {value}.")
    return value


def _require_optional_int(
    data: Mapping[str, Any],
    key: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
    label: str | None = None,
) -> int | None:
    if key not in data or data[key] is None:
        return None
    return _require_int(
        data,
        key,
        0,
        min_value=min_value,
        max_value=max_value,
        label=label,
    )


def _require_float(
    data: Mapping[str, Any],
    key: str,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    label: str | None = None,
) -> float:
    field_name = label or key
    if key not in data or data[key] is None:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(
            f"Field '{field_name}' must be a number, got {type(value).__name__}."
        )
    result = float(value)
    if not math.isfinite(result):
        raise ConfigError(
            f"Field '{field_name}' must be a finite number, got {value}.")
    if min_value is not None and result < min_value:
        raise ConfigError(
            f"Field '{field_name}' must be >= {min_value}, got {result}.")
    if max_value is not None and result > max_value:
        raise ConfigError(
            f"Field '{field_name}' must be <= {max_value}, got {result}.")
    return result


def _require_str_set(
    data: Mapping[str, Any],
    key: str,
    *,
    label: str | None = None,
) -> frozenset[str]:
    field_name = label or key
    if key not in data or data[key] is None:
        return frozenset()
    value = data[key]
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ConfigError(
            f"Field '{field_name}' must be a list of strings, got {type(value).__name__}."
        )
    items: list[str] = []
    for elem in value:
        if not isinstance(elem, str) or not elem.strip():
            raise ConfigError(
                f"Field '{field_name}' must contain only non-empty strings.")
        items.append(elem.strip())
    return frozenset(items)


def _require_regex_list(
    data: Mapping[str, Any],
    key: str,
    default: tuple[str, ...],
    *,
    allow_empty: bool = True,
    label: str | None = None,
) -> tuple[str, ...]:
    field_name = label or key
    if key not in data or data[key] is None:
        return default
    value = data[key]
    if not isinstance(value, (list, tuple)):
        raise ConfigError(
            f"Field '{field_name}' must be a list of regex strings, got {type(value).__name__}."
        )
    if not value and not allow_empty:
        raise ConfigError(
            f"Field '{field_name}' must be a non-empty list of regular expressions."
        )
    patterns: list[str] = []
    for elem in value:
        if not isinstance(elem, str) or not elem:
            raise ConfigError(
                f"Field '{field_name}' must contain only non-empty regex strings."
            )
        try:
            re.compile(elem)
        except re.error as exc:
            raise ConfigError(
                f"Field '{field_name}' contains an invalid regular expression '{elem}': {exc}"
            ) from exc
        patterns.append(elem)
    return tuple(patterns)


@dataclass(frozen=True)
class ExtraCapacityRule:
    """Validated over-reservation rule for matching machine type patterns."""

    percent: float = 0.0
    minimum_extra: int = 0
    maximum_extra: int | None = None
    rounding: RoundingMode = RoundingMode.FLOOR

    def to_dict(self) -> dict[str, Any]:
        """Serialize extra capacity rule to a plain JSON-compatible dict."""
        payload: dict[str, Any] = {
            "percent": self.percent,
            "minimum_extra": self.minimum_extra,
            "rounding": self.rounding.value,
        }
        if self.maximum_extra is not None:
            payload["maximum_extra"] = self.maximum_extra
        return payload

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        label: str = "extra_capacity",
    ) -> ExtraCapacityRule:
        """Validate and construct an ExtraCapacityRule from a mapping."""
        if not isinstance(data, Mapping):
            raise ConfigError(f"Field '{label}' must be a JSON object.")

        unknown_keys = sorted(
            set(data.keys()) - _ALLOWED_EXTRA_CAPACITY_RULE_KEYS)
        if unknown_keys:
            raise ConfigError(f"Unknown configuration keys in '{label}': "
                              f"{', '.join(unknown_keys)}.")

        percent = _require_float(
            data,
            "percent",
            0.0,
            min_value=0.0,
            label=f"{label}.percent",
        )
        minimum_extra = _require_int(
            data,
            "minimum_extra",
            0,
            min_value=0,
            label=f"{label}.minimum_extra",
        )
        maximum_extra = _require_optional_int(
            data,
            "maximum_extra",
            min_value=0,
            label=f"{label}.maximum_extra",
        )
        if maximum_extra is not None and minimum_extra > maximum_extra:
            raise ConfigError(
                f"Field '{label}.minimum_extra' ({minimum_extra}) must be <= "
                f"maximum_extra ({maximum_extra}).")

        rounding_raw = data.get("rounding")
        if rounding_raw is None:
            rounding = RoundingMode.FLOOR
        elif (not isinstance(rounding_raw, str) or
              rounding_raw.strip().lower() not in _VALID_ROUNDING_MODES):
            raise ConfigError(f"Field '{label}.rounding' must be one of "
                              f"{sorted(_VALID_ROUNDING_MODES)}.")
        else:
            rounding = RoundingMode(rounding_raw.strip().lower())

        return cls(
            percent=percent,
            minimum_extra=minimum_extra,
            maximum_extra=maximum_extra,
            rounding=rounding,
        )


def _parse_extra_capacity(
    raw: Any,) -> tuple[tuple[str, ExtraCapacityRule], ...]:
    """Validate and parse the extra_capacity regex-to-rule mapping."""
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise ConfigError(
            "Field 'extra_capacity' must be a JSON object mapping machine type "
            "regular expressions to rule objects.")
    rules: list[tuple[str, ExtraCapacityRule]] = []
    for pattern, rule_data in raw.items():
        if not isinstance(pattern, str) or not pattern:
            raise ConfigError(
                "Field 'extra_capacity' keys must be non-empty regex strings.")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(
                f"Field 'extra_capacity' contains an invalid regular expression "
                f"'{pattern}': {exc}") from exc
        rule = ExtraCapacityRule.from_dict(
            rule_data,
            label=f"extra_capacity['{pattern}']",
        )
        rules.append((pattern, rule))
    return tuple(rules)


@dataclass(frozen=True)
class GkeConfig:
    """Validated GKE Autopilot custom Compute Class discovery configuration."""

    enabled: bool = False
    project_include: tuple[str, ...] = (".*",)
    project_exclude: tuple[str, ...] = ()
    included_zones: tuple[str, ...] = (".*",)
    excluded_zones: tuple[str, ...] = ()
    excluded_machine_types: frozenset[str] = frozenset()

    def to_dict(self) -> dict[str, Any]:
        """Serialize GKE configuration to a plain JSON-compatible dict."""
        return {
            "enabled": self.enabled,
            "project_include": list(self.project_include),
            "project_exclude": list(self.project_exclude),
            "included_zones": list(self.included_zones),
            "excluded_zones": list(self.excluded_zones),
            "excluded_machine_types": sorted(self.excluded_machine_types),
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        default_enabled: bool = True,
    ) -> GkeConfig:
        """Validate and construct a GkeConfig from a mapping."""
        if not isinstance(data, Mapping):
            raise ConfigError("Field 'gke' must be a JSON object.")

        unknown_keys = sorted(set(data.keys()) - _ALLOWED_GKE_CONFIG_KEYS)
        if unknown_keys:
            raise ConfigError(
                f"Unknown configuration keys in 'gke': {', '.join(unknown_keys)}."
            )

        return cls(
            enabled=_require_bool(
                data,
                "enabled",
                default_enabled,
                label="gke.enabled",
            ),
            project_include=_require_regex_list(
                data,
                "project_include",
                (".*",),
                allow_empty=False,
                label="gke.project_include",
            ),
            project_exclude=_require_regex_list(
                data,
                "project_exclude",
                (),
                allow_empty=True,
                label="gke.project_exclude",
            ),
            included_zones=_require_regex_list(
                data,
                "included_zones",
                (".*",),
                allow_empty=False,
                label="gke.included_zones",
            ),
            excluded_zones=_require_regex_list(
                data,
                "excluded_zones",
                (),
                allow_empty=True,
                label="gke.excluded_zones",
            ),
            excluded_machine_types=_require_str_set(
                data,
                "excluded_machine_types",
                label="gke.excluded_machine_types",
            ),
        )


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration for Compute Engine reservation synchronization."""

    cai_parent: str
    central_project_id: str
    reservation_prefix: str = "auto-res-"
    dry_run: bool = True
    reconcile_mode: ReconcileMode = ReconcileMode.GROW_AND_SHRINK
    max_scale_down_percent: float = 10.0
    scale_down_guard_min_drop: int = 2
    force_scale_down: bool = False
    max_reservations_per_zone: int = 100
    operation_timeout_seconds: int = 300
    project_include: tuple[str, ...] = (".*",)
    project_exclude: tuple[str, ...] = ()
    included_zones: tuple[str, ...] = (".*",)
    excluded_zones: tuple[str, ...] = ()
    excluded_machine_types: frozenset[str] = frozenset()
    extra_capacity: tuple[tuple[str, ExtraCapacityRule], ...] = ()
    gke: GkeConfig = field(default_factory=GkeConfig)
    log_level: str = "INFO"

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to a plain JSON-compatible dict."""
        return {
            "cai_parent": self.cai_parent,
            "central_project_id": self.central_project_id,
            "reservation_prefix": self.reservation_prefix,
            "dry_run": self.dry_run,
            "reconcile_mode": self.reconcile_mode.value,
            "max_scale_down_percent": self.max_scale_down_percent,
            "scale_down_guard_min_drop": self.scale_down_guard_min_drop,
            "force_scale_down": self.force_scale_down,
            "max_reservations_per_zone": self.max_reservations_per_zone,
            "operation_timeout_seconds": self.operation_timeout_seconds,
            "project_include": list(self.project_include),
            "project_exclude": list(self.project_exclude),
            "included_zones": list(self.included_zones),
            "excluded_zones": list(self.excluded_zones),
            "excluded_machine_types": sorted(self.excluded_machine_types),
            "extra_capacity": {
                pattern: rule.to_dict() for pattern, rule in self.extra_capacity
            },
            "gke": self.gke.to_dict(),
            "log_level": self.log_level,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Config:
        """Validate and construct a Config from a mapping."""
        if not isinstance(data, Mapping):
            raise ConfigError("Configuration must be a JSON object.")

        unknown_keys = sorted(set(data.keys()) - _ALLOWED_CONFIG_KEYS)
        if unknown_keys:
            raise ConfigError(
                f"Unknown configuration keys: {', '.join(unknown_keys)}.")

        cai_parent = data.get("cai_parent")
        if not isinstance(cai_parent, str) or not _CAI_PARENT_RE.match(
                cai_parent.strip()):
            raise ConfigError(
                "Field 'cai_parent' is required and must match "
                "'organizations/<ID>', 'folders/<ID>', or 'projects/<ID>'.")
        cai_parent = cai_parent.strip()

        central_project_id = data.get("central_project_id")
        if not isinstance(central_project_id, str) or not _PROJECT_ID_RE.match(
                central_project_id.strip()):
            raise ConfigError(
                "Field 'central_project_id' is required and must be a valid GCP project ID."
            )
        central_project_id = central_project_id.strip()

        reservation_prefix = data.get("reservation_prefix", "auto-res-")
        if not isinstance(reservation_prefix,
                          str) or not _PREFIX_RE.match(reservation_prefix):
            raise ConfigError(
                "Field 'reservation_prefix' must start with a lowercase letter, contain only "
                "lowercase letters, digits, or hyphens, and be 1-20 characters long."
            )

        reconcile_mode_raw = data.get("reconcile_mode")
        if reconcile_mode_raw is None:
            reconcile_mode = ReconcileMode.GROW_AND_SHRINK
        elif (not isinstance(reconcile_mode_raw, str) or
              reconcile_mode_raw.strip().lower() not in _VALID_RECONCILE_MODES):
            raise ConfigError(
                f"Field 'reconcile_mode' must be one of {sorted(_VALID_RECONCILE_MODES)}."
            )
        else:
            reconcile_mode = ReconcileMode(reconcile_mode_raw.strip().lower())

        log_level_raw = data.get("log_level", "INFO")
        if not isinstance(
                log_level_raw,
                str) or log_level_raw.upper() not in _VALID_LOG_LEVELS:
            raise ConfigError(
                f"Field 'log_level' must be one of {sorted(_VALID_LOG_LEVELS)}."
            )

        project_include = _require_regex_list(data,
                                              "project_include", (".*",),
                                              allow_empty=False)
        project_exclude = _require_regex_list(data,
                                              "project_exclude", (),
                                              allow_empty=True)
        included_zones = _require_regex_list(data,
                                             "included_zones", (".*",),
                                             allow_empty=False)
        excluded_zones = _require_regex_list(data,
                                             "excluded_zones", (),
                                             allow_empty=True)

        extra_capacity = _parse_extra_capacity(data.get("extra_capacity"))

        gke_raw = data.get("gke")
        if gke_raw is None:
            gke_config = GkeConfig()
        else:
            gke_config = GkeConfig.from_dict(gke_raw, default_enabled=True)

        return cls(
            cai_parent=cai_parent,
            central_project_id=central_project_id,
            reservation_prefix=reservation_prefix,
            dry_run=_require_bool(data, "dry_run", True),
            reconcile_mode=reconcile_mode,
            max_scale_down_percent=_require_float(data,
                                                  "max_scale_down_percent",
                                                  10.0,
                                                  min_value=0.0,
                                                  max_value=100.0),
            scale_down_guard_min_drop=_require_int(data,
                                                   "scale_down_guard_min_drop",
                                                   2,
                                                   min_value=1),
            force_scale_down=_require_bool(data, "force_scale_down", False),
            max_reservations_per_zone=_require_int(data,
                                                   "max_reservations_per_zone",
                                                   100,
                                                   min_value=1,
                                                   max_value=100),
            operation_timeout_seconds=_require_int(data,
                                                   "operation_timeout_seconds",
                                                   300,
                                                   min_value=10),
            project_include=project_include,
            project_exclude=project_exclude,
            included_zones=included_zones,
            excluded_zones=excluded_zones,
            excluded_machine_types=_require_str_set(data,
                                                    "excluded_machine_types"),
            extra_capacity=extra_capacity,
            gke=gke_config,
            log_level=log_level_raw.upper(),
        )

    @classmethod
    def from_json_str(cls, raw_json: str) -> Config:
        """Parse and validate configuration from a JSON string."""
        if not raw_json or not raw_json.strip():
            raise ConfigError(f"{CONFIG_ENV_VAR} is empty.")
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON in configuration: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConfigError("Configuration JSON must decode to an object.")
        return cls.from_dict(parsed)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Load configuration from the RESERVATION_MANAGER_CONFIG JSON environment variable."""
        source = os.environ if env is None else env
        raw_json = source.get(CONFIG_ENV_VAR)
        if raw_json is None:
            raise ConfigError(
                f"Missing required environment variable '{CONFIG_ENV_VAR}' containing JSON config."
            )
        return cls.from_json_str(raw_json)

    @classmethod
    def from_file(cls, path: str | Path) -> Config:
        """Load configuration from a JSON file path."""
        file_path = Path(path)
        try:
            content = file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(
                f"Failed to read config file '{file_path}': {exc}") from exc
        return cls.from_json_str(content)

    def with_overrides(self, overrides: Mapping[str, Any]) -> Config:
        """Return a new validated Config applying non-None override fields."""
        if not isinstance(overrides, Mapping):
            raise ConfigError("Configuration overrides must be a JSON object.")
        unknown_keys = sorted(set(overrides.keys()) - _ALLOWED_CONFIG_KEYS)
        if unknown_keys:
            raise ConfigError(
                f"Unknown configuration override keys: {', '.join(unknown_keys)}."
            )
        merged = self.to_dict()
        for key, value in overrides.items():
            if value is None:
                continue
            if key == "gke":
                if not isinstance(value, Mapping):
                    raise ConfigError("Field 'gke' must be a JSON object.")
                unknown_gke_keys = sorted(
                    set(value.keys()) - _ALLOWED_GKE_CONFIG_KEYS)
                if unknown_gke_keys:
                    raise ConfigError(
                        f"Unknown configuration override keys in 'gke': "
                        f"{', '.join(unknown_gke_keys)}.")
                merged_gke = dict(merged["gke"])
                for gke_key, gke_val in value.items():
                    if gke_val is not None:
                        merged_gke[gke_key] = gke_val
                if value.get("enabled") is None:
                    merged_gke["enabled"] = True
                merged["gke"] = merged_gke
            else:
                merged[key] = value
        return Config.from_dict(merged)
