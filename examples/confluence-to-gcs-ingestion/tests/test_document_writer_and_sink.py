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
"""Unit tests for document writer sanitization and GCS resumable sink."""

from __future__ import annotations

import json
from typing import Dict, Iterator, List, Optional, Tuple
from unittest.mock import MagicMock

from confluence_ingestion.core.config import (
    AttachmentDescriptor,
    FilterTuningConfig,
    GcsSinkConfig,
    HydratedDocument,
)
from confluence_ingestion.core.document_writer import (
    ConfluenceGcsDocumentWriter,)
from confluence_ingestion.core.exclusion_policy import GlobRegexExclusionPolicy
from confluence_ingestion.core.http_client import (
    HttpResponsePayload,
    RateLimitedHttpClient,
)
from confluence_ingestion.core.storage_sink import (
    GCS_RESUMABLE_ALIGNMENT_BYTES,
    GcsMultipartStorageSink,
    UnstructuredStorageSink,
)


class _FakeMemStorageSink(UnstructuredStorageSink):

    def __init__(self) -> None:
        self.objects: Dict[str, Tuple[bytes, str, Dict[str, str]]] = {}

    def object_exists(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        del bucket, gcp_token
        return object_key in self.objects

    def delete_object(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        del bucket, gcp_token
        return self.objects.pop(object_key, None) is not None

    def upload_bytes(
        self,
        bucket: str,
        object_key: str,
        raw_bytes: bytes,
        content_type: str,
        gcp_token: str,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        del gcp_token
        self.objects[object_key] = (
            raw_bytes,
            content_type,
            dict(custom_metadata or {}),
        )
        return f"gs://{bucket}/{object_key}"

    def upload_stream(
        self,
        bucket: str,
        object_key: str,
        response_stream: object,
        content_type: str,
        gcp_token: str,
        chunk_size_bytes: int = 8 * 1024 * 1024,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        del response_stream, gcp_token, chunk_size_bytes
        self.objects[object_key] = (
            b"BINARY_ATTACHMENT",
            content_type,
            dict(custom_metadata or {}),
        )
        return f"gs://{bucket}/{object_key}"


def test_document_writer_persists_markdown_html_and_blocks_traversal() -> None:
    sink = _FakeMemStorageSink()
    writer = ConfluenceGcsDocumentWriter(
        GcsSinkConfig(bucket_name="bkt-1", root_prefix="raw/confluence"), sink)

    doc = HydratedDocument(
        document_id="2001",
        container_id="900",
        container_key="../ENG",
        content_type="page",
        title="../../Cloud Architecture",
        status="current",
        version_number=3,
        author_id="acct-1",
        parent_id_opt="1000",
        ancestor_ids=["1000"],
        ancestor_titles=["../../Parent Folder"],
        labels=["architecture"],
        acl_principals=["group:cloud-readers"],
        markdown_body="# Cloud Architecture",
        content_format="markdown",
        attachments=[
            AttachmentDescriptor(
                attachment_id="att-1",
                title="../../etc/passwd.png",
                media_type="image/png",
                version="1",
                download_url="https://acme.atlassian.net/att-1",
            )
        ],
        source_webui_url="https://acme.atlassian.net/wiki/spaces/ENG/pages/2001",
    )

    att_uris = writer.persist_confluence_document(
        doc=doc,
        open_binary_stream_fn=lambda _u: object(),
        exclusion_policy=GlobRegexExclusionPolicy(FilterTuningConfig()),
        batch_run_id="run-1",
        gcp_token="tok",
    )
    assert len(att_uris) == 1
    assert ".." not in att_uris[0]
    for key in sink.objects:
        assert key.startswith("raw/confluence/")
        assert ".." not in key

    md_key = "raw/confluence/pages/ENG/Parent_Folder/2001_v3_Cloud_Architecture.md"
    assert md_key in sink.objects
    meta_key = (
        "raw/confluence/metadata/ENG/Parent_Folder/2001_v3_Cloud_Architecture.json"
    )
    meta = json.loads(sink.objects[meta_key][0].decode("utf-8"))
    assert meta["content_format"] == "markdown"
    assert "html_gcs_uri" not in meta

    # Verify HTML mode sets html_gcs_uri and text/html content type.
    html_doc = HydratedDocument(
        document_id="3001",
        container_id="42",
        container_key="PLAT",
        content_type="page",
        title="Runbook",
        status="current",
        version_number=5,
        author_id="jdoe",
        parent_id_opt=None,
        ancestor_ids=[],
        html_body="<h1>Runbook</h1>",
        content_format="html",
    )
    writer.persist_confluence_document(
        doc=html_doc,
        open_binary_stream_fn=lambda _u: object(),
        exclusion_policy=GlobRegexExclusionPolicy(FilterTuningConfig()),
        batch_run_id="run-2",
        gcp_token="tok",
    )
    html_key = "raw/confluence/pages/PLAT/3001_v5_Runbook.html"
    assert sink.objects[html_key][1] == "text/html; charset=UTF-8"
    html_meta = json.loads(
        sink.objects["raw/confluence/metadata/PLAT/3001_v5_Runbook.json"]
        [0].decode("utf-8"))
    assert html_meta["html_gcs_uri"] == f"gs://bkt-1/{html_key}"


def test_gcs_storage_sink_resumable_308_to_200_and_404_delete() -> None:
    chunk_size = GCS_RESUMABLE_ALIGNMENT_BYTES
    calls: List[Tuple[str, str]] = []

    def _fake_exec(
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        **kwargs: object,
    ) -> HttpResponsePayload:
        del data, kwargs
        hdrs = dict(headers or {})
        calls.append((method, url))
        if method == "DELETE":
            return HttpResponsePayload(404, b"Not Found", {})
        if method == "POST" and "uploadType=resumable" in url:
            return HttpResponsePayload(
                200,
                b"",
                {"Location": "https://storage.googleapis.com/upload/sess-1"},
            )
        if method == "PUT" and "sess-1" in url:
            cr = hdrs.get("Content-Range", "")
            if cr.endswith("/*"):
                return HttpResponsePayload(308, b"", {})
            return HttpResponsePayload(200, b'{"name":"big.bin"}', {})
        raise AssertionError(f"Unexpected call: {method} {url}")

    class _FakeStream:

        def __init__(self, pieces: List[bytes]) -> None:
            self._pieces = pieces
            self.closed = False

        def iter_content(self, chunk_size: int) -> Iterator[bytes]:
            del chunk_size
            yield from self._pieces

        def close(self) -> None:
            self.closed = True

    fake_client = MagicMock(spec=RateLimitedHttpClient)
    fake_client.execute_request_with_retry.side_effect = _fake_exec
    sink = GcsMultipartStorageSink(http_client=fake_client)

    assert sink.delete_object("bkt-1", "missing.pdf", "tok") is False

    stream = _FakeStream([b"A" * chunk_size, b"B" * 1024])
    uri = sink.upload_stream(
        bucket="bkt-1",
        object_key="raw/big.bin",
        response_stream=stream,
        content_type="application/octet-stream",
        gcp_token="tok",
        chunk_size_bytes=chunk_size,
    )
    assert uri == "gs://bkt-1/raw/big.bin"
    assert stream.closed is True
    assert [m for m, _ in calls] == ["DELETE", "POST", "PUT", "PUT"]
