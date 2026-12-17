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
"""Google Cloud Storage multipart and streaming resumable upload sink."""

from __future__ import annotations

import abc
import json
from typing import Any, Dict, Iterator, Optional
import urllib.parse
import uuid

from confluence_ingestion.core.http_client import RateLimitedHttpClient

GCS_RESUMABLE_ALIGNMENT_BYTES = 256 * 1024


class UnstructuredStorageSink(abc.ABC):
    """Abstract cloud storage primitive for atomic writes and streaming."""

    @abc.abstractmethod
    def object_exists(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        """Returns True if the target object already exists in the bucket."""
        raise NotImplementedError

    @abc.abstractmethod
    def delete_object(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        """Deletes an object; returns True if deleted, False if absent."""
        raise NotImplementedError

    @abc.abstractmethod
    def upload_bytes(
        self,
        bucket: str,
        object_key: str,
        raw_bytes: bytes,
        content_type: str,
        gcp_token: str,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        """Atomically uploads an in-memory byte buffer to object storage."""
        raise NotImplementedError

    @abc.abstractmethod
    def upload_stream(
        self,
        bucket: str,
        object_key: str,
        response_stream: Any,
        content_type: str,
        gcp_token: str,
        chunk_size_bytes: int = 8 * 1024 * 1024,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        """Streams an HTTP response body into object storage in fixed chunks."""
        raise NotImplementedError


class GcsMultipartStorageSink(UnstructuredStorageSink):
    """GCS JSON API writer using `multipart/related` and `resumable` uploads."""

    GCS_METADATA_API_BASE = "https://storage.googleapis.com/storage/v1/b"
    GCS_UPLOAD_API_BASE = "https://storage.googleapis.com/upload/storage/v1/b"

    def __init__(
        self,
        http_session: Optional[Any] = None,
        http_client: Optional[RateLimitedHttpClient] = None,
    ) -> None:
        self._http_client = http_client or RateLimitedHttpClient.for_gcp_api(
            http_session=http_session)

    @property
    def http_client(self) -> RateLimitedHttpClient:
        """Returns the underlying `RateLimitedHttpClient`."""
        return self._http_client

    def object_exists(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        enc_obj = urllib.parse.quote(object_key, safe="")
        url = (f"{self.GCS_METADATA_API_BASE}/{bucket}/o/{enc_obj}"
               "?fields=name,generation")
        resp = self._http_client.execute_request_with_retry(
            method="GET",
            url=url,
            headers={"Authorization": f"Bearer {gcp_token}"},
            timeout=(10, 20),
        )
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise RuntimeError(
            f"GCS object existence probe failed ({resp.status_code}) for "
            f"gs://{bucket}/{object_key}: {resp.text[:250]}")

    def delete_object(self, bucket: str, object_key: str,
                      gcp_token: str) -> bool:
        """Deletes a GCS object by key; returns False if absent (404)."""
        clean_key = object_key.lstrip("/")
        enc_obj = urllib.parse.quote(clean_key, safe="")
        url = f"{self.GCS_METADATA_API_BASE}/{bucket}/o/{enc_obj}"
        resp = self._http_client.execute_request_with_retry(
            method="DELETE",
            url=url,
            headers={"Authorization": f"Bearer {gcp_token}"},
            timeout=(10, 30),
        )
        if resp.status_code in (200, 204):
            return True
        if resp.status_code == 404:
            return False
        raise RuntimeError(
            f"GCS object deletion failed ({resp.status_code}) for "
            f"gs://{bucket}/{clean_key}: {resp.text[:250]}")

    def upload_bytes(
        self,
        bucket: str,
        object_key: str,
        raw_bytes: bytes,
        content_type: str,
        gcp_token: str,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        boundary = f"===gcs_multipart_{uuid.uuid4().hex}==="
        meta_obj: Dict[str, object] = {
            "name": object_key,
            "contentType": content_type,
        }
        if custom_metadata:
            meta_obj["metadata"] = custom_metadata
        meta_bytes = json.dumps(meta_obj).encode("utf-8")

        buf = bytearray()
        buf.extend((f"--{boundary}\r\n"
                    "Content-Type: application/json; charset=UTF-8\r\n\r\n"
                   ).encode("utf-8"))
        buf.extend(meta_bytes)
        buf.extend(
            f"\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode(
                "utf-8"))
        buf.extend(raw_bytes)
        buf.extend(f"\r\n--{boundary}--".encode("utf-8"))

        url = f"{self.GCS_UPLOAD_API_BASE}/{bucket}/o?uploadType=multipart"
        resp = self._http_client.execute_request_with_retry(
            method="POST",
            url=url,
            data=bytes(buf),
            headers={
                "Authorization": f"Bearer {gcp_token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            timeout=(15, 45),
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(
                f"GCS multipart upload failed ({resp.status_code}) for "
                f"{object_key}: {resp.text[:250]}")
        return f"gs://{bucket}/{object_key}"

    def _init_resumable_session(
        self,
        bucket: str,
        object_key: str,
        content_type: str,
        gcp_token: str,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        meta_obj: Dict[str, object] = {
            "name": object_key,
            "contentType": content_type,
        }
        if custom_metadata:
            meta_obj["metadata"] = custom_metadata

        init_url = f"{self.GCS_UPLOAD_API_BASE}/{bucket}/o?uploadType=resumable"
        init_resp = self._http_client.execute_request_with_retry(
            method="POST",
            url=init_url,
            data=json.dumps(meta_obj).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {gcp_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": content_type,
            },
            timeout=(15, 45),
        )
        session_uri = init_resp.headers.get("Location", "")
        if (init_resp.status_code < 200 or init_resp.status_code >= 300 or
                not session_uri):
            raise RuntimeError("Failed initiating GCS resumable upload "
                               f"({init_resp.status_code}) for {object_key}")
        return session_uri

    @staticmethod
    def _read_aligned_chunk(chunk_iter: Iterator[bytes],
                            aligned_chunk: int) -> bytearray:
        buf = bytearray()
        while len(buf) < aligned_chunk:
            try:
                piece = next(chunk_iter)
            except StopIteration:
                break
            if piece:
                buf.extend(piece)
        return buf

    def upload_stream(
        self,
        bucket: str,
        object_key: str,
        response_stream: Any,
        content_type: str,
        gcp_token: str,
        chunk_size_bytes: int = 8 * 1024 * 1024,
        custom_metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        """Streams HTTP chunks directly to GCS (`uploadType=resumable`)."""
        aligned_chunk = max(
            GCS_RESUMABLE_ALIGNMENT_BYTES,
            (chunk_size_bytes // GCS_RESUMABLE_ALIGNMENT_BYTES) *
            GCS_RESUMABLE_ALIGNMENT_BYTES,
        )
        try:
            chunk_iter: Iterator[bytes] = response_stream.iter_content(
                chunk_size=aligned_chunk)
            first_buf = self._read_aligned_chunk(chunk_iter, aligned_chunk)
            if len(first_buf) < aligned_chunk:
                return self.upload_bytes(
                    bucket=bucket,
                    object_key=object_key,
                    raw_bytes=bytes(first_buf),
                    content_type=content_type,
                    gcp_token=gcp_token,
                    custom_metadata=custom_metadata,
                )

            session_uri = self._init_resumable_session(
                bucket=bucket,
                object_key=object_key,
                content_type=content_type,
                gcp_token=gcp_token,
                custom_metadata=custom_metadata,
            )

            offset = 0
            cur_chunk = bytes(first_buf)
            while True:
                next_buf = self._read_aligned_chunk(chunk_iter, aligned_chunk)
                is_final = len(next_buf) == 0
                total_str = str(offset + len(cur_chunk)) if is_final else "*"
                end_byte = offset + len(cur_chunk) - 1
                put_resp = self._http_client.execute_request_with_retry(
                    method="PUT",
                    url=session_uri,
                    data=cur_chunk,
                    headers={
                        "Content-Type":
                            content_type,
                        "Content-Range":
                            f"bytes {offset}-{end_byte}/{total_str}",
                    },
                    timeout=(15, 60),
                )
                code = put_resp.status_code
                if is_final:
                    if code < 200 or code >= 300:
                        raise RuntimeError(
                            f"GCS resumable final chunk failed ({code}) for "
                            f"{object_key}: {put_resp.text[:250]}")
                    return f"gs://{bucket}/{object_key}"
                if code != 308 and (code < 200 or code >= 300):
                    raise RuntimeError(
                        f"GCS resumable intermediate chunk failed ({code}) "
                        f"for {object_key}: {put_resp.text[:250]}")
                offset += len(cur_chunk)
                cur_chunk = bytes(next_buf)
        finally:
            if hasattr(response_stream, "close"):
                response_stream.close()
