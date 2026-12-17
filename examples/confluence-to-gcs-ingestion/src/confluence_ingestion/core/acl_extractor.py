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
"""Pluggable Confluence read-restriction ACL extraction strategies."""

from __future__ import annotations

import abc
import json
from typing import Dict, List, Optional, Set

from confluence_ingestion.core.config import (
    AclGrantRecord,
    ConfluenceSourceConfig,
)
from confluence_ingestion.core.http_client import RateLimitedHttpClient


class AclExtractor(abc.ABC):
    """Strategy interface for extracting Confluence read-restriction grants."""

    def extract_principals(
        self,
        auth_header: str,
        page_id: str,
        space_key: str,
        ancestor_ids: List[str],
    ) -> List[str]:
        """Returns sorted `<principal_type>:<principal_id>` strings."""
        return sorted(f"{grant.principal_type.lower()}:{grant.principal_id}"
                      for grant in self.extract_grant_records(
                          auth_header, page_id, space_key, ancestor_ids))

    @abc.abstractmethod
    def extract_grant_records(
        self,
        auth_header: str,
        page_id: str,
        space_key: str,
        ancestor_ids: List[str],
    ) -> List[AclGrantRecord]:
        """Extracts structured `AclGrantRecord` items for `page_id`."""
        raise NotImplementedError


class NoOpAclExtractor(AclExtractor):
    """Default zero-overhead strategy making 0 HTTP calls."""

    def extract_grant_records(
        self,
        auth_header: str,
        page_id: str,
        space_key: str,
        ancestor_ids: List[str],
    ) -> List[AclGrantRecord]:
        return []


class ConfluenceRestrictionAclExtractor(AclExtractor):
    """Opt-in Confluence REST API v1 read-restriction extractor."""

    CONTENT_RESTRICTION_PATH = "/wiki/rest/api/content"

    def __init__(
        self,
        base_url: str,
        http_client: RateLimitedHttpClient,
        content_restriction_path: str = CONTENT_RESTRICTION_PATH,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.http_client = http_client
        self.content_restriction_path = content_restriction_path.rstrip("/")
        self._restriction_cache: Dict[str, Set[str]] = {}

    def _fetch_node_principals(self, auth_header: str, cid: str) -> Set[str]:
        if cid not in self._restriction_cache:
            url = (f"{self.base_url}{self.content_restriction_path}/{cid}"
                   "/restriction/byOperation/read")
            resp = self.http_client.execute_string_with_retry(
                url,
                headers={
                    "Authorization": auth_header,
                    "Accept": "application/json",
                },
            )
            principals: Set[str] = set()
            if resp.status_code == 200:
                data = json.loads(resp.body.decode("utf-8"))
                restr = data.get("restrictions") or {}
                for user_entry in (((restr.get("user") or {}).get("results")) or
                                   []):
                    acct = str(
                        user_entry.get("accountId") or
                        user_entry.get("username") or
                        user_entry.get("userKey") or "").strip()
                    if acct:
                        principals.add(f"USER:{acct}")
                for group_entry in (((restr.get("group") or {}).get("results"))
                                    or []):
                    gname = str(group_entry.get("name", "")).strip()
                    if gname:
                        principals.add(f"GROUP:{gname}")
            self._restriction_cache[cid] = principals
        return self._restriction_cache[cid]

    def extract_grant_records(
        self,
        auth_header: str,
        page_id: str,
        space_key: str,
        ancestor_ids: List[str],
    ) -> List[AclGrantRecord]:
        inherited_opt: Optional[Set[str]] = None
        for anc_id in ancestor_ids:
            anc_set = self._fetch_node_principals(auth_header, anc_id)
            if anc_set:
                inherited_opt = (anc_set if inherited_opt is None else
                                 (inherited_opt & anc_set))

        explicit_page_set = self._fetch_node_principals(auth_header, page_id)
        has_explicit_override = len(explicit_page_set) > 0

        if has_explicit_override:
            effective = (explicit_page_set if inherited_opt is None else
                         (inherited_opt & explicit_page_set))
        else:
            effective = (inherited_opt if inherited_opt is not None else
                         {f"SPACE:{space_key}:readers"})

        out: List[AclGrantRecord] = []
        for token in sorted(effective):
            p_type, _, p_id = token.partition(":")
            out.append(
                AclGrantRecord(
                    document_id=page_id,
                    container_key=space_key,
                    principal_type=p_type or "USER",
                    principal_id=p_id or token,
                    is_inherited=not has_explicit_override,
                ))
        return out


class AclExtractorFactory:
    """Factory creating `AclExtractor` instances based on `include_acls`."""

    @staticmethod
    def create(config: ConfluenceSourceConfig,
               http_client: RateLimitedHttpClient) -> AclExtractor:
        """Returns a restriction extractor when `include_acls` is True."""
        if config.include_acls:
            return ConfluenceRestrictionAclExtractor(
                config.normalized_base_url,
                http_client,
                content_restriction_path=f"{config.rest_api_prefix}/content",
            )
        return NoOpAclExtractor()
