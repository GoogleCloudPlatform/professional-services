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
"""Confluence document, attachment, and metadata sidecar writer on GCS."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, List

from confluence_ingestion.core.config import GcsSinkConfig, HydratedDocument
from confluence_ingestion.core.exclusion_policy import ExclusionFilterPolicy
from confluence_ingestion.core.storage_sink import UnstructuredStorageSink


class ConfluenceGcsDocumentWriter:
    """Writes Confluence Markdown/HTML pages, attachments, and JSON sidecars."""

    SAFE_FILE_CHAR_REGEX = re.compile(r"[^a-zA-Z0-9._-]+")
    MULTI_UNDERSCORE_REGEX = re.compile(r"_+")

    def __init__(self, config: GcsSinkConfig,
                 storage_sink: UnstructuredStorageSink) -> None:
        self.config = config
        self.storage_sink = storage_sink

    def _sanitize_segment(self, raw: str, max_len: int = 80) -> str:
        """Sanitizes untrusted path segments to prevent directory traversal."""
        base = os.path.basename((raw or "").replace("\\", "/").strip())
        cleaned = self.SAFE_FILE_CHAR_REGEX.sub("_", base)
        cleaned = cleaned.replace("..", "_")
        cleaned = self.MULTI_UNDERSCORE_REGEX.sub("_", cleaned).strip("._")
        return cleaned[:max_len]

    def _sanitize_filename(self, raw: str, max_len: int = 120) -> str:
        """Sanitizes untrusted attachment filenames while preserving extension."""
        base = os.path.basename((raw or "").replace("\\", "/").strip())
        cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", base)
        cleaned = cleaned.replace("..", "_").lstrip(".")
        return (cleaned or "attachment")[:max_len]

    def persist_confluence_document(
        self,
        doc: HydratedDocument,
        open_binary_stream_fn: Callable[[str], Any],
        exclusion_policy: ExclusionFilterPolicy,
        batch_run_id: str,
        gcp_token: str,
        chunk_size_bytes: int = 8 * 1024 * 1024,
    ) -> List[str]:
        """Persists attachments, Markdown/HTML page, and sidecar to GCS."""
        prefix = self.config.normalized_prefix
        safe_space = (self._sanitize_segment(doc.container_key, max_len=64) or
                      "unknown_space")
        safe_doc_id = (self._sanitize_segment(doc.document_id, max_len=64) or
                       "unknown_doc")

        sanitized_ancestors = [
            seg for seg in (self._sanitize_segment(ancestor_title)
                            for ancestor_title in doc.ancestor_titles) if seg
        ]
        folder_path = "/".join(sanitized_ancestors)
        folder_prefix = f"{folder_path}/" if folder_path else ""
        safe_slug = self._sanitize_segment(doc.title, max_len=80)
        doc_file_base = (f"{safe_doc_id}_v{doc.version_number}_{safe_slug}" if
                         safe_slug else f"{safe_doc_id}_v{doc.version_number}")

        # 1. Stream non-excluded binary attachments in fixed-size chunks.
        attachment_uris: List[str] = []
        for att in doc.attachments:
            safe_fname = self._sanitize_filename(att.title)
            if exclusion_policy.is_excluded(
                    att.title) or exclusion_policy.is_excluded(safe_fname):
                continue
            safe_att_id = (self._sanitize_segment(att.attachment_id, max_len=64)
                           or "att")
            safe_att_ver = (self._sanitize_segment(att.version, max_len=16) or
                            "1")
            object_key = (f"{prefix}/attachments/{safe_space}/{folder_prefix}"
                          f"{safe_doc_id}/"
                          f"{safe_att_id}_v{safe_att_ver}_{safe_fname}")
            if (not self.config.skip_unchanged_attachment_versions or
                    not self.storage_sink.object_exists(self.config.bucket_name,
                                                        object_key, gcp_token)):
                stream_resp = open_binary_stream_fn(att.download_url)
                self.storage_sink.upload_stream(
                    bucket=self.config.bucket_name,
                    object_key=object_key,
                    response_stream=stream_resp,
                    content_type=att.media_type,
                    gcp_token=gcp_token,
                    chunk_size_bytes=chunk_size_bytes,
                    custom_metadata={
                        "wiki_page_id": doc.document_id,
                        "wiki_space_key": safe_space,
                        "wiki_folder_path": folder_path,
                        "attachment_id": att.attachment_id,
                        "attachment_version": att.version,
                        "batch_run_id": batch_run_id,
                    },
                )
            attachment_uris.append(
                f"gs://{self.config.bucket_name}/{object_key}")

        # 2. Persist rendered Markdown (v2) or HTML (v1) under mirrored folder.
        is_html = doc.content_format.strip().lower() == "html"
        doc_ext = "html" if is_html else "md"
        doc_content_type = ("text/html; charset=UTF-8"
                            if is_html else "text/markdown; charset=UTF-8")
        doc_body_text = doc.html_body if is_html else doc.markdown_body
        doc_key = (f"{prefix}/pages/{safe_space}/{folder_prefix}"
                   f"{doc_file_base}.{doc_ext}")
        self.storage_sink.upload_bytes(
            bucket=self.config.bucket_name,
            object_key=doc_key,
            raw_bytes=doc_body_text.encode("utf-8"),
            content_type=doc_content_type,
            gcp_token=gcp_token,
            custom_metadata={
                "wiki_page_id": doc.document_id,
                "wiki_space_key": safe_space,
                "wiki_folder_path": folder_path,
                "wiki_content_type": doc.content_type,
                "wiki_content_format": "html" if is_html else "markdown",
                "wiki_status": doc.status,
                "wiki_version": str(doc.version_number),
                "wiki_last_modified": doc.last_modified_at_iso,
                "wiki_webui_url": doc.source_webui_url,
                "batch_run_id": batch_run_id,
            },
        )

        # 3. Persist companion structured wiki metadata JSON sidecar.
        if self.config.write_metadata_sidecar:
            doc_gcs_uri = f"gs://{self.config.bucket_name}/{doc_key}"
            sidecar_obj = {
                "page_id": doc.document_id,
                "space_id": doc.container_id,
                "space_key": safe_space,
                "folder_path": folder_path,
                "content_type": doc.content_type,
                "content_format": "html" if is_html else "markdown",
                "title": doc.title,
                "status": doc.status,
                "version_number": doc.version_number,
                "author_account_id": doc.author_id,
                "parent_page_id": doc.parent_id_opt,
                "ancestor_ids": list(doc.ancestor_ids),
                "ancestor_titles": list(doc.ancestor_titles),
                "labels": list(doc.labels),
                "acl_principals": list(doc.acl_principals),
                "attachment_gcs_uris": attachment_uris,
                "outbound_links": list(doc.outbound_links),
                "document_gcs_uri": doc_gcs_uri,
                "markdown_gcs_uri": doc_gcs_uri,
                "source_webui_url": doc.source_webui_url,
                "created_at": doc.created_at_iso,
                "last_modified_at": doc.last_modified_at_iso,
                "batch_run_id": batch_run_id,
            }
            if is_html:
                sidecar_obj["html_gcs_uri"] = doc_gcs_uri
            meta_key = (f"{prefix}/metadata/{safe_space}/"
                        f"{folder_prefix}{doc_file_base}.json")
            self.storage_sink.upload_bytes(
                bucket=self.config.bucket_name,
                object_key=meta_key,
                raw_bytes=json.dumps(sidecar_obj, indent=2).encode("utf-8"),
                content_type="application/json; charset=UTF-8",
                gcp_token=gcp_token,
            )

        return attachment_uris
