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

"""Input validators for GCP identifiers, schedules, durations, and FIT parameters."""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import logging
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import (
    MAX_FIT_DURATION_SECONDS,
    MIN_DURATION_SECONDS,
    NON_REGIONAL_LOCATIONS,
    get_default_location,
    get_default_project,
    get_max_duration_seconds,
    get_max_fault_percentage,
)
from .promql import (
    metric_type_to_promql,
    metric_type_to_promql_variants,
    validate_promql_query,
)
from .resource_uri import (
    PLACEHOLDER_PROJECT_IDS,
    ParsedGcpResource,
    clean_resource_path,
    extract_project_from_resource,
    is_valid_project_id,
    parse_resource_uri,
    sanitize_metadata_text,
)

logger = logging.getLogger("chaos_agent")

MIN_GCP_IDENTIFIER_LEN = 4
MAX_GCP_IDENTIFIER_LEN = 63
MIN_HTTP_ABORT_STATUS = 500
MAX_HTTP_ABORT_STATUS = 599
MAX_HTTP_DELAY_SECONDS = Decimal("10")

_LOCATION_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_RESOURCE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
_GCP_IDENT_RE = re.compile(r"^[a-z][a-z0-9-]{2,61}[a-z0-9]$")
_GCP_IDENT_DIGIT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,61}[a-z0-9]$")
_SA_ACCOUNT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_SA_DOMAIN_PROJECT_RE = re.compile(
    r"^[a-z][a-z0-9-]{1,61}[a-z0-9](?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})?$"
)
_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+./-]{1,64}$")
_DELAY_DURATION_RE = re.compile(r"^\d+(?:\.\d{1,9})?s$")

_MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_NAMES = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}

__all__ = [
    "MAX_GCP_IDENTIFIER_LEN",
    "MIN_GCP_IDENTIFIER_LEN",
    "PLACEHOLDER_PROJECT_IDS",
    "ParsedGcpResource",
    "append_gcp_identifier_suffix",
    "clean_resource_path",
    "extract_project_from_resource",
    "metric_type_to_promql",
    "metric_type_to_promql_variants",
    "parse_duration_seconds",
    "parse_resource_uri",
    "resolve_project_id",
    "sanitize_gcp_identifier",
    "sanitize_metadata_text",
    "validate_cron_schedule",
    "validate_fault_percentage",
    "validate_gcp_identifier",
    "validate_gcp_resource_id",
    "validate_http_abort_code",
    "validate_http_delay",
    "validate_location",
    "validate_project_id",
    "validate_promql_query",
    "validate_service_account_email",
    "validate_timezone",
]


def validate_project_id(project_id: str) -> str:
    """Validates standard and legacy domain-scoped Google Cloud project IDs."""
    cleaned = (project_id or "").strip()
    if not is_valid_project_id(cleaned):
        raise ValueError(
            f"Invalid Google Cloud Project ID '{project_id}': expected a valid project ID "
            "(e.g., 'my-project-123' or 'example.com:my-project')."
        )
    return cleaned


def resolve_project_id(project_id: str | None = None) -> str:
    """Resolves and validates the project ID from argument or environment."""
    cleaned = (project_id or "").strip()
    if not cleaned or cleaned.lower() in PLACEHOLDER_PROJECT_IDS:
        cleaned = get_default_project()
    if not cleaned or cleaned.lower() in PLACEHOLDER_PROJECT_IDS:
        raise ValueError(
            "A valid Google Cloud Project ID is required. Provide 'project_id' "
            "or set GOOGLE_CLOUD_PROJECT."
        )
    return validate_project_id(cleaned)


def validate_location(
    location: str | None = None,
    *,
    allow_wildcard: bool = False,
    allow_global: bool = False,
) -> str:
    """Resolves and validates a GCP location, normalizing non-regional values for regional APIs."""
    cleaned = (location or "").strip()
    if allow_wildcard and (not cleaned or cleaned == "-"):
        return "-"
    if allow_global and (not cleaned or cleaned.lower() == "global"):
        return "global"
    if not allow_global and (not cleaned or cleaned.lower() in NON_REGIONAL_LOCATIONS):
        fallback = get_default_location()
        if cleaned.lower() in NON_REGIONAL_LOCATIONS:
            logger.info(
                "Normalized non-regional location '%s' to regional endpoint '%s'.",
                cleaned,
                fallback,
            )
        cleaned = fallback
    if not allow_global and cleaned.lower() in NON_REGIONAL_LOCATIONS:
        raise ValueError(
            f"Non-regional Google Cloud location '{cleaned}' is not allowed for regional APIs "
            f"(cannot be one of {sorted(NON_REGIONAL_LOCATIONS)})."
        )
    if not _LOCATION_RE.match(cleaned):
        raise ValueError(f"Invalid Google Cloud location '{cleaned}': must match {_LOCATION_RE.pattern}.")
    return cleaned


def validate_gcp_resource_id(raw_id: str, field_name: str = "resource_id") -> str:
    """Validates a single GCP resource identifier path segment."""
    cleaned = (raw_id or "").strip()
    if not _RESOURCE_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid {field_name}: '{raw_id}'.")
    return cleaned


