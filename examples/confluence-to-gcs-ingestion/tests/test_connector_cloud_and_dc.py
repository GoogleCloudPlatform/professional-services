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
"""Unit tests for Confluence Cloud (v2), Data Center (v1), and ACL extraction."""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Dict, List, Optional

from confluence_ingestion.core.acl_extractor import (
    AclExtractorFactory,
    ConfluenceRestrictionAclExtractor,
    NoOpAclExtractor,
)
from confluence_ingestion.core.adf_markdown import AdfToMarkdownConverter
from confluence_ingestion.core.config import (
    ConfluenceSourceConfig,
    HttpRateLimitConfig,
)
from confluence_ingestion.core.connector import (
    ConfluenceCloudConnector,
    ConfluenceConnectorFactory,
    ConfluenceDataCenterConnector,
    ConfluenceSourceConnector,
)
from confluence_ingestion.core.http_client import (
    HttpResponsePayload,
    RateLimitedHttpClient,
)


def test_basic_auth_and_acl_ancestor_intersection() -> None:
    cfg = ConfluenceSourceConfig(
        base_url="https://example.atlassian.net/",
        explicit_email="bot@example.com",
        include_acls=False,
    )
    http = RateLimitedHttpClient(
        HttpRateLimitConfig(requests_per_sec_per_partition=1000.0))
    conn = ConfluenceSourceConnector(cfg, http)
    hdr = conn.parse_confluence_basic_auth('{"token": "sec-123"}')
    assert hdr.startswith("Basic ")

    noop = AclExtractorFactory.create(cfg, http)
    assert isinstance(noop, NoOpAclExtractor)
    assert noop.extract_grant_records(hdr, "101", "ENG", []) == []

    acl_payloads = {
        "anc-1": {
            "restrictions": {
                "user": {
                    "results": [
                        {
                            "accountId": "u-alice"
                        },
                        {
                            "accountId": "u-bob"
                        },
                    ]
                },
                "group": {
                    "results": [{
                        "name": "eng-all"
                    }]
                },
            }
        },
        "page-restricted": {
            "restrictions": {
                "user": {
                    "results": [{
                        "accountId": "u-alice"
                    }]
                },
                "group": {
                    "results": []
                },
            }
        },
        "page-open": {
            "restrictions": {}
        },
    }
    hits: List[str] = []

    def _fake_exec(
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        del headers
        hits.append(url)
        for cid, body in acl_payloads.items():
            if f"/{cid}/restriction/" in url:
                return HttpResponsePayload(200,
                                           json.dumps(body).encode("utf-8"), {})
        return HttpResponsePayload(404, b"{}", {})

    http.execute_string_with_retry = _fake_exec  # type: ignore[method-assign]
    extractor = ConfluenceRestrictionAclExtractor(
        "https://example.atlassian.net", http)

    grants = extractor.extract_grant_records(hdr, "page-restricted", "ENG",
                                             ["anc-1"])
    assert [(g.principal_type, g.principal_id, g.is_inherited) for g in grants
           ] == [("USER", "u-alice", False)]

    # Verify in-memory cache reuse for anc-1 and SPACE fallback for open page.
    open_grants = extractor.extract_grant_records(hdr, "page-open", "ENG", [])
    assert [
        (g.principal_type, g.principal_id, g.is_inherited) for g in open_grants
    ] == [("SPACE", "ENG:readers", True)]
    assert sum(1 for u in hits if "/anc-1/" in u) == 1


def test_confluence_cloud_v2_end_to_end() -> None:
    cfg = ConfluenceSourceConfig(
        base_url="https://acme.atlassian.net",
        explicit_email="svc@acme.com",
        include_acls=True,
    )
    assert cfg.is_v1_api is False
    assert cfg.resolved_body_format == "atlas_doc_format"

    def _v2_exec(
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        del headers
        if "/wiki/api/v2/spaces" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "key": "ENG"
                    }],
                    "_links": {}
                }).encode("utf-8"),
                {},
            )
        if "/wiki/rest/api/content/search" in url:
            if "limit=1" in url:
                when = ("2026-10-21T10:00:00.000Z"
                        if "ASC" in url else "2026-10-21T12:00:00.000Z")
                return HttpResponsePayload(
                    200,
                    json.dumps({
                        "totalSize": 1,
                        "results": [{
                            "id": "2001",
                            "version": {
                                "when": when
                            }
                        }],
                    }).encode("utf-8"),
                    {},
                )
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "id": "2001",
                        "type": "page",
                        "status": "current",
                        "space": {
                            "key": "ENG"
                        },
                        "version": {
                            "number": 3,
                            "when": "2026-10-21T12:00:00.000Z",
                        },
                    }],
                    "_links": {
                        "context": "/wiki"
                    },
                }).encode("utf-8"),
                {},
            )
        if "/wiki/api/v2/pages/2001?" in url:
            adf = {
                "type":
                    "doc",
                "version":
                    1,
                "content": [{
                    "type": "heading",
                    "attrs": {
                        "level": 1
                    },
                    "content": [{
                        "type": "text",
                        "text": "Cloud Architecture"
                    }],
                }],
            }
            return HttpResponsePayload(
                200,
                json.dumps({
                    "id": "2001",
                    "spaceId": "900",
                    "title": "Cloud Architecture",
                    "authorId": "acct-1",
                    "parentId": "1000",
                    "createdAt": "2026-10-01T00:00:00Z",
                    "version": {
                        "number": 3,
                        "createdAt": "2026-10-21T12:00:00Z",
                    },
                    "body": {
                        "atlas_doc_format": {
                            "value": json.dumps(adf)
                        }
                    },
                    "labels": {
                        "results": [{
                            "name": "architecture"
                        }]
                    },
                    "_links": {
                        "webui": "/spaces/ENG/pages/2001"
                    },
                }).encode("utf-8"),
                {},
            )
        if "/wiki/rest/api/content/2001?expand=ancestors" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "ancestors": [{
                        "id": "1000",
                        "title": "Parent Folder"
                    }]
                }).encode("utf-8"),
                {},
            )
        if "/wiki/api/v2/pages/2001/attachments" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "id":
                            "att-1",
                        "title":
                            "diagram.png",
                        "mediaType":
                            "image/png",
                        "version": {
                            "number": 1
                        },
                        "downloadLink":
                            ("/download/attachments/2001/diagram.png"),
                    }]
                }).encode("utf-8"),
                {},
            )
        if "/restriction/byOperation/read" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "restrictions": {
                        "user": {
                            "results": [{
                                "accountId": "acct-1"
                            }]
                        },
                        "group": {
                            "results": [{
                                "name": "cloud-readers"
                            }]
                        },
                    }
                }).encode("utf-8"),
                {},
            )
        return HttpResponsePayload(404, b"{}", {})

    http = RateLimitedHttpClient(
        HttpRateLimitConfig(requests_per_sec_per_partition=1000.0))
    http.execute_string_with_retry = _v2_exec  # type: ignore[method-assign]
    conn = ConfluenceSourceConnector(cfg, http)
    assert isinstance(conn, ConfluenceSourceConnector)
    assert not isinstance(conn, ConfluenceDataCenterConnector)
    assert isinstance(ConfluenceConnectorFactory.create(cfg, http),
                      ConfluenceCloudConnector)

    secret = '{"api_token": "cloud-tok"}'
    assert conn.discover_space_keys(secret) == ["ENG"]
    slices = conn.plan_cql_slices(secret, "2026-10-01T00:00:00Z")
    assert len(slices) == 1
    stubs = list(
        conn.stream_modified_stubs(secret, slices[0][1], "2026-10-01T00:00:00Z",
                                   "ENG"))
    assert len(stubs) == 1 and stubs[0].document_id == "2001"

    acl_ext = AclExtractorFactory.create(cfg, http)
    auth = conn.parse_confluence_basic_auth(secret)
    doc = conn.hydrate_document(auth, stubs[0], acl_ext)
    assert doc.content_format == "markdown"
    assert doc.ancestor_titles == ["Parent Folder"]
    assert doc.acl_principals == ["group:cloud-readers", "user:acct-1"]
    assert (
        doc.attachments[0].download_url ==
        "https://acme.atlassian.net/wiki/download/attachments/2001/diagram.png")
    assert ("# Cloud Architecture"
            in AdfToMarkdownConverter.convert(doc.raw_ast_json))


