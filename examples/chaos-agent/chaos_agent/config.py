# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lazy runtime configuration getters with strict environment variable validation."""

import math
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_FIT_API_VERSION = "v1alpha"
DEFAULT_LOCATION = "us-central1"
DEFAULT_APPHUB_LOCATION = "global"
NON_REGIONAL_LOCATIONS = frozenset({"global", "us", "eu"})

MIN_DURATION_SECONDS = 60
MAX_FIT_DURATION_SECONDS = 864000
DEFAULT_MAX_DURATION_SECONDS = 3600

DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_FAULT_PERCENTAGE = 100
DEFAULT_MAX_POLL_INTERVAL_SECONDS = 300
DEFAULT_POLL_DELAY_SECONDS = 2.0
DEFAULT_STOP_TIMEOUT_SECONDS = 180
DEFAULT_RECOVERY_TIMEOUT_SECONDS = 300
MAX_RECOVERY_TIMEOUT_SECONDS = 1800
DEFAULT_RECOVERY_POLL_INTERVAL_SECONDS = 20
MAX_RECOVERY_POLL_INTERVAL_SECONDS = 300
DEFAULT_MAX_APPHUB_PAGES = 25
DEFAULT_MAX_EXPERIMENT_LIST_PAGES = 25

_API_VERSION_RE = re.compile(r"^v[0-9]+(?:alpha[0-9]*|beta[0-9]*)?$")
_TRUTHY_VALUES = frozenset({"true", "1", "yes"})
_FALSY_VALUES = frozenset({"false", "0", "no"})


def _get_bounded_int(env_var: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid integer for {env_var}='{raw}': must be an integer between {min_val} and {max_val}."
        ) from exc
    if value < min_val or value > max_val:
        raise ValueError(
            f"Out-of-range value for {env_var}={value}: must be between {min_val} and {max_val}."
        )
    return value


def _get_bounded_float(
    env_var: str, default: float, min_val: float, max_val: float
) -> float:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid number for {env_var}='{raw}': must be a finite float between {min_val} and {max_val}."
        ) from exc
    if math.isnan(value) or math.isinf(value) or value < min_val or value > max_val:
        raise ValueError(
            f"Out-of-range value for {env_var}={raw}: must be a finite float between {min_val} and {max_val}."
        )
    return value


def get_model() -> str:
    """Returns the configured Gemini model ID (default: gemini-4-neon)."""
    return os.environ.get("CHAOS_MODEL", "").strip() or DEFAULT_MODEL


def get_fit_api_version() -> str:
    """Returns the validated Google Cloud FIT REST API version segment (default: v1alpha)."""
    version = os.environ.get("CHAOS_FIT_API_VERSION", "").strip() or DEFAULT_FIT_API_VERSION
    if not _API_VERSION_RE.match(version):
        raise ValueError(
            f"Invalid CHAOS_FIT_API_VERSION='{version}': must match {_API_VERSION_RE.pattern}."
        )
    return version


def get_default_project() -> str:
    """Returns the default Google Cloud project ID from GOOGLE_CLOUD_PROJECT or GCLOUD_PROJECT."""
    return (
        os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        or os.environ.get("GCLOUD_PROJECT", "").strip()
    )


def get_default_location() -> str:
    """Returns the default regional GCP location (CHAOS_DEFAULT_LOCATION -> regional GOOGLE_CLOUD_LOCATION -> us-central1)."""
    explicit = os.environ.get("CHAOS_DEFAULT_LOCATION", "").strip()
    if explicit:
        if explicit.lower() in NON_REGIONAL_LOCATIONS:
            raise ValueError(
                f"Invalid CHAOS_DEFAULT_LOCATION='{explicit}': must be a regional GCP location "
                f"(cannot be one of {sorted(NON_REGIONAL_LOCATIONS)})."
            )
        return explicit
    cloud_loc = os.environ.get("GOOGLE_CLOUD_LOCATION", "").strip()
    if cloud_loc and cloud_loc.lower() not in NON_REGIONAL_LOCATIONS:
        return cloud_loc
    return DEFAULT_LOCATION


def get_apphub_location() -> str:
    """Returns the default App Hub location used by get_app_topology (default: global)."""
    return os.environ.get("CHAOS_APPHUB_LOCATION", "").strip() or DEFAULT_APPHUB_LOCATION


def get_http_timeout() -> float:
    """Returns per-request HTTP timeout in seconds (1.0..300.0, default: 30.0)."""
    return _get_bounded_float(
        "CHAOS_HTTP_TIMEOUT_SECONDS", DEFAULT_HTTP_TIMEOUT_SECONDS, 1.0, 300.0
    )


