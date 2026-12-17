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
"""Multi-hop Confluence hyperlink and cross-page attachment resolver."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
import urllib.parse

from confluence_ingestion.core.config import AttachmentDescriptor

logger = logging.getLogger(__name__)

IGNORED_CONFLUENCE_ACTIONS: Tuple[str, ...] = (
    "createpage.action",
    "editpage.action",
    "diffpages.action",
    "diffpagesbyversion.action",
    "reorderpages.action",
    "viewinfo.action",
    "viewpreviousversions.action",
    "login.action",
    "logout.action",
    "/plugins/gliffy/viewer.action",
)


@dataclass(frozen=True)
class DiscoveredOutboundLink:
    """Represents a resolved Confluence page or attachment reference."""

    source_page_id: str
    target_url: str
    target_type: str
    target_page_id: str = ""
    target_space_key: str = ""
    target_title: str = ""
    attachment_filename: str = ""
    link_text: str = ""
    hop_depth: int = 1

    def to_dict(self) -> Dict[str, Any]:
        """Serializes the outbound link for JSON sidecars and lineage."""
        payload: Dict[str, Any] = {
            "source_page_id": self.source_page_id,
            "target_url": self.target_url,
            "target_type": self.target_type,
            "hop_depth": self.hop_depth,
        }
        if self.target_page_id:
            payload["target_page_id"] = self.target_page_id
        if self.target_space_key:
            payload["target_space_key"] = self.target_space_key
        if self.target_title:
            payload["target_title"] = self.target_title
        if self.attachment_filename:
            payload["attachment_filename"] = self.attachment_filename
        if self.link_text:
            payload["link_text"] = self.link_text
        return payload


@dataclass(frozen=True)
class LinkResolutionResult:
    """Aggregated output of multi-hop BFS Confluence link discovery."""

    seed_page_ids: List[str]
    discovered_page_ids: List[str]
    direct_attachment_links: List[DiscoveredOutboundLink] = field(
        default_factory=list)
    all_edges: List[DiscoveredOutboundLink] = field(default_factory=list)


class _ConfluenceHtmlTagParser(HTMLParser):
    """Extracts `<a>`, `<img>`, and `<ri:...>` candidates from HTML/XHTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.raw_candidates: List[Tuple[str, Dict[str, str], str]] = []
        self._active_a_attrs: Optional[Dict[str, str]] = None
        self._active_a_text: List[str] = []

    def handle_starttag(self, tag: str,
                        attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = {str(k).lower(): str(v or "").strip() for k, v in attrs if k}
        tag_lower = tag.lower()
        if tag_lower == "a":
            self._active_a_attrs = attr_map
            self._active_a_text = []
        elif tag_lower == "img":
            self.raw_candidates.append(
                ("img", attr_map, attr_map.get("alt", "")))
        elif tag_lower in ("ri:page", "ri:attachment"):
            self.raw_candidates.append((tag_lower, attr_map, ""))

    def handle_data(self, data: str) -> None:
        if self._active_a_attrs is not None and data:
            self._active_a_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active_a_attrs is not None:
            text = " ".join("".join(self._active_a_text).split()).strip()
            self.raw_candidates.append(("a", self._active_a_attrs, text))
            self._active_a_attrs = None
            self._active_a_text = []


class HtmlAndStorageLinkExtractor:
    """Extracts Confluence links from HTML, Storage XHTML, and ADF JSON."""

    SPACE_PAGE_PATH_RE = re.compile(
        r"/(?:wiki/|confluence/)?(?:spaces/([^/?#]+)/)?"
        r"(?:pages|blog(?:/\d{4}/\d{2}/\d{2})?)/(\d+)(?:/([^?#]*))?",
        re.IGNORECASE,
    )
    DISPLAY_PRETTY_PATH_RE = re.compile(
        r"/(?:wiki/|confluence/)?display/([^/?#]+)/([^?#]+)",
        re.IGNORECASE,
    )
    ATTACHMENT_DOWNLOAD_PATH_RE = re.compile(
        r"/(?:wiki/|confluence/)?download/(?:attachments|thumbnails)/"
        r"(\d+)/([^?#]+)",
        re.IGNORECASE,
    )
    RI_PAGE_TAG_RE = re.compile(r"<ri:page\b([^>]*)/?>",
                                re.IGNORECASE | re.DOTALL)
    RI_ATTACHMENT_TAG_RE = re.compile(r"<ri:attachment\b([^>]*)/?>",
                                      re.IGNORECASE | re.DOTALL)
    XML_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*["\']([^"\']*)["\']')

    @classmethod
    def resolve_against_base(cls, base_url: str, raw_href: str) -> str:
        """Resolves a relative href without duplicating context paths."""
        href = (raw_href or "").strip()
        if not href:
            return ""
        if href.startswith(("http://", "https://")):
            return href
        parsed_base = urllib.parse.urlparse(base_url.rstrip("/"))
        origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
        base_path = parsed_base.path.rstrip("/")
        if href.startswith("/"):
            if base_path and (href == base_path or
                              href.startswith(f"{base_path}/")):
                return f"{origin}{href}"
            return f"{origin}{base_path}{href}"
        return f"{base_url.rstrip('/')}/{href.lstrip('/')}"

    @classmethod
    def _classify_storage_tag(
        cls,
        attr_map: Dict[str, str],
        base_url: str,
        source_page_id: str,
        link_text: str,
        hop_depth: int,
    ) -> Optional[DiscoveredOutboundLink]:
        ri_space = attr_map.get("ri:space-key", "").strip()
        ri_title = attr_map.get("ri:content-title", "").strip()
        ri_file = attr_map.get("ri:filename", "").strip()
        if ri_file:
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=f"attachment:{ri_file}",
                target_type="confluence_attachment",
                target_page_id=source_page_id,
                target_space_key=ri_space,
                target_title=ri_title,
                attachment_filename=ri_file,
                link_text=link_text or ri_file,
                hop_depth=hop_depth,
            )
        if ri_title:
            display_url = cls.resolve_against_base(
                base_url,
                f"/display/{urllib.parse.quote(ri_space or '~')}/"
                f"{urllib.parse.quote_plus(ri_title)}",
            )
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=display_url,
                target_type="confluence_page",
                target_space_key=ri_space,
                target_title=ri_title,
                link_text=link_text or ri_title,
                hop_depth=hop_depth,
            )
        return None

    @classmethod
    def classify_url(
        cls,
        raw_href: str,
        base_url: str,
        source_page_id: str,
        attrs: Optional[Dict[str, str]] = None,
        link_text: str = "",
        hop_depth: int = 1,
    ) -> Optional[DiscoveredOutboundLink]:
        """Classifies a Confluence link into page or attachment targets."""
        attr_map = attrs or {}
        href = (raw_href or "").strip()
        if not href:
            return cls._classify_storage_tag(attr_map, base_url, source_page_id,
                                             link_text, hop_depth)

        lower_href = href.lower()
        if (href.startswith(
            ("#", "javascript:", "mailto:", "tel:", "data:")) or "${" in href or
                any(act in lower_href for act in IGNORED_CONFLUENCE_ACTIONS) or
                "/images/icons/" in lower_href or
            ("/s/" in lower_href and "/_/images/" in lower_href)):
            return None

        full_url = cls.resolve_against_base(base_url, href)
        parsed_full = urllib.parse.urlparse(full_url)
        parsed_base = urllib.parse.urlparse(base_url.rstrip("/"))
        if (parsed_full.netloc and
                parsed_full.netloc.lower() != parsed_base.netloc.lower()):
            return None

        return cls._match_same_host_url(
            full_url=full_url,
            parsed_full=parsed_full,
            attr_map=attr_map,
            source_page_id=source_page_id,
            link_text=link_text,
            hop_depth=hop_depth,
        )

    @classmethod
    def _match_same_host_url(
        cls,
        full_url: str,
        parsed_full: urllib.parse.ParseResult,
        attr_map: Dict[str, str],
        source_page_id: str,
        link_text: str,
        hop_depth: int,
    ) -> Optional[DiscoveredOutboundLink]:
        linked_res_id = attr_map.get("data-linked-resource-id", "").strip()
        linked_res_type = (attr_map.get("data-linked-resource-type",
                                        "").strip().lower())
        linked_alias = attr_map.get("data-linked-resource-default-alias",
                                    "").strip()

        att_match = cls.ATTACHMENT_DOWNLOAD_PATH_RE.search(parsed_full.path)
        if att_match or linked_res_type == "attachment":
            att_page_id = (att_match.group(1) if att_match else (
                linked_res_id if linked_res_id.isdigit() else source_page_id))
            att_fname = (
                urllib.parse.unquote(att_match.group(2)) if att_match else
                (linked_alias or
                 urllib.parse.unquote(parsed_full.path.rsplit("/", 1)[-1])))
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=full_url,
                target_type="confluence_attachment",
                target_page_id=att_page_id,
                attachment_filename=att_fname,
                link_text=link_text or att_fname,
                hop_depth=hop_depth,
            )

        if linked_res_id.isdigit() and linked_res_type in (
                "",
                "page",
                "blogpost",
        ):
            sp_match = cls.SPACE_PAGE_PATH_RE.search(parsed_full.path)
            disp_match = cls.DISPLAY_PRETTY_PATH_RE.search(parsed_full.path)
            sp_key = ((sp_match.group(1) if sp_match else None) or
                      (disp_match.group(1) if disp_match else None) or "")
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=full_url,
                target_type="confluence_page",
                target_page_id=linked_res_id,
                target_space_key=(urllib.parse.unquote(sp_key)
                                  if sp_key else ""),
                target_title=linked_alias or link_text,
                link_text=link_text,
                hop_depth=hop_depth,
            )

        query_params = urllib.parse.parse_qs(parsed_full.query)
        page_id_vals = query_params.get("pageId") or query_params.get("pageid")
        if page_id_vals and str(page_id_vals[0]).strip().isdigit():
            sp_vals = query_params.get("spaceKey") or query_params.get(
                "spacekey")
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=full_url,
                target_type="confluence_page",
                target_page_id=str(page_id_vals[0]).strip(),
                target_space_key=str(sp_vals[0]).strip() if sp_vals else "",
                target_title=link_text,
                link_text=link_text,
                hop_depth=hop_depth,
            )

        sp_page_match = cls.SPACE_PAGE_PATH_RE.search(parsed_full.path)
        if sp_page_match:
            raw_sp, pid, raw_slug = sp_page_match.groups()
            return DiscoveredOutboundLink(
                source_page_id=source_page_id,
                target_url=full_url,
                target_type="confluence_page",
                target_page_id=pid,
                target_space_key=(urllib.parse.unquote(raw_sp)
                                  if raw_sp else ""),
                target_title=(urllib.parse.unquote_plus(raw_slug)
                              if raw_slug else link_text),
                link_text=link_text,
                hop_depth=hop_depth,
            )

        disp_match = cls.DISPLAY_PRETTY_PATH_RE.search(parsed_full.path)
        if disp_match:
            raw_sp, raw_title = disp_match.groups()
            if not raw_sp.startswith("~"):
                return DiscoveredOutboundLink(
                    source_page_id=source_page_id,
                    target_url=full_url,
                    target_type="confluence_page",
                    target_space_key=urllib.parse.unquote(raw_sp),
                    target_title=urllib.parse.unquote_plus(raw_title),
                    link_text=link_text,
                    hop_depth=hop_depth,
                )
        return None

    @classmethod
    def extract_links_from_html(
        cls,
        html_or_storage: str,
        base_url: str,
        source_page_id: str,
        hop_depth: int = 1,
    ) -> List[DiscoveredOutboundLink]:
        """Extracts deduplicated links from HTML or Storage XHTML."""
        if not html_or_storage or not html_or_storage.strip():
            return []

        parser = _ConfluenceHtmlTagParser()
        try:
            parser.feed(html_or_storage)
            parser.close()
        except Exception:
            pass

        candidates = list(parser.raw_candidates)
        for tag_name, regex in (
            ("ri:page", cls.RI_PAGE_TAG_RE),
            ("ri:attachment", cls.RI_ATTACHMENT_TAG_RE),
        ):
            for match in regex.finditer(html_or_storage):
                attrs = {
                    k.lower(): v
                    for k, v in cls.XML_ATTR_RE.findall(match.group(1))
                }
                candidates.append((tag_name, attrs, ""))

        seen_keys: Set[Tuple[str, str, str, str]] = set()
        results: List[DiscoveredOutboundLink] = []
        for tag, attr_map, text in candidates:
            if tag == "a":
                raw_href = attr_map.get("href", "")
            elif tag == "img":
                raw_href = attr_map.get("data-image-src", "") or attr_map.get(
                    "src", "")
            else:
                raw_href = ""

            classified = cls.classify_url(
                raw_href=raw_href,
                base_url=base_url,
                source_page_id=source_page_id,
                attrs=attr_map,
                link_text=text,
                hop_depth=hop_depth,
            )
            if classified is None:
                continue
            dedup_key = (
                classified.target_type,
                classified.target_page_id,
                classified.target_url,
                classified.attachment_filename,
            )
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                results.append(classified)
        return results

    @classmethod
    def extract_links_from_adf(
        cls,
        raw_adf_json: str,
        base_url: str,
        source_page_id: str,
        hop_depth: int = 1,
    ) -> List[DiscoveredOutboundLink]:
        """Extracts deduplicated Confluence links from Confluence v2 ADF."""
        if not raw_adf_json or not raw_adf_json.strip():
            return []
        try:
            root = json.loads(raw_adf_json)
        except Exception:
            return []

        seen_keys: Set[Tuple[str, str, str, str]] = set()
        results: List[DiscoveredOutboundLink] = []

        def _record(href: str, text: str) -> None:
            if not href:
                return
            item = cls.classify_url(
                raw_href=href,
                base_url=base_url,
                source_page_id=source_page_id,
                link_text=text,
                hop_depth=hop_depth,
            )
            if item is None:
                return
            key = (
                item.target_type,
                item.target_page_id,
                item.target_url,
                item.attachment_filename,
            )
            if key not in seen_keys:
                seen_keys.add(key)
                results.append(item)

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                node_type = str(node.get("type", ""))
                node_text = str(node.get("text", "")).strip()
                attrs = node.get("attrs") or {}
                if node_type in ("inlineCard", "blockCard", "embedCard"):
                    _record(str(attrs.get("url", "")).strip(), node_text)
                for mark in node.get("marks") or []:
                    if isinstance(mark, dict) and mark.get("type") == "link":
                        href = str((mark.get("attrs") or {}).get("href",
                                                                 "")).strip()
                        _record(href, node_text)
                for child in node.get("content") or []:
                    _walk(child)
            elif isinstance(node, list):
                for elem in node:
                    _walk(elem)

        _walk(root)
        return results

    @staticmethod
    def build_cross_page_attachment_descriptors(
        outbound_links: Sequence[DiscoveredOutboundLink],
        existing_attachments: Sequence[AttachmentDescriptor],
    ) -> List[AttachmentDescriptor]:
        """Builds attachment descriptors for linked cross-page attachments."""
        existing_urls = {
            att.download_url.split("?", 1)[0].rstrip("/")
            for att in existing_attachments
        }
        existing_titles = {att.title for att in existing_attachments}
        extra: List[AttachmentDescriptor] = []

        for link in outbound_links:
            if link.target_type != "confluence_attachment":
                continue
            if not link.target_url.startswith(("http://", "https://")):
                continue
            clean_url = link.target_url.split("?", 1)[0].rstrip("/")
            fname = link.attachment_filename or clean_url.rsplit("/", 1)[-1]
            if clean_url in existing_urls or fname in existing_titles:
                continue
            existing_urls.add(clean_url)
            safe_slug = re.sub(r"[^a-zA-Z0-9]", "_", fname)[:32]
            att_id = (f"linked_{link.target_page_id}_{safe_slug}"
                      if link.target_page_id else f"linked_{safe_slug}")
            extra.append(
                AttachmentDescriptor(
                    attachment_id=att_id,
                    title=fname,
                    media_type="application/octet-stream",
                    version="1",
                    download_url=link.target_url,
                ))
        return extra