def validate_gcp_identifier(
    raw_id: str, field_name: str = "resource_id", *, allow_leading_digit: bool = False
) -> str:
    """Validates a 4..63 char lowercase RFC-1035 GCP resource identifier."""
    cleaned = (raw_id or "").strip()
    pattern = _GCP_IDENT_DIGIT_RE if allow_leading_digit else _GCP_IDENT_RE
    if not (MIN_GCP_IDENTIFIER_LEN <= len(cleaned) <= MAX_GCP_IDENTIFIER_LEN) or not pattern.match(cleaned):
        raise ValueError(
            f"Invalid {field_name} '{raw_id}': must be {MIN_GCP_IDENTIFIER_LEN}.."
            f"{MAX_GCP_IDENTIFIER_LEN} chars matching {pattern.pattern}."
        )
    return cleaned


def sanitize_gcp_identifier(
    raw_id: str,
    prefix: str = "res",
    max_len: int = MAX_GCP_IDENTIFIER_LEN,
    min_len: int = MIN_GCP_IDENTIFIER_LEN,
) -> str:
    """Sanitizes a string into a valid 4..63 char lowercase RFC-1035 GCP identifier."""
    effective_max = max(min_len, min(int(max_len), MAX_GCP_IDENTIFIER_LEN))
    clean_prefix = re.sub(r"[^a-z0-9]+", "-", (prefix or "res").lower()).strip("-")
    if not clean_prefix or not clean_prefix[0].isalpha():
        clean_prefix = f"r-{clean_prefix}" if clean_prefix else "res"

    lowered = re.sub(r"[^a-z0-9]+", "-", (raw_id or "").lower()).strip("-")
    if not lowered or not lowered[0].isalpha():
        lowered = f"{clean_prefix}-{lowered}" if lowered else clean_prefix
    lowered = lowered[:effective_max].rstrip("-")
    if len(lowered) < min_len:
        if not lowered.startswith(f"{clean_prefix}-") and lowered != clean_prefix:
            lowered = f"{clean_prefix}-{lowered}"
        lowered = lowered[:effective_max].rstrip("-")
    if len(lowered) < min_len:
        lowered = f"{lowered}-01" if len(lowered) + 3 <= effective_max else lowered.ljust(min_len, "0")
    return lowered[:effective_max].rstrip("-")


def append_gcp_identifier_suffix(
    base_id: str, suffix: str, prefix: str = "res", max_len: int = MAX_GCP_IDENTIFIER_LEN
) -> str:
    """Truncates base_id to <= max_len - len(suffix) - 1 before appending '-<suffix>'."""
    clean_suffix = re.sub(r"[^a-z0-9]+", "", (suffix or "").lower())
    if not clean_suffix:
        return sanitize_gcp_identifier(base_id, prefix=prefix, max_len=max_len)
    base_budget = max_len - len(clean_suffix) - 1
    if base_budget < 1:
        raise ValueError(f"Suffix '{suffix}' is too long for max_len={max_len}.")
    truncated = sanitize_gcp_identifier(base_id, prefix=prefix, max_len=max_len)[:base_budget].rstrip("-")
    if not truncated or not truncated[0].isalpha():
        truncated = sanitize_gcp_identifier(prefix, prefix="r", max_len=base_budget, min_len=1)[:base_budget].rstrip("-")
    combined = f"{truncated}-{clean_suffix}"
    return combined if len(combined) >= MIN_GCP_IDENTIFIER_LEN else sanitize_gcp_identifier(combined, prefix=prefix, max_len=max_len)


def validate_service_account_email(email: str) -> str:
    """Validates a customer-managed IAM service account email (6..30 char account ID)."""
    cleaned = (email or "").strip()
    suffix = ".iam.gserviceaccount.com"
    if not cleaned.endswith(suffix) or cleaned.count("@") != 1:
        raise ValueError(
            f"Invalid or over-privileged service account '{email}': must be a customer-managed "
            "IAM service account (<name>@<project>.iam.gserviceaccount.com)."
        )
    account_id, host_part = cleaned.split("@", 1)
    project_domain = host_part[: -len(suffix)]
    if not _SA_ACCOUNT_RE.match(account_id) or not _SA_DOMAIN_PROJECT_RE.match(project_domain) or ".." in project_domain:
        raise ValueError(
            f"Invalid service account email '{email}': account ID must be 6..30 chars and "
            "belong to a valid project IAM domain."
        )
    return cleaned


def _parse_cron_atom(atom: str, min_val: int, max_val: int, names: Mapping[str, int]) -> int:
    upper = atom.upper()
    if upper in names:
        return names[upper]
    if not atom.isdigit():
        raise ValueError(f"Invalid cron token '{atom}'.")
    val = int(atom)
    if val < min_val or val > max_val:
        raise ValueError(f"Cron value {val} out of range [{min_val}..{max_val}].")
    return val


