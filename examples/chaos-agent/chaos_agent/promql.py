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

"""PromQL metric selector translation and query safety validation."""

import re

_PROMQL_BARE_IDENT_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LEGACY_SAFE_METRIC_CHARS_RE = re.compile(r"^[a-zA-Z0-9_./]+$")
_GMP_METRIC_PREFIX = "prometheus.googleapis.com/"
_GMP_METRIC_TYPES = frozenset(
    {"counter", "gauge", "histogram", "summary", "unknown", "unknown:counter"}
)


def _quote_promql_utf8(metric_name: str) -> str:
    escaped = metric_name.replace("\\", "\\\\").replace('"', '\\"')
    return f'{{"{escaped}"}}'


def _strip_dist_suffix(name: str) -> str:
    for suffix in ("_bucket", "_count", "_sum"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _convert_metric_with_suffix(
    metric_type: str, value_type: str = "", dist_suffix: str = ""
) -> str:
    cleaned = (metric_type or "").strip()
    if not cleaned:
        return ""

    if cleaned.startswith(_GMP_METRIC_PREFIX):
        rest = cleaned[len(_GMP_METRIC_PREFIX) :]
        gmp_name, gmp_type = rest, ""
        if "/" in rest:
            maybe_name, maybe_type = rest.rsplit("/", 1)
            if maybe_type in _GMP_METRIC_TYPES and maybe_name:
                gmp_name, gmp_type = maybe_name, maybe_type
        is_hist = gmp_type == "histogram" or (value_type or "").upper() == "DISTRIBUTION"
        target = (
            f"{_strip_dist_suffix(gmp_name)}{dist_suffix}"
            if (is_hist and dist_suffix)
            else gmp_name
        )
        return target if _PROMQL_BARE_IDENT_RE.match(target) else _quote_promql_utf8(target)

    suffix_to_apply = dist_suffix if (value_type or "").upper() == "DISTRIBUTION" else ""
    if "/" not in cleaned:
        legacy = re.sub(r"[^a-zA-Z0-9_:]", "_", cleaned)
    else:
        domain, path = cleaned.split("/", 1)
        legacy = f"{re.sub(r'[^a-zA-Z0-9_]', '_', domain)}:{re.sub(r'[^a-zA-Z0-9_]', '_', path)}"

    raw_utf8 = cleaned
    if suffix_to_apply:
        legacy = f"{_strip_dist_suffix(legacy)}{suffix_to_apply}"
        raw_utf8 = f"{_strip_dist_suffix(raw_utf8)}{suffix_to_apply}"
    if _LEGACY_SAFE_METRIC_CHARS_RE.match(cleaned) and _PROMQL_BARE_IDENT_RE.match(legacy):
        return legacy
    return _quote_promql_utf8(raw_utf8)


def metric_type_to_promql(metric_type: str, value_type: str = "") -> str:
    """Converts a Cloud Monitoring or GMP metric type into a valid PromQL selector."""
    return _convert_metric_with_suffix(metric_type, value_type=value_type, dist_suffix="_bucket")


def metric_type_to_promql_variants(metric_type: str, value_type: str = "") -> dict[str, str]:
    """Returns {'bucket', 'count', 'sum'} selectors for DISTRIBUTION or GMP histogram metrics."""
    cleaned = (metric_type or "").strip()
    is_gmp_hist = cleaned.startswith(_GMP_METRIC_PREFIX) and cleaned.endswith("/histogram")
    if (value_type or "").upper() != "DISTRIBUTION" and not is_gmp_hist:
        return {}
    return {
        "bucket": _convert_metric_with_suffix(cleaned, value_type="DISTRIBUTION", dist_suffix="_bucket"),
        "count": _convert_metric_with_suffix(cleaned, value_type="DISTRIBUTION", dist_suffix="_count"),
        "sum": _convert_metric_with_suffix(cleaned, value_type="DISTRIBUTION", dist_suffix="_sum"),
    }


def validate_promql_query(promql_query: str) -> str:
    """Validates a PromQL query against MQL syntax, single quotes, and expression injection."""
    cleaned = (promql_query or "").strip()
    if not cleaned:
        raise ValueError("PromQL query cannot be empty.")
    if "'" in cleaned:
        raise ValueError('PromQL query contains single quotes; use double quotes (") for labels.')
    if "\n" in cleaned or "\r" in cleaned or "${" in cleaned:
        raise ValueError("PromQL query must be single-line and must not contain '${' expressions.")
    unquoted = re.sub(r'"(?:\\.|[^"\\])*"', '""', cleaned)
    if re.search(r"\bfetch\b", unquoted, re.IGNORECASE) or "|" in unquoted:
        raise ValueError(f"MQL query rejected ('{cleaned}'). Provide standard PromQL syntax.")
    return cleaned
