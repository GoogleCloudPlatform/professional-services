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
"""Unit tests for multi-hop cycle-safe Confluence BFS link resolution."""

from __future__ import annotations

import json
from typing import Dict, Optional

from confluence_ingestion.core.config import (
    ConfluenceSourceConfig,
    HttpRateLimitConfig,
)
from confluence_ingestion.core.connector import ConfluenceSourceConnector
from confluence_ingestion.core.http_client import (
    HttpResponsePayload,
    RateLimitedHttpClient,
)
from confluence_ingestion.core.link_resolver import HtmlAndStorageLinkExtractor


def test_multihop_bfs_cross_space_link_and_attachment_resolution() -> None:
    seed_cfg = ConfluenceSourceConfig(
        base_url="https://confluence.example.internal/confluence",
        api_version="v1",
        auth_type="bearer",
        body_format="view",
        seed_page_ids="1000",
        max_link_hops=2,
    )

    def _seed_exec(
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        del headers
        if "/rest/api/content/1000?" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "id": "1000",
                    "type": "page",
                    "title": "Architecture Index",
                    "status": "current",
                    "space": {
                        "id": 10,
                        "key": "INDEX"
                    },
                    "version": {
                        "number": 1,
                        "when": "2026-10-20T10:00:00.000Z",
                    },
                    "body": {
                        "view": {
                            "value":
                                ('<p><a href="/confluence/spaces/ENG/pages/'
                                 '2001/Service+Spec">Service Spec</a></p>'
                                 '<p><a href="/confluence/display/SEC/'
                                 'Zero+Trust+Policy">Zero Trust</a></p>'
                                 '<p><a href="/confluence/pages/'
                                 'viewpage.action?pageId=1000">Loop</a></p>')
                        }
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content?spaceKey=SEC&title=Zero%20Trust%20Policy" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "id": "2002"
                    }]
                }).encode("utf-8"), {})
        if "/rest/api/content/2001?" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "id": "2001",
                    "type": "page",
                    "title": "Service Spec",
                    "status": "current",
                    "space": {
                        "id": 20,
                        "key": "ENG"
                    },
                    "version": {
                        "number": 2,
                        "when": "2026-10-21T12:00:00.000Z",
                    },
                    "body": {
                        "view": {
                            "value": ('<p><a data-linked-resource-id="3005" '
                                      'data-linked-resource-type="page" '
                                      'href="/confluence/display/DATA/SLA">'
                                      "SLA</a></p>"
                                      '<p><a href="/confluence/download/'
                                      'attachments/9999/arch.png">Arch</a></p>')
                        }
                    },
                    "_links": {
                        "context": "/confluence",
                        "webui": "/display/ENG/Service+Spec",
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content/2002?" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "id": "2002",
                    "type": "page",
                    "title": "Zero Trust Policy",
                    "status": "current",
                    "space": {
                        "id": 30,
                        "key": "SEC"
                    },
                    "version": {
                        "number": 1,
                        "when": "2026-10-22T09:00:00.000Z",
                    },
                    "body": {
                        "view": {
                            "value": "<p>Leaf page</p>"
                        }
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content/2001/child/attachment" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": []
                }).encode("utf-8"), {})
        if "/rest/api/content/search" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [
                        {
                            "id": "2001",
                            "type": "page",
                            "status": "current",
                            "space": {
                                "key": "ENG"
                            },
                            "version": {
                                "number": 2,
                                "when": "2026-10-21T12:00:00.000Z",
                            },
                        },
                        {
                            "id": "3005",
                            "type": "page",
                            "status": "current",
                            "space": {
                                "key": "DATA"
                            },
                            "version": {
                                "number": 4,
                                "when": "2026-10-23T14:00:00.000Z",
                            },
                        },
                    ],
                    "_links": {
                        "context": "/confluence"
                    },
                }).encode("utf-8"),
                {},
            )
        return HttpResponsePayload(404, b"{}", {})

    http = RateLimitedHttpClient(
        HttpRateLimitConfig(requests_per_sec_per_partition=1000.0))
    http.execute_string_with_retry = _seed_exec  # type: ignore[method-assign]
    conn = ConfluenceSourceConnector(seed_cfg, http)

    res = conn.resolve_link_graph("pat-tok")
    assert res.discovered_page_ids == ["1000", "2001", "2002", "3005"]
    assert len(res.direct_attachment_links) == 1
    assert res.direct_attachment_links[0].attachment_filename == "arch.png"

    assert conn.discover_space_keys("pat-tok") == [
        ConfluenceSourceConnector.ALL_SPACES_TOKEN
    ]
    slices = conn.plan_cql_slices("pat-tok", "2026-10-21T00:00:00Z")
    assert "AND id IN (1000, 2001, 2002, 3005)" in slices[0][1]
    assert "space =" not in slices[0][1]

    stubs = list(
        conn.stream_modified_stubs("pat-tok", slices[0][1],
                                   "2026-10-21T00:00:00Z", slices[0][0]))
    doc = conn.hydrate_document("Bearer pat-tok", stubs[0])
    assert len(doc.outbound_links) == 2
    assert len(doc.attachments) == 1
    assert doc.attachments[0].title == "arch.png"


def test_adf_link_extraction_handles_inline_cards_and_marks() -> None:
    adf = {
        "type":
            "doc",
        "content": [
            {
                "type": "inlineCard",
                "attrs": {
                    "url": ("https://acme.atlassian.net/wiki/spaces/ENG/"
                            "pages/444/Design")
                },
            },
            {
                "type":
                    "paragraph",
                "content": [{
                    "type":
                        "text",
                    "text":
                        "External",
                    "marks": [{
                        "type": "link",
                        "attrs": {
                            "href": "https://other.example.com/x"
                        },
                    }],
                }],
            },
        ],
    }
    links = HtmlAndStorageLinkExtractor.extract_links_from_adf(
        json.dumps(adf), "https://acme.atlassian.net", "100")
    assert len(links) == 1
    assert links[0].target_page_id == "444"
    assert links[0].target_space_key == "ENG"
