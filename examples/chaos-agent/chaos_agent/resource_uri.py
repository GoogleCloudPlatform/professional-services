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

"""Structured Google Cloud resource URI parsing and metadata sanitization."""

from dataclasses import dataclass
import re

from .gcp_client import validate_googleapis_url

_STD_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{1,61}[a-z0-9]$")
_DOMAIN_PROJECT_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}:[a-z][a-z0-9-]{1,61}[a-z0-9]$"
)
PLACEHOLDER_PROJECT_IDS = frozenset(
    {"gcp-project-id", "your-gcp-project-id", "project-id", "<project-id>", "my-project-id"}
)


@dataclass(frozen=True)
class ParsedGcpResource:
    """Structured representation of a GCP resource URI or relative resource name."""

    service_domain: str
    canonical_domain: str
    project: str
    scope_type: str
    scope_val: str
    collection: str
    resource_id: str
    relative_path: str


def is_valid_project_id(candidate: str) -> bool:
    """Returns True for standard or legacy domain-scoped GCP project IDs."""
    if not candidate or len(candidate) > 63 or ".." in candidate:
        return False
    if candidate.lower() in PLACEHOLDER_PROJECT_IDS:
        return False
    return bool(_STD_PROJECT_RE.match(candidate) or _DOMAIN_PROJECT_RE.match(candidate))


def clean_resource_path(res_uri: str) -> str:
    """Normalizes a full or relative GCP resource URI to its relative 'projects/...' path."""
    stripped = (res_uri or "").strip().lstrip("/")
    if not stripped:
        return ""
    if (
        ".." in stripped.split("/")
        or "\\" in stripped
        or any(ch in stripped for ch in ("?", "#", "\r", "\n", "\x00", '"', "'", "$", "{", "}"))
    ):
        raise ValueError(f"Malformed or unsafe GCP resource URI: '{res_uri}'.")
    if stripped.startswith(("https://", "http://")):
        validate_googleapis_url(stripped)
        if "/projects/" in stripped:
            return "projects/" + stripped.split("/projects/", 1)[1].rstrip("/")
    if stripped.startswith("projects/"):
        return stripped.rstrip("/")
    if "/" in stripped:
        return stripped.split("/", 1)[1].rstrip("/")
    return stripped


def parse_resource_uri(res_uri: str) -> ParsedGcpResource:
    """Parses a full or relative GCP resource URI into structured segment components."""
    raw = (res_uri or "").strip()
    rel_path = clean_resource_path(raw)
    stripped = raw.lstrip("/")
    explicit_domain = ""
    if stripped and not stripped.startswith(("projects/", "https://", "http://")) and "/" in stripped:
        explicit_domain = stripped.split("/", 1)[0].lower()

    parts = [p for p in rel_path.split("/") if p]
    project = parts[1] if len(parts) >= 2 and parts[0] == "projects" else ""
    scope_type = scope_val = collection = resource_id = inferred_domain = ""

    if len(parts) == 4 and parts[0] == "projects":
        collection, resource_id = parts[2], parts[3]
        if collection == "instances":
            inferred_domain = "sqladmin.googleapis.com"
    elif len(parts) == 5 and parts[0] == "projects" and parts[2] == "global":
        scope_type, scope_val, collection, resource_id = "global", "global", parts[3], parts[4]
        inferred_domain = "compute.googleapis.com"
    elif len(parts) == 6 and parts[0] == "projects" and parts[2] in ("regions", "zones", "locations"):
        scope_type, scope_val, collection, resource_id = parts[2], parts[3], parts[4], parts[5]
        if collection == "clusters":
            inferred_domain = "container.googleapis.com"
        elif scope_type in ("regions", "zones"):
            inferred_domain = "compute.googleapis.com"
    elif len(parts) > 4 and parts[0] == "projects":
        collection, resource_id = parts[-2], parts[-1]

    domain = explicit_domain or inferred_domain
    canonical = (
        "cloudsql.googleapis.com"
        if domain in ("sqladmin.googleapis.com", "cloudsql.googleapis.com")
        else domain
    )
    return ParsedGcpResource(
        service_domain=domain,
        canonical_domain=canonical,
        project=project,
        scope_type=scope_type,
        scope_val=scope_val,
        collection=collection,
        resource_id=resource_id,
        relative_path=rel_path,
    )


def extract_project_from_resource(res_uri: str, fallback_project: str) -> str:
    """Extracts an alphabetical GCP project ID from a resource URI when present."""
    candidate = parse_resource_uri(res_uri).project
    if candidate and not candidate.isdigit() and is_valid_project_id(candidate):
        return candidate
    return fallback_project


def sanitize_metadata_text(raw_text: str | None, max_len: int = 300) -> str:
    """Sanitizes untrusted GCP metadata strings before returning to LLM context."""
    if not raw_text:
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw_text)).strip()
    return re.sub(r"\s+", " ", cleaned)[:max_len]