def _validate_cron_field(field: str, min_val: int, max_val: int, names: Mapping[str, int]) -> None:
    for part in field.split(","):
        if not part:
            raise ValueError(f"Empty list element in cron field '{field}'.")
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[1].isdigit() or not (1 <= int(pieces[1]) <= max_val):
                raise ValueError(f"Invalid step syntax in cron field '{field}'.")
            range_expr = pieces[0]
        else:
            range_expr = part
        if range_expr == "*":
            continue
        if "-" in range_expr:
            bounds = range_expr.split("-")
            if len(bounds) != 2 or not bounds[0] or not bounds[1]:
                raise ValueError(f"Invalid range in cron field '{field}'.")
            if _parse_cron_atom(bounds[0], min_val, max_val, names) > _parse_cron_atom(bounds[1], min_val, max_val, names):
                raise ValueError(f"Inverted range '{range_expr}' in cron field '{field}'.")
        else:
            _parse_cron_atom(range_expr, min_val, max_val, names)


def validate_cron_schedule(schedule: str) -> str:
    """Validates a standard 5-field Unix cron expression (min hr dom mon dow)."""
    fields = (schedule or "").strip().split()
    if len(fields) != 5:
        raise ValueError(f"Invalid 5-field cron_schedule '{schedule}': expected exactly 5 fields.")
    specs: tuple[tuple[int, int, Mapping[str, int]], ...] = (
        (0, 59, {}),
        (0, 23, {}),
        (1, 31, {}),
        (1, 12, _MONTH_NAMES),
        (0, 7, _DOW_NAMES),
    )
    for field, (lo, hi, names) in zip(fields, specs, strict=True):
        try:
            _validate_cron_field(field, lo, hi, names)
        except ValueError as exc:
            raise ValueError(f"Invalid cron_schedule '{schedule}': {exc}") from exc
    return " ".join(fields)


def validate_timezone(timezone: str) -> str:
    """Validates an IANA timezone identifier."""
    cleaned = (timezone or "UTC").strip()
    if not _TIMEZONE_RE.match(cleaned):
        raise ValueError(f"Invalid timezone identifier: '{timezone}'.")
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Unknown IANA timezone identifier: '{timezone}'.") from exc
    return cleaned


def parse_duration_seconds(duration: int | str, max_duration: int | None = None) -> int:
    """Parses '<int>s' or integer seconds and enforces FIT + blast-radius bounds."""
    if isinstance(duration, bool):
        raise ValueError(f"Invalid duration '{duration}': booleans are not valid durations.")
    norm = str(duration).strip()
    if norm.isdigit():
        secs = int(norm)
    elif norm.endswith("s") and norm[:-1].isdigit():
        secs = int(norm[:-1])
    else:
        raise ValueError(f"Invalid duration '{duration}': expected integer seconds or '<int>s'.")
    if secs < MIN_DURATION_SECONDS:
        raise ValueError(f"Invalid duration '{secs}s': Google Cloud FIT requires >= {MIN_DURATION_SECONDS}s.")
    if secs > MAX_FIT_DURATION_SECONDS:
        raise ValueError(f"Invalid duration '{secs}s': Google Cloud FIT maximum is {MAX_FIT_DURATION_SECONDS}s.")
    cap = min(max_duration if max_duration is not None else get_max_duration_seconds(), MAX_FIT_DURATION_SECONDS)
    if secs > cap:
        raise ValueError(f"Requested duration '{secs}s' exceeds blast-radius cap of {cap}s.")
    return secs


def validate_http_abort_code(status_code: int) -> int:
    """Validates HTTPAbort status code (500..599)."""
    if isinstance(status_code, bool):
        raise ValueError("Invalid abort_status_code: boolean is not allowed.")
    code = int(status_code)
    if not (MIN_HTTP_ABORT_STATUS <= code <= MAX_HTTP_ABORT_STATUS):
        raise ValueError(f"Invalid abort_status_code={status_code}: must be in 500..599.")
    return code


def validate_http_delay(delay_duration: str) -> str:
    """Validates HTTPDelay ProtoJSON seconds format '<num>s' within (0, 10]."""
    norm = (delay_duration or "").strip()
    if not _DELAY_DURATION_RE.match(norm):
        raise ValueError(f"Invalid delay_duration '{delay_duration}': expected ProtoJSON '<number>s'.")
    try:
        secs = Decimal(norm[:-1])
    except InvalidOperation as exc:
        raise ValueError(f"Invalid delay_duration '{delay_duration}'.") from exc
    if secs <= Decimal("0") or secs > MAX_HTTP_DELAY_SECONDS:
        raise ValueError(f"Invalid delay_duration '{delay_duration}': must be > 0s and <= 10s.")
    return norm


def validate_fault_percentage(fault_percentage: int) -> int:
    """Validates L7 HTTP fault traffic percentage against configured cap."""
    if isinstance(fault_percentage, bool):
        raise ValueError("Invalid fault_percentage: boolean is not allowed.")
    pct = int(fault_percentage)
    max_pct = get_max_fault_percentage()
    if not (1 <= pct <= max_pct):
        raise ValueError(f"Invalid fault_percentage={fault_percentage}: must be in 1..{max_pct}%.")
    return pct