def test_confluence_datacenter_v1_end_to_end() -> None:
    cfg = ConfluenceSourceConfig(
        base_url="https://confluence.example.internal/confluence",
        api_version="v1",
        auth_type="bearer",
        body_format="view",
        include_acls=True,
    )
    assert cfg.is_v1_api is True
    assert cfg.is_bearer_auth is True

    def _v1_exec(
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        del headers
        assert "/wiki/" not in url
        assert "/confluence/confluence/" not in url
        if "/rest/api/space" in url:
            if "start=1" not in url:
                return HttpResponsePayload(
                    200,
                    json.dumps({
                        "results": [{
                            "key": "PLAT"
                        }],
                        "_links": {
                            "context": "/confluence",
                            "next": "/rest/api/space?limit=100&start=1",
                        },
                    }).encode("utf-8"),
                    {},
                )
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "key": "SEC"
                    }],
                    "_links": {
                        "context": "/confluence"
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content/search" in url:
            if "trashed" in url:
                return HttpResponsePayload(
                    200,
                    json.dumps({
                        "results": [{
                            "id": "3999",
                            "type": "page",
                            "status": "trashed",
                            "version": {
                                "number": 2,
                                "when": "2026-10-22T09:00:00.000Z",
                            },
                        }],
                        "_links": {
                            "context": "/confluence"
                        },
                    }).encode("utf-8"),
                    {},
                )
            if "limit=1" in url:
                when = ("2026-10-22T08:00:00.000Z"
                        if "ASC" in url else "2026-10-22T15:00:00.000Z")
                return HttpResponsePayload(
                    200,
                    json.dumps({
                        "totalSize": 1,
                        "results": [{
                            "id": "3001",
                            "version": {
                                "when": when
                            }
                        }],
                    }).encode("utf-8"),
                    {},
                )
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "id": "3001",
                        "type": "page",
                        "status": "current",
                        "space": {
                            "key": "PLAT"
                        },
                        "version": {
                            "number": 5,
                            "when": "2026-10-22T15:00:00.000Z",
                        },
                    }],
                    "_links": {
                        "context": "/confluence"
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content/3001?" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "id": "3001",
                    "type": "page",
                    "title": "OnPrem Runbook",
                    "status": "current",
                    "space": {
                        "id": 42,
                        "key": "PLAT"
                    },
                    "version": {
                        "number": 5,
                        "when": "2026-10-22T15:00:00.000Z",
                    },
                    "history": {
                        "createdDate": "2026-09-10T11:00:00.000Z",
                        "createdBy": {
                            "username": "jdoe_dc"
                        },
                    },
                    "ancestors": [{
                        "id": "3000",
                        "title": "Core Platform"
                    }],
                    "metadata": {
                        "labels": {
                            "results": [{
                                "name": "runbook"
                            }]
                        }
                    },
                    "body": {
                        "view": {
                            "value": "<h1>OnPrem Runbook</h1>"
                        },
                        "storage": {
                            "value": "<ac:structured-macro ac:name='info'/>"
                        },
                    },
                    "_links": {
                        "context": "/confluence",
                        "webui": "/display/PLAT/OnPrem+Runbook",
                    },
                }).encode("utf-8"),
                {},
            )
        if "/rest/api/content/3001/child/attachment" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "results": [{
                        "id": "att-v1-9",
                        "title": "topology.pdf",
                        "metadata": {
                            "mediaType": "application/pdf"
                        },
                        "version": {
                            "number": 2
                        },
                        "_links": {
                            "download":
                                ("/download/attachments/3001/topology.pdf")
                        },
                    }],
                    "_links": {
                        "context": "/confluence"
                    },
                }).encode("utf-8"),
                {},
            )
        if "/restriction/byOperation/read" in url:
            return HttpResponsePayload(
                200,
                json.dumps({
                    "restrictions": {
                        "user": {
                            "results": [{
                                "username": "jdoe_dc"
                            }]
                        },
                        "group": {
                            "results": [{
                                "name": "dc-ops"
                            }]
                        },
                    }
                }).encode("utf-8"),
                {},
            )
        return HttpResponsePayload(404, b"{}", {})

    http = RateLimitedHttpClient(
        HttpRateLimitConfig(requests_per_sec_per_partition=1000.0))
    http.execute_string_with_retry = _v1_exec  # type: ignore[method-assign]
    conn = ConfluenceSourceConnector(cfg, http)
    assert isinstance(conn, ConfluenceDataCenterConnector)
    assert conn.build_auth_header('{"pat": "pat-999"}') == "Bearer pat-999"
    assert conn.discover_space_keys('{"pat": "pat-999"}') == ["PLAT", "SEC"]

    slices = conn.plan_cql_slices('{"pat": "pat-999"}',
                                  "2026-10-01T00:00:00Z",
                                  target_spaces=["PLAT"])
    stubs = list(
        conn.stream_modified_stubs('{"pat": "pat-999"}', slices[0][1],
                                   "2026-10-01T00:00:00Z", "PLAT"))
    trashed = conn.discover_trashed_stubs('{"pat": "pat-999"}', "PLAT",
                                          "2026-10-01T00:00:00Z")
    assert len(trashed) == 1 and trashed[0].status == "DELETED"

    acl_ext = AclExtractorFactory.create(cfg, http)
    doc = conn.hydrate_document("Bearer pat-999", stubs[0], acl_ext)
    assert doc.content_format == "html"
    assert doc.html_body == "<h1>OnPrem Runbook</h1>"
    assert doc.acl_principals == ["group:dc-ops", "user:jdoe_dc"]

    storage_cfg = replace(cfg, body_format="storage")
    storage_doc = ConfluenceDataCenterConnector(
        storage_cfg, http).hydrate_document("Bearer pat-999", stubs[0], acl_ext)
    assert storage_doc.html_body == "<ac:structured-macro ac:name='info'/>"

    multi_anc_conn = ConfluenceSourceConnector(
        replace(cfg, ancestor_page_id="3000, 4000"), http)
    multi_slices = multi_anc_conn.plan_cql_slices('{"pat": "pat-999"}',
                                                  "2026-10-01T00:00:00Z",
                                                  target_spaces=["PLAT"])
    assert "AND ancestor IN (3000, 4000)" in multi_slices[0][1]