def get_max_duration_seconds() -> int:
    """Returns the maximum chaos duration cap in seconds (60..864000, default: 3600)."""
    return _get_bounded_int(
        "CHAOS_MAX_DURATION_SECONDS",
        DEFAULT_MAX_DURATION_SECONDS,
        MIN_DURATION_SECONDS,
        MAX_FIT_DURATION_SECONDS,
    )


def get_max_fault_percentage() -> int:
    """Returns the maximum allowed L7 HTTP fault traffic percentage (1..100, default: 100)."""
    return _get_bounded_int(
        "CHAOS_MAX_FAULT_PERCENTAGE", DEFAULT_MAX_FAULT_PERCENTAGE, 1, 100
    )


def get_max_poll_interval_seconds() -> int:
    """Returns the maximum watchdog telemetry poll interval in seconds (5..3600, default: 300)."""
    return _get_bounded_int(
        "CHAOS_MAX_POLL_INTERVAL_SECONDS", DEFAULT_MAX_POLL_INTERVAL_SECONDS, 5, 3600
    )


def get_poll_delay_seconds() -> float:
    """Returns the base delay for REST LRO / stop polling in seconds (0.0..60.0, default: 2.0)."""
    return _get_bounded_float(
        "CHAOS_POLL_DELAY_SECONDS", DEFAULT_POLL_DELAY_SECONDS, 0.0, 60.0
    )


def get_stop_timeout_seconds() -> int:
    """Returns the maximum wait budget for experiment rollback to reach COMPLETED (30..1800, default: 180)."""
    return _get_bounded_int(
        "CHAOS_STOP_TIMEOUT_SECONDS", DEFAULT_STOP_TIMEOUT_SECONDS, 30, 1800
    )


def get_recovery_timeout_seconds() -> int:
    """Returns the post-experiment steady-state recovery wait budget in seconds (0..1800, default: 300)."""
    return _get_bounded_int(
        "CHAOS_RECOVERY_TIMEOUT_SECONDS",
        DEFAULT_RECOVERY_TIMEOUT_SECONDS,
        0,
        MAX_RECOVERY_TIMEOUT_SECONDS,
    )


def get_recovery_poll_interval_seconds() -> int:
    """Returns the post-experiment steady-state recovery poll interval in seconds (1..300, default: 20)."""
    return _get_bounded_int(
        "CHAOS_RECOVERY_POLL_INTERVAL_SECONDS",
        DEFAULT_RECOVERY_POLL_INTERVAL_SECONDS,
        1,
        MAX_RECOVERY_POLL_INTERVAL_SECONDS,
    )


def get_max_apphub_pages() -> int:
    """Returns the maximum App Hub pagination pages before failing closed (1..500, default: 25)."""
    return _get_bounded_int("CHAOS_MAX_APPHUB_PAGES", DEFAULT_MAX_APPHUB_PAGES, 1, 500)


def get_max_experiment_list_pages() -> int:
    """Returns the maximum FIT ListExperiments pages before failing closed (1..500, default: 25)."""
    return _get_bounded_int(
        "CHAOS_MAX_EXPERIMENT_LIST_PAGES", DEFAULT_MAX_EXPERIMENT_LIST_PAGES, 1, 500
    )


def get_workflow_sa_email() -> str:
    """Returns the customer-managed IAM service account email for Cloud Workflows & Scheduler."""
    return os.environ.get("CHAOS_WORKFLOW_SA_EMAIL", "").strip()


def is_production_allowed() -> bool:
    """Returns True only when CHAOS_ALLOW_PRODUCTION explicitly permits PRODUCTION targets."""
    raw = os.environ.get("CHAOS_ALLOW_PRODUCTION", "").strip().lower()
    if not raw or raw in _FALSY_VALUES:
        return False
    if raw in _TRUTHY_VALUES:
        return True
    raise ValueError(
        f"Invalid boolean for CHAOS_ALLOW_PRODUCTION='{raw}': expected true or false."
    )


def _is_valid_iana_tz(tz_name: str) -> bool:
    try:
        ZoneInfo(tz_name)
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return False


def get_local_timezone() -> str:
    """Resolves a valid IANA timezone cross-platform: CHAOS_TIMEZONE -> TZ -> /etc/localtime -> UTC."""
    for env_var in ("CHAOS_TIMEZONE", "TZ"):
        candidate = os.environ.get(env_var, "").strip()
        if candidate and _is_valid_iana_tz(candidate):
            return candidate

    localtime_path = os.environ.get("CHAOS_LOCALTIME_PATH", "/etc/localtime").strip()
    if localtime_path and os.path.exists(localtime_path):
        real_path = os.path.realpath(localtime_path)
        if "zoneinfo/" in real_path:
            candidate = real_path.split("zoneinfo/", 1)[1]
            if candidate and _is_valid_iana_tz(candidate):
                return candidate

    return "UTC"