class ConfluenceLinkGraphResolver:
    """Cycle-safe multi-hop BFS link crawler across Confluence spaces."""

    def __init__(
        self,
        base_url: str,
        fetch_page_links_fn: Callable[[str, int], List[DiscoveredOutboundLink]],
        resolve_title_to_id_fn: Optional[Callable[[str, str],
                                                  Optional[str]]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.fetch_page_links_fn = fetch_page_links_fn
        self.resolve_title_to_id_fn = resolve_title_to_id_fn
        self._title_cache: Dict[Tuple[str, str], Optional[str]] = {}

    def _resolve_display_link(
            self, link: DiscoveredOutboundLink) -> DiscoveredOutboundLink:
        if (link.target_type != "confluence_page" or link.target_page_id or
                not link.target_space_key or not link.target_title or
                self.resolve_title_to_id_fn is None):
            return link
        cache_key = (link.target_space_key, link.target_title)
        if cache_key not in self._title_cache:
            try:
                self._title_cache[cache_key] = self.resolve_title_to_id_fn(
                    link.target_space_key, link.target_title)
            except Exception:
                self._title_cache[cache_key] = None
        resolved_id = self._title_cache[cache_key] or ""
        if not resolved_id:
            return link
        return DiscoveredOutboundLink(
            source_page_id=link.source_page_id,
            target_url=link.target_url,
            target_type=link.target_type,
            target_page_id=resolved_id,
            target_space_key=link.target_space_key,
            target_title=link.target_title,
            attachment_filename=link.attachment_filename,
            link_text=link.link_text,
            hop_depth=link.hop_depth,
        )

    def resolve_seed_pages(
        self,
        seed_page_ids: Sequence[str],
        max_hops: int = 1,
        max_discovered_pages: int = 5000,
    ) -> LinkResolutionResult:
        """Performs cycle-safe multi-hop BFS resolution from `seed_page_ids`."""
        clean_seeds = [
            str(pid).strip() for pid in seed_page_ids if str(pid).strip()
        ]
        visited_pages: Set[str] = set()
        ordered_pages: List[str] = []
        queue: deque[Tuple[str, int]] = deque()

        for pid in clean_seeds:
            if (pid not in visited_pages and
                    len(ordered_pages) < max_discovered_pages):
                visited_pages.add(pid)
                ordered_pages.append(pid)
                queue.append((pid, 0))

        direct_attachments: List[DiscoveredOutboundLink] = []
        all_edges: List[DiscoveredOutboundLink] = []

        while queue:
            current_pid, current_depth = queue.popleft()
            if current_depth >= max_hops:
                continue

            next_depth = current_depth + 1
            try:
                raw_links = self.fetch_page_links_fn(current_pid, next_depth)
            except Exception as exc:
                logger.warning(
                    "Failed to inspect links on page=%s at hop=%d: %s",
                    current_pid,
                    current_depth,
                    exc,
                )
                continue

            for raw_link in raw_links:
                link = self._resolve_display_link(raw_link)
                all_edges.append(link)
                if link.target_type == "confluence_page" and link.target_page_id:
                    target_pid = link.target_page_id.strip()
                    if (target_pid and target_pid not in visited_pages and
                            len(ordered_pages) < max_discovered_pages):
                        visited_pages.add(target_pid)
                        ordered_pages.append(target_pid)
                        queue.append((target_pid, next_depth))
                elif link.target_type == "confluence_attachment":
                    direct_attachments.append(link)

        logger.info(
            "Resolved %d Confluence pages from %d seed pages "
            "(max_hops=%d, direct_attachments=%d)",
            len(ordered_pages),
            len(clean_seeds),
            max_hops,
            len(direct_attachments),
        )
        return LinkResolutionResult(
            seed_page_ids=clean_seeds,
            discovered_page_ids=ordered_pages,
            direct_attachment_links=direct_attachments,
            all_edges=all_edges,
        )