def test_cql_id_clause_rejects_injection_and_chunks_trashed_ids() -> None:
    import pytest

    with pytest.raises(ValueError, match="expected ASCII digits"):
        ConfluenceSourceConnector._build_id_in_cql_clause(["123", "456 OR 1=1"])
    with pytest.raises(ValueError, match="expected ASCII digits"):
        ConfluenceSourceConnector._build_id_in_cql_clause(["\u00b2"])

    ids = [str(1000 + i) for i in range(125)]
    cfg = ConfluenceSourceConfig(
        base_url="https://acme.atlassian.net",
        page_ids=",".join(ids),
        include_trashed=True,
    )
    cql_calls: List[str] = []

    def _trash_exec(
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        del headers
        cql_calls.append(url)
        return HttpResponsePayload(
            200,
            json.dumps({
                "results": [{
                    "id": "1001" if len(cql_calls) == 1 else "1120",
                    "type": "page",
                    "status": "trashed",
                    "space": {
                        "key": "ENG"
                    },
                    "version": {
                        "number": 2,
                        "when": "2026-10-25T10:00:00Z",
                    },
                }],
                "_links": {
                    "context": "/wiki"
                },
            }).encode("utf-8"),
            {},
        )

    http = RateLimitedHttpClient(
        HttpRateLimitConfig(requests_per_sec_per_partition=1000.0))
    http.execute_string_with_retry = _trash_exec  # type: ignore[method-assign]
    conn = ConfluenceSourceConnector(cfg, http)
    trashed = conn.discover_trashed_stubs(
        '{"api_token":"tok"}',
        ConfluenceSourceConnector.ALL_SPACES_TOKEN,
        "2026-10-01T00:00:00Z",
    )
    assert len(cql_calls) == 2
    assert [t.document_id for t in trashed] == ["1001", "1120"]
