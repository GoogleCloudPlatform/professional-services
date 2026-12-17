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
"""Atlassian Confluence Cloud (v2) and Data Center (v1) REST API connectors."""

from __future__ import annotations

import base64
import datetime
import json
import math
from typing import Any, Iterator, List, Optional, Sequence, Tuple
import urllib.parse

from confluence_ingestion.core.acl_extractor import (
    AclExtractor,
    NoOpAclExtractor,
)
from confluence_ingestion.core.config import (
    AttachmentDescriptor,
    ConfluenceSourceConfig,
    DiscoveredDocumentStub,
    HydratedDocument,
)
from confluence_ingestion.core.http_client import RateLimitedHttpClient
from confluence_ingestion.core.link_resolver import (
    ConfluenceLinkGraphResolver,
    DiscoveredOutboundLink,
    HtmlAndStorageLinkExtractor,
    LinkResolutionResult,
)
from confluence_ingestion.core.watermark_store import parse_watermark_instant


def _escape_cql_string(value: str) -> str:
    """Escapes backslashes and double quotes for safe CQL string literals."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


class ConfluenceSourceConnector:
    """Confluence Cloud REST API v2 + v1 CQL connector with O(1) time bounds.

    Automatically dispatches to `ConfluenceDataCenterConnector` when
    `source_config.is_v1_api` is True (`api_version="v1"`).
    """

    REST_V1_PREFIX = "/wiki/rest/api"
    SPACES_API_V2_PATH = "/wiki/api/v2/spaces"
    PAGES_API_V2_PATH = "/wiki/api/v2/pages"
    CQL_SEARCH_PATH = "/wiki/rest/api/content/search"
    DEFAULT_CONTEXT_PATH = "/wiki"
    DEFAULT_ATTACHMENT_LIMIT = 100
    ALL_SPACES_TOKEN = "__ALL_SPACES__"
    MAX_IDS_PER_CQL_CLAUSE = 100

    def __new__(
        cls,
        source_config: ConfluenceSourceConfig,
        *args: Any,
        **kwargs: Any,
    ) -> "ConfluenceSourceConnector":
        if cls is ConfluenceSourceConnector and getattr(source_config,
                                                        "is_v1_api", False):
            return super().__new__(ConfluenceDataCenterConnector)
        return super().__new__(cls)

    def __init__(
        self,
        source_config: ConfluenceSourceConfig,
        http_client: RateLimitedHttpClient,
    ) -> None:
        self.source_config = source_config
        self.http_client = http_client
        self._cached_link_resolution: Optional[LinkResolutionResult] = None
        self._cached_target_page_ids: Optional[List[str]] = None

    def parse_confluence_basic_auth(self, raw_secret_payload: str) -> str:
        """Builds an HTTP `Authorization` header (`Basic` or `Bearer` PAT)."""
        secret_val = (raw_secret_payload or "").strip()
        email = self.source_config.explicit_email
        token = secret_val

        if secret_val.startswith("{"):
            try:
                parsed = json.loads(secret_val)
                email = (parsed.get("username") or parsed.get("email") or
                         parsed.get("userEmail") or email)
                token = (parsed.get("access_token") or parsed.get("pat") or
                         parsed.get("personal_access_token") or
                         parsed.get("password") or parsed.get("api_token") or
                         parsed.get("apiToken") or parsed.get("token") or "")
            except Exception:
                pass
        elif (":" in secret_val and not email and
              not self.source_config.is_bearer_auth):
            email, token = secret_val.split(":", 1)

        if self.source_config.is_bearer_auth:
            clean_token = token.strip()
            if clean_token.lower().startswith("bearer "):
                return clean_token
            return f"Bearer {clean_token}"

        raw_cred = f"{email}:{token}" if email else token
        b64 = base64.b64encode(raw_cred.encode("utf-8")).decode("utf-8")
        return f"Basic {b64}"

    def build_auth_header(self, raw_secret_payload: str) -> str:
        """Alias for `parse_confluence_basic_auth` supporting Basic and PAT."""
        return self.parse_confluence_basic_auth(raw_secret_payload)

    @staticmethod
    def _resolve_relative_url(base_url: str,
                              relative_link: str,
                              context_path: str = "") -> str:
        """Resolves relative `_links` URLs without duplicating context paths."""
        link = (relative_link or "").strip()
        if not link:
            return base_url
        if link.startswith(("http://", "https://")):
            return link
        ctx = (context_path or "").rstrip("/")
        if ctx and link.startswith(ctx):
            if base_url.endswith(ctx):
                return f"{base_url[:-len(ctx)]}{link}"
            return f"{base_url}{link}"
        if ctx and not base_url.endswith(ctx):
            return f"{base_url}{ctx}{link}"
        return f"{base_url}{link}"

    def resolve_page_id_by_title(self, auth_header: str, space_key: str,
                                 title: str) -> Optional[str]:
        """Resolves a `(space_key, title)` display link to a numeric page ID."""
        if not space_key or not title:
            return None
        base_url = self.source_config.normalized_base_url
        q_space = urllib.parse.quote(space_key, safe="")
        q_title = urllib.parse.quote(title, safe="")
        url = (f"{base_url}{self.REST_V1_PREFIX}/content"
               f"?spaceKey={q_space}&title={q_title}&limit=1")
        resp = self.http_client.execute_string_with_retry(
            url,
            headers={
                "Authorization": auth_header,
                "Accept": "application/json"
            },
        )
        if resp.status_code != 200:
            return None
        root = json.loads(resp.body.decode("utf-8"))
        results = root.get("results") or []
        if not results:
            return None
        pid = str(results[0].get("id", "")).strip()
        return pid if (pid and pid.isascii() and pid.isdigit()) else None

    def fetch_page_links_for_id(
            self,
            auth_header: str,
            page_id: str,
            hop_depth: int = 1) -> List[DiscoveredOutboundLink]:
        """Fetches a Confluence Cloud v2 ADF body and extracts outbound links."""
        base_url = self.source_config.normalized_base_url
        url = (f"{base_url}{self.PAGES_API_V2_PATH}/{page_id}"
               "?body-format=atlas_doc_format")
        resp = self.http_client.execute_string_with_retry(
            url,
            headers={
                "Authorization": auth_header,
                "Accept": "application/json"
            },
        )
        if resp.status_code != 200:
            return []
        root = json.loads(resp.body.decode("utf-8"))
        adf_str = str(((root.get("body") or {}).get("atlas_doc_format") or
                       {}).get("value", "{}"))
        return HtmlAndStorageLinkExtractor.extract_links_from_adf(
            raw_adf_json=adf_str,
            base_url=base_url,
            source_page_id=page_id,
            hop_depth=hop_depth,
        )

    def resolve_link_graph(self,
                           raw_secret_payload: str) -> LinkResolutionResult:
        """Executes multi-hop BFS link resolution from `seed_page_ids`."""
        if self._cached_link_resolution is not None:
            return self._cached_link_resolution

        seeds = self.source_config.parsed_seed_page_ids or (
            self.source_config.parsed_page_ids
            if self.source_config.max_link_hops > 0 else [])
        if not seeds:
            self._cached_link_resolution = LinkResolutionResult(
                seed_page_ids=[],
                discovered_page_ids=list(self.source_config.parsed_page_ids),
            )
            return self._cached_link_resolution

        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        resolver = ConfluenceLinkGraphResolver(
            base_url=self.source_config.normalized_base_url,
            fetch_page_links_fn=lambda pid, depth: self.fetch_page_links_for_id(
                auth, pid, depth),
            resolve_title_to_id_fn=lambda sp, title:
            (self.resolve_page_id_by_title(auth, sp, title)),
        )
        res = resolver.resolve_seed_pages(
            seed_page_ids=seeds,
            max_hops=self.source_config.effective_max_link_hops,
            max_discovered_pages=self.source_config.max_discovered_pages,
        )
        self._cached_link_resolution = res
        return res

    def resolve_target_page_ids(self, raw_secret_payload: str) -> List[str]:
        """Returns deduplicated explicit `page_ids` plus BFS `seed_page_ids`."""
        if self._cached_target_page_ids is not None:
            return list(self._cached_target_page_ids)

        ordered: List[str] = []
        seen = set()
        for pid in self.source_config.parsed_page_ids:
            if pid not in seen:
                seen.add(pid)
                ordered.append(pid)

        if (self.source_config.parsed_seed_page_ids or
                self.source_config.max_link_hops > 0):
            link_res = self.resolve_link_graph(raw_secret_payload)
            for pid in link_res.discovered_page_ids:
                if pid not in seen:
                    seen.add(pid)
                    ordered.append(pid)

        self._cached_target_page_ids = ordered
        return list(ordered)

    def discover_space_keys(self, raw_secret_payload: str) -> List[str]:
        """Discovers accessible Confluence Space keys via REST API v2."""
        if self.source_config.space_key_filter.strip():
            return [
                tok.strip()
                for tok in self.source_config.space_key_filter.split(",")
                if tok.strip()
            ]
        if self.source_config.has_explicit_or_seed_pages:
            return [self.ALL_SPACES_TOKEN]

        base_url = self.source_config.normalized_base_url
        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        spaces: List[str] = []
        next_url: Optional[str] = (
            f"{base_url}{self.SPACES_API_V2_PATH}?limit=100")
        while next_url:
            resp = self.http_client.execute_string_with_retry(
                next_url,
                headers={
                    "Authorization": auth,
                    "Accept": "application/json"
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Confluence Space discovery failed ({resp.status_code}): "
                    f"{resp.text[:250]}")
            root = json.loads(resp.body.decode("utf-8"))
            for node in root.get("results", []):
                key = str(node.get("key", "")).strip()
                if key and key not in spaces:
                    spaces.append(key)
            nxt = str((root.get("_links") or {}).get("next", "")).strip()
            if not nxt:
                next_url = None
            elif nxt.startswith("http"):
                next_url = nxt
            else:
                next_url = f"{base_url}{nxt}"
        return spaces

    def _build_ancestor_cql_clause(self) -> str:
        anc_ids = [
            tok.strip()
            for tok in self.source_config.ancestor_page_id.split(",")
            if tok.strip()
        ]
        if not anc_ids:
            return ""
        if len(anc_ids) == 1:
            return f" AND ancestor = {anc_ids[0]}"
        return f" AND ancestor IN ({', '.join(anc_ids)})"

    @staticmethod
    def _build_id_in_cql_clause(page_ids: Sequence[str]) -> str:
        clean_ids: List[str] = []
        for pid in page_ids:
            cleaned = str(pid).strip()
            if not cleaned:
                continue
            if not (cleaned.isascii() and cleaned.isdigit()):
                raise ValueError(
                    f"Invalid Confluence page ID {cleaned!r}; expected ASCII "
                    "digits.")
            clean_ids.append(cleaned)
        if not clean_ids:
            return ""
        if len(clean_ids) == 1:
            return f" AND id = {clean_ids[0]}"
        return f" AND id IN ({', '.join(clean_ids)})"

    @classmethod
    def _build_space_cql_clause(cls, spaces: Sequence[str]) -> str:
        real_spaces = [
            s.strip()
            for s in spaces
            if s.strip() and s.strip() != cls.ALL_SPACES_TOKEN
        ]
        if not real_spaces:
            return ""
        if len(real_spaces) == 1:
            return f' AND space = "{_escape_cql_string(real_spaces[0])}"'
        quoted = ", ".join(f'"{_escape_cql_string(s)}"' for s in real_spaces)
        return f" AND space IN ({quoted})"

    def discover_space_time_bounds(
        self, raw_secret_payload: str, space_key: str, raw_watermark_str: str
    ) -> Optional[Tuple[datetime.datetime, datetime.datetime, int]]:
        """Probes earliest/latest timestamps via two O(1) `limit=1` queries."""
        base_url = self.source_config.normalized_base_url
        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        wm_instant = parse_watermark_instant(raw_watermark_str)
        cql_day_str = wm_instant.strftime("%Y-%m-%d")

        anc_clause = self._build_ancestor_cql_clause()
        space_clause = self._build_space_cql_clause([space_key])

        def _fetch_boundary(
            order_dir: str,) -> Optional[Tuple[datetime.datetime, int]]:
            cql = (f"type IN (page, blogpost){space_clause}{anc_clause} "
                   f'AND lastModified >= "{cql_day_str}" '
                   f"ORDER BY lastModified {order_dir}")
            enc_cql = urllib.parse.quote(cql, safe="")
            url = (f"{base_url}{self.CQL_SEARCH_PATH}"
                   f"?cql={enc_cql}&limit=1&expand=version")
            resp = self.http_client.execute_string_with_retry(
                url,
                headers={
                    "Authorization": auth,
                    "Accept": "application/json"
                },
            )
            if resp.status_code != 200:
                return None
            root = json.loads(resp.body.decode("utf-8"))
            total = int(root.get("totalSize", 0))
            results = root.get("results") or []
            if not results:
                return None
            when_str = str(((results[0].get("version") or {}).get("when")) or
                           "").strip()
            return parse_watermark_instant(when_str), total

        asc = _fetch_boundary("ASC")
        desc = _fetch_boundary("DESC")
        if not asc or not desc:
            return None
        min_inst, total_count = asc
        max_inst, _ = desc
        if max_inst <= wm_instant:
            return None
        return min_inst, max_inst, total_count

    def _plan_explicit_id_slices(
        self,
        resolved_page_ids: Sequence[str],
        watermark_iso: str,
        target_spaces: Optional[Sequence[str]],
    ) -> List[Tuple[str, str, str]]:
        wm_instant = parse_watermark_instant(watermark_iso)
        cql_day_str = wm_instant.strftime("%Y-%m-%d")
        anc_clause = self._build_ancestor_cql_clause()
        explicit_spaces = ([
            s.strip()
            for s in self.source_config.space_key_filter.split(",")
            if s.strip()
        ] if self.source_config.space_key_filter.strip() else [
            s for s in (target_spaces or []) if s and s != self.ALL_SPACES_TOKEN
        ])
        space_clause = self._build_space_cql_clause(explicit_spaces)
        space_label = (explicit_spaces[0]
                       if len(explicit_spaces) == 1 else self.ALL_SPACES_TOKEN)
        planned: List[Tuple[str, str, str]] = []
        chunk_size = self.MAX_IDS_PER_CQL_CLAUSE
        for idx in range(0, len(resolved_page_ids), chunk_size):
            id_chunk = resolved_page_ids[idx:idx + chunk_size]
            id_clause = self._build_id_in_cql_clause(id_chunk)
            cql_query = (f"type IN (page, blogpost){space_clause}{anc_clause}"
                         f"{id_clause} "
                         f'AND lastModified >= "{cql_day_str}" '
                         "ORDER BY lastModified ASC")
            planned.append((space_label, cql_query, watermark_iso))
        return planned

    def plan_cql_slices(
        self,
        raw_secret_payload: str,
        watermark_iso: str,
        target_spaces: Optional[Sequence[str]] = None,
    ) -> List[Tuple[str, str, str]]:
        """Plans `(space_key, cql_query, watermark_iso)` windows in O(1)."""
        resolved_page_ids = self.resolve_target_page_ids(raw_secret_payload)
        if resolved_page_ids:
            return self._plan_explicit_id_slices(resolved_page_ids,
                                                 watermark_iso, target_spaces)

        spaces = (list(target_spaces) if target_spaces is not None else
                  self.discover_space_keys(raw_secret_payload))
        if not spaces:
            return []

        slices_per_space = max(
            1,
            math.ceil(self.source_config.max_http_partitions / len(spaces)),
        )
        epoch_date = datetime.date(1970, 1, 1)
        anc_clause = self._build_ancestor_cql_clause()
        planned: List[Tuple[str, str, str]] = []

        for space_key in spaces:
            bounds = self.discover_space_time_bounds(raw_secret_payload,
                                                     space_key, watermark_iso)
            if bounds is None:
                continue
            min_inst, max_inst, total_count = bounds
            min_day = (min_inst.date() - epoch_date).days
            max_day = (max_inst.date() - epoch_date).days + 1
            span = max(1, max_day - min_day)
            num_windows = max(
                1,
                min(
                    span,
                    max(
                        slices_per_space,
                        math.ceil(total_count /
                                  max(1, self.source_config.cql_page_size)),
                    ),
                ),
            )
            step = max(1, math.ceil(span / num_windows))
            escaped_space = _escape_cql_string(space_key)
            for w_idx in range(num_windows):
                w_start = min_day + w_idx * step
                w_end = min(max_day, w_start + step)
                if w_start >= max_day:
                    continue
                start_str = (
                    epoch_date +
                    datetime.timedelta(days=w_start)).strftime("%Y-%m-%d")
                end_str = (epoch_date +
                           datetime.timedelta(days=w_end)).strftime("%Y-%m-%d")
                cql_query = (
                    f'type IN (page, blogpost) AND space = "{escaped_space}"'
                    f"{anc_clause} "
                    f'AND lastModified >= "{start_str}" '
                    f'AND lastModified < "{end_str}" '
                    "ORDER BY lastModified ASC")
                planned.append((space_key, cql_query, watermark_iso))
        return planned

    def stream_modified_stubs(
        self,
        raw_secret_payload: str,
        cql_query: str,
        watermark_str: str,
        space_key_opt: Optional[str] = None,
    ) -> Iterator[DiscoveredDocumentStub]:
        """Lazily streams CQL document stubs filtering `when > wm_instant`."""
        base_url = self.source_config.normalized_base_url
        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        enc_cql = urllib.parse.quote(cql_query, safe="")
        wm_instant = parse_watermark_instant(watermark_str)
        fallback_space = ("" if not space_key_opt or space_key_opt
                          == self.ALL_SPACES_TOKEN else space_key_opt)

        next_url: Optional[str] = (
            f"{base_url}{self.CQL_SEARCH_PATH}?cql={enc_cql}"
            f"&limit={self.source_config.cql_page_size}&expand=version,space")
        while next_url:
            resp = self.http_client.execute_string_with_retry(
                next_url,
                headers={
                    "Authorization": auth,
                    "Accept": "application/json"
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Confluence CQL discovery failed ({resp.status_code}): "
                    f"{resp.text[:250]}")
            root = json.loads(resp.body.decode("utf-8"))
            for node in root.get("results", []):
                pid = str(node.get("id", "")).strip()
                when_str = str(((node.get("version") or {}).get("when")) or "")
                mod_instant = parse_watermark_instant(when_str)
                if pid and mod_instant > wm_instant:
                    yield DiscoveredDocumentStub(
                        document_id=pid,
                        container_key=str(
                            (node.get("space") or {}).get("key") or
                            fallback_space),
                        content_type=str(node.get("type", "page")),
                        status=str(node.get("status", "current")),
                        version_number=int((node.get("version") or
                                            {}).get("number", 1)),
                        last_modified_at_iso=when_str,
                    )
            links = root.get("_links") or {}
            context_path = str(links.get("context", self.DEFAULT_CONTEXT_PATH))
            next_link = str(links.get("next", "")).strip()
            next_url = (self._resolve_relative_url(
                base_url, next_link, context_path) if next_link else None)

    def _fetch_ancestors(self, auth: str, page_id: str,
                         content_type: str) -> List[Tuple[str, str]]:
        if content_type != "page":
            return []
        url = (f"{self.source_config.normalized_base_url}"
               f"{self.REST_V1_PREFIX}/content/{page_id}?expand=ancestors")
        resp = self.http_client.execute_string_with_retry(
            url, headers={
                "Authorization": auth,
                "Accept": "application/json"
            })
        if resp.status_code != 200:
            return []
        root = json.loads(resp.body.decode("utf-8"))
        out: List[Tuple[str, str]] = []
        for anc in root.get("ancestors") or []:
            aid = str(anc.get("id", "")).strip()
            title = str(anc.get("title", "")).strip()
            if aid:
                out.append((aid, title))
        return out

    def _fetch_attachments(self, auth: str, endpoint: str,
                           page_id: str) -> List[AttachmentDescriptor]:
        base_url = self.source_config.normalized_base_url
        url = (f"{base_url}/wiki/api/v2/{endpoint}/{page_id}/attachments"
               f"?limit={self.DEFAULT_ATTACHMENT_LIMIT}")
        resp = self.http_client.execute_string_with_retry(
            url, headers={
                "Authorization": auth,
                "Accept": "application/json"
            })
        if resp.status_code != 200:
            return []
        root = json.loads(resp.body.decode("utf-8"))
        atts: List[AttachmentDescriptor] = []
        for node in root.get("results") or []:
            raw_dl = (str(node.get("downloadLink", "")).strip() or str(
                (node.get("_links") or {}).get("download", "")).strip())
            if not raw_dl:
                continue
            full_url = self._resolve_relative_url(base_url, raw_dl, "/wiki")
            atts.append(
                AttachmentDescriptor(
                    attachment_id=str(node.get("id", "")),
                    title=str(node.get("title", "attachment")),
                    media_type=str(
                        node.get("mediaType", "application/octet-stream")),
                    version=str((node.get("version") or {}).get("number", 1)),
                    download_url=full_url,
                ))
        return atts

    def open_attachment_stream(self, download_url: str,
                               auth_header: str) -> Any:
        """Opens a streaming HTTP response for a binary attachment."""
        resp = self.http_client.open_binary_stream_with_retry(
            download_url, headers={"Authorization": auth_header})
        if resp.status_code != 200:
            resp.close()
            raise RuntimeError(
                f"Failed to stream attachment ({resp.status_code}) from "
                f"{download_url}")
        return resp

    def hydrate_document(
        self,
        auth_header: str,
        stub: DiscoveredDocumentStub,
        acl_extractor: Optional[AclExtractor] = None,
    ) -> HydratedDocument:
        """Hydrates ADF AST, ancestors, labels, attachments, and ACLs."""
        extractor = acl_extractor or NoOpAclExtractor()
        base_url = self.source_config.normalized_base_url
        endpoint = "blogposts" if stub.content_type == "blogpost" else "pages"
        url = (f"{base_url}/wiki/api/v2/{endpoint}/{stub.document_id}"
               "?body-format=atlas_doc_format&include-labels=true")
        resp = self.http_client.execute_string_with_retry(
            url,
            headers={
                "Authorization": auth_header,
                "Accept": "application/json"
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Confluence REST v2 hydration failed ({resp.status_code}) "
                f"for page={stub.document_id}")
        root = json.loads(resp.body.decode("utf-8"))
        adf_str = str(((root.get("body") or {}).get("atlas_doc_format") or
                       {}).get("value", "{}"))
        created_at = str(root.get("createdAt", "1970-01-01T00:00:00Z"))
        ancestors = self._fetch_ancestors(auth_header, stub.document_id,
                                          stub.content_type)
        ancestor_ids = [pair[0] for pair in ancestors]
        ancestor_titles = [pair[1] for pair in ancestors if pair[1]]
        acl_grants = extractor.extract_grant_records(auth_header,
                                                     stub.document_id,
                                                     stub.container_key,
                                                     ancestor_ids)
        acls = sorted(
            f"{g.principal_type.lower()}:{g.principal_id}" for g in acl_grants)
        attachments = self._fetch_attachments(auth_header, endpoint,
                                              stub.document_id)
        extracted_links = HtmlAndStorageLinkExtractor.extract_links_from_adf(
            raw_adf_json=adf_str,
            base_url=base_url,
            source_page_id=stub.document_id,
            hop_depth=1,
        )
        extra_atts = (
            HtmlAndStorageLinkExtractor.build_cross_page_attachment_descriptors(
                extracted_links, attachments))
        if extra_atts:
            attachments = list(attachments) + extra_atts
        labels = [
            str(lbl.get("name", "")).strip()
            for lbl in ((root.get("labels") or {}).get("results") or [])
            if str(lbl.get("name", "")).strip()
        ]
        parent_id = root.get("parentId")
        parent_id_opt = (str(parent_id) if parent_id is not None and
                         str(parent_id).strip() not in ("", "null") else None)
        last_mod = str((root.get("version") or {}).get("createdAt", created_at))
        webui = str((root.get("_links") or {}).get("webui", ""))

        return HydratedDocument(
            document_id=stub.document_id,
            container_id=str(root.get("spaceId", "")),
            container_key=stub.container_key,
            content_type=stub.content_type,
            title=str(root.get("title", "")),
            status=stub.status,
            version_number=stub.version_number,
            author_id=str(root.get("authorId", "")),
            parent_id_opt=parent_id_opt,
            ancestor_ids=ancestor_ids,
            ancestor_titles=ancestor_titles,
            labels=labels,
            acl_principals=acls,
            acl_grants=acl_grants,
            raw_ast_json=adf_str,
            markdown_body="",
            html_body="",
            content_format="markdown",
            attachments=attachments,
            outbound_links=[lnk.to_dict() for lnk in extracted_links],
            source_webui_url=f"{base_url}/wiki{webui}",
            created_at_iso=created_at,
            last_modified_at_iso=last_mod,
        )

    def discover_trashed_stubs(
            self, raw_secret_payload: str, space_key: str,
            raw_watermark_str: str) -> List[DiscoveredDocumentStub]:
        """Discovers pages trashed since `raw_watermark_str`."""
        if not self.source_config.include_trashed:
            return []
        base_url = self.source_config.normalized_base_url
        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        wm_instant = parse_watermark_instant(raw_watermark_str)
        cql_day_str = wm_instant.strftime("%Y-%m-%d")
        anc_clause = self._build_ancestor_cql_clause()
        space_clause = self._build_space_cql_clause([space_key])
        resolved_ids = self.resolve_target_page_ids(raw_secret_payload)
        if not space_clause and not resolved_ids and not anc_clause:
            return []

        id_chunks: List[Sequence[str]] = ([
            resolved_ids[i:i + self.MAX_IDS_PER_CQL_CLAUSE]
            for i in range(0, len(resolved_ids), self.MAX_IDS_PER_CQL_CLAUSE)
        ] if resolved_ids else [[]])
        fallback_space = "" if space_key == self.ALL_SPACES_TOKEN else space_key
        out: List[DiscoveredDocumentStub] = []
        seen_ids = set()

        for id_chunk in id_chunks:
            id_clause = self._build_id_in_cql_clause(id_chunk)
            cql = ("type IN (page, blogpost) AND status = trashed"
                   f"{space_clause}{anc_clause}{id_clause} "
                   f'AND lastModified >= "{cql_day_str}" '
                   "ORDER BY lastModified ASC")
            enc_cql = urllib.parse.quote(cql, safe="")
            next_url: Optional[str] = (
                f"{base_url}{self.CQL_SEARCH_PATH}?cql={enc_cql}"
                f"&limit={self.source_config.cql_page_size}"
                "&expand=version,space")
            while next_url:
                resp = self.http_client.execute_string_with_retry(
                    next_url,
                    headers={
                        "Authorization": auth,
                        "Accept": "application/json",
                    },
                )
                if resp.status_code != 200:
                    break
                root = json.loads(resp.body.decode("utf-8"))
                for node in root.get("results") or []:
                    pid = str(node.get("id", "")).strip()
                    when_str = str(((node.get("version") or {}).get("when")) or
                                   "")
                    if (pid and pid not in seen_ids and
                            parse_watermark_instant(when_str) > wm_instant):
                        seen_ids.add(pid)
                        out.append(
                            DiscoveredDocumentStub(
                                document_id=pid,
                                container_key=str(
                                    (node.get("space") or {}).get("key") or
                                    fallback_space),
                                content_type=str(node.get("type", "page")),
                                status="DELETED",
                                version_number=int((node.get("version") or
                                                    {}).get("number", 1)),
                                last_modified_at_iso=when_str,
                            ))
                links = root.get("_links") or {}
                context_path = str(
                    links.get("context", self.DEFAULT_CONTEXT_PATH))
                next_link = str(links.get("next", "")).strip()
                next_url = (self._resolve_relative_url(
                    base_url, next_link, context_path) if next_link else None)
        return out


class ConfluenceCloudConnector(ConfluenceSourceConnector):
    """Explicit Confluence Cloud REST API v2 connector subclass."""


class ConfluenceDataCenterConnector(ConfluenceSourceConnector):
    """Confluence Data Center / Server REST API v1 connector subclass."""

    REST_V1_PREFIX = "/rest/api"
    SPACES_API_V1_PATH = "/rest/api/space"
    CONTENT_API_V1_PATH = "/rest/api/content"
    CQL_SEARCH_PATH = "/rest/api/content/search"
    DEFAULT_CONTEXT_PATH = ""

    def fetch_page_links_for_id(
            self,
            auth_header: str,
            page_id: str,
            hop_depth: int = 1) -> List[DiscoveredOutboundLink]:
        """Fetches Data Center v1 HTML/XHTML and extracts outbound links."""
        base_url = self.source_config.normalized_base_url
        url = (f"{base_url}{self.CONTENT_API_V1_PATH}/{page_id}"
               "?expand=body.view,body.storage")
        resp = self.http_client.execute_string_with_retry(
            url,
            headers={
                "Authorization": auth_header,
                "Accept": "application/json"
            },
        )
        if resp.status_code != 200:
            return []
        root = json.loads(resp.body.decode("utf-8"))
        body_obj = root.get("body") or {}
        view_html = str(((body_obj.get("view") or {}).get("value")) or "")
        storage_xhtml = str(((body_obj.get("storage") or {}).get("value")) or
                            "")
        combined = f"{view_html}\n{storage_xhtml}".strip()
        return HtmlAndStorageLinkExtractor.extract_links_from_html(
            html_or_storage=combined,
            base_url=base_url,
            source_page_id=page_id,
            hop_depth=hop_depth,
        )

    def discover_space_keys(self, raw_secret_payload: str) -> List[str]:
        """Discovers accessible Space keys via REST API v1."""
        if self.source_config.space_key_filter.strip():
            return [
                tok.strip()
                for tok in self.source_config.space_key_filter.split(",")
                if tok.strip()
            ]
        if self.source_config.has_explicit_or_seed_pages:
            return [self.ALL_SPACES_TOKEN]

        base_url = self.source_config.normalized_base_url
        auth = self.parse_confluence_basic_auth(raw_secret_payload)
        spaces: List[str] = []
        next_url: Optional[str] = (
            f"{base_url}{self.SPACES_API_V1_PATH}?limit=100")
        while next_url:
            resp = self.http_client.execute_string_with_retry(
                next_url,
                headers={
                    "Authorization": auth,
                    "Accept": "application/json"
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Confluence v1 Space discovery failed "
                                   f"({resp.status_code}): {resp.text[:250]}")
            root = json.loads(resp.body.decode("utf-8"))
            for node in root.get("results", []):
                key = str(node.get("key", "")).strip()
                if key and key not in spaces:
                    spaces.append(key)
            links = root.get("_links") or {}
            context_path = str(links.get("context", self.DEFAULT_CONTEXT_PATH))
            nxt = str(links.get("next", "")).strip()
            next_url = (self._resolve_relative_url(base_url, nxt, context_path)
                        if nxt else None)
        return spaces

    def _fetch_attachments(self, auth: str, endpoint: str,
                           page_id: str) -> List[AttachmentDescriptor]:
        del endpoint
        base_url = self.source_config.normalized_base_url
        url = (
            f"{base_url}{self.CONTENT_API_V1_PATH}/{page_id}/child/attachment"
            f"?limit={self.DEFAULT_ATTACHMENT_LIMIT}")
        resp = self.http_client.execute_string_with_retry(
            url, headers={
                "Authorization": auth,
                "Accept": "application/json"
            })
        if resp.status_code != 200:
            return []
        root = json.loads(resp.body.decode("utf-8"))
        links = root.get("_links") or {}
        context_path = str(links.get("context", self.DEFAULT_CONTEXT_PATH))
        atts: List[AttachmentDescriptor] = []
        for node in root.get("results") or []:
            node_links = node.get("_links") or {}
            raw_dl = (str(node_links.get("download", "")).strip() or
                      str(node.get("downloadLink", "")).strip())
            if not raw_dl:
                continue
            full_url = self._resolve_relative_url(base_url, raw_dl,
                                                  context_path)
            media_type = str((node.get("metadata") or {}).get("mediaType") or
                             (node.get("extensions") or {}).get("mediaType") or
                             node.get("mediaType") or
                             "application/octet-stream").strip()
            atts.append(
                AttachmentDescriptor(
                    attachment_id=str(node.get("id", "")),
                    title=str(node.get("title", "attachment")),
                    media_type=media_type,
                    version=str((node.get("version") or {}).get("number", 1)),
                    download_url=full_url,
                ))
        return atts

    def hydrate_document(
        self,
        auth_header: str,
        stub: DiscoveredDocumentStub,
        acl_extractor: Optional[AclExtractor] = None,
    ) -> HydratedDocument:
        """Hydrates HTML (`body.view` / `body.storage`), attachments & ACLs."""
        extractor = acl_extractor or NoOpAclExtractor()
        base_url = self.source_config.normalized_base_url
        expand_fields = ("body.view,body.storage,version,space,ancestors,"
                         "history,metadata.labels")
        url = (f"{base_url}{self.CONTENT_API_V1_PATH}/{stub.document_id}"
               f"?expand={expand_fields}")
        resp = self.http_client.execute_string_with_retry(
            url,
            headers={
                "Authorization": auth_header,
                "Accept": "application/json"
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Confluence REST v1 hydration failed ({resp.status_code}) "
                f"for content={stub.document_id}")
        root = json.loads(resp.body.decode("utf-8"))
        body_obj = root.get("body") or {}
        preferred_fmt = self.source_config.resolved_body_format
        fallback_fmt = "storage" if preferred_fmt == "view" else "view"
        html_body = str(((body_obj.get(preferred_fmt) or {}).get("value")) or
                        ((body_obj.get(fallback_fmt) or {}).get("value")) or "")

        raw_ancestors = ((root.get("ancestors") or [])
                         if stub.content_type == "page" else [])
        ancestor_ids: List[str] = []
        ancestor_titles: List[str] = []
        for anc in raw_ancestors:
            aid = str(anc.get("id", "")).strip()
            atitle = str(anc.get("title", "")).strip()
            if aid:
                ancestor_ids.append(aid)
                if atitle:
                    ancestor_titles.append(atitle)
        parent_id_opt = ancestor_ids[-1] if ancestor_ids else None

        space_obj = root.get("space") or {}
        container_id = str(space_obj.get("id", ""))
        container_key = (stub.container_key or
                         str(space_obj.get("key", "")).strip())
        if container_key == self.ALL_SPACES_TOKEN:
            container_key = str(space_obj.get("key", "")).strip()

        acl_grants = extractor.extract_grant_records(auth_header,
                                                     stub.document_id,
                                                     container_key,
                                                     ancestor_ids)
        acls = sorted(
            f"{g.principal_type.lower()}:{g.principal_id}" for g in acl_grants)
        attachments = self._fetch_attachments(auth_header, "content",
                                              stub.document_id)
        extracted_links = HtmlAndStorageLinkExtractor.extract_links_from_html(
            html_or_storage=html_body,
            base_url=base_url,
            source_page_id=stub.document_id,
            hop_depth=1,
        )
        extra_atts = (
            HtmlAndStorageLinkExtractor.build_cross_page_attachment_descriptors(
                extracted_links, attachments))
        if extra_atts:
            attachments = list(attachments) + extra_atts

        meta_labels = (((root.get("metadata") or {}).get("labels") or
                        {}).get("results") or
                       ((root.get("labels") or {}).get("results")) or [])
        labels = [
            str(lbl.get("name", "")).strip()
            for lbl in meta_labels
            if str(lbl.get("name", "")).strip()
        ]

        history_obj = root.get("history") or {}
        version_obj = root.get("version") or {}
        created_by = history_obj.get("createdBy") or version_obj.get("by") or {}
        author_id = str(
            created_by.get("username") or created_by.get("userKey") or
            created_by.get("accountId") or root.get("authorId") or "").strip()
        created_at = str(
            history_obj.get("createdDate") or version_obj.get("when") or
            "1970-01-01T00:00:00Z")
        last_mod = str(version_obj.get("when") or created_at)

        links = root.get("_links") or {}
        context_path = str(links.get("context", self.DEFAULT_CONTEXT_PATH))
        webui = str(links.get("webui", "")).strip()
        source_webui_url = (self._resolve_relative_url(
            base_url, webui, context_path) if webui else base_url)

        return HydratedDocument(
            document_id=stub.document_id,
            container_id=container_id,
            container_key=container_key,
            content_type=stub.content_type,
            title=str(root.get("title", "")),
            status=stub.status,
            version_number=stub.version_number,
            author_id=author_id,
            parent_id_opt=parent_id_opt,
            ancestor_ids=ancestor_ids,
            ancestor_titles=ancestor_titles,
            labels=labels,
            acl_principals=acls,
            acl_grants=acl_grants,
            raw_ast_json="{}",
            markdown_body="",
            html_body=html_body,
            content_format="html",
            attachments=attachments,
            outbound_links=[lnk.to_dict() for lnk in extracted_links],
            source_webui_url=source_webui_url,
            created_at_iso=created_at,
            last_modified_at_iso=last_mod,
        )


class ConfluenceConnectorFactory:
    """Factory creating a Cloud v2 or Data Center v1 Confluence connector."""

    @staticmethod
    def create(
        source_config: ConfluenceSourceConfig,
        http_client: RateLimitedHttpClient,
    ) -> ConfluenceSourceConnector:
        """Returns `ConfluenceDataCenterConnector` (v1) or Cloud (v2)."""
        if source_config.is_v1_api:
            return ConfluenceDataCenterConnector(source_config, http_client)
        return ConfluenceCloudConnector(source_config, http_client)
