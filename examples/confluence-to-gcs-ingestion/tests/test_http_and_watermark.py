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
"""Unit tests for RateLimitedHttpClient retries and GCS watermark guard."""

from __future__ import annotations

import json
from typing import Dict, List, Optional, Tuple
from unittest.mock import MagicMock

from confluence_ingestion.core.config import (
    CredentialConfig,
    GcsSinkConfig,
    HttpRateLimitConfig,
    WatermarkConfig,
)
from confluence_ingestion.core.credentials import (
    GcpMetadataTokenProvider,
    GcpSecretManagerProvider,
)
from confluence_ingestion.core.http_client import (
    HttpAuthContext,
    HttpResponsePayload,
    RateLimitedHttpClient,
)
from confluence_ingestion.core.storage_sink import UnstructuredStorageSink
from confluence_ingestion.core.watermark_store import (
    GcsWatermarkStateStore,
    apply_lookback_margin,
    parse_watermark_instant,
)


def test_rate_limited_http_client_retries_429_and_refreshes_401() -> None:

    class _FakeResp:

        def __init__(
            self,
            status_code: int,
            body: bytes = b"{}",
            headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.status_code = status_code
            self.content = body
            self.text = body.decode("utf-8")
            self.headers = headers or {}

    class _FakeSession:

        def __init__(self, responses: List[_FakeResp]) -> None:
            self.responses = list(responses)
            self.calls: List[Tuple[str, str]] = []
            self.headers: Dict[str, str] = {}

        def request(self, method: str, url: str, **kwargs: object) -> _FakeResp:
            del kwargs
            self.calls.append((method, url))
            return self.responses.pop(0)

    refresh_calls: List[bool] = []
    auth_ctx = HttpAuthContext(
        token_refresher=lambda force: (refresh_calls.append(force) or {
            "Authorization": "Bearer fresh"
        }))
    fake_sess = _FakeSession([
        _FakeResp(401, b'{"error":"expired"}'),
        _FakeResp(429, b'{"error":"rate"}', {"Retry-After": "0"}),
        _FakeResp(200, b'{"ok":true}', {"X-Test": "1"}),
    ])
    client = RateLimitedHttpClient(
        config=HttpRateLimitConfig(requests_per_sec_per_partition=1000.0,
                                   max_retries=3),
        auth_context=auth_ctx,
        http_session=fake_sess,
    )
    resp = client.execute_request_with_retry("GET", "https://example.com/v1")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert len(fake_sess.calls) == 3
    assert True in refresh_calls


def test_secret_manager_caches_and_decodes_base64_payload() -> None:
    import base64

    encoded = base64.b64encode(b'{"api_token":"tok-abc"}').decode("ascii")
    mock_tok = MagicMock(spec=GcpMetadataTokenProvider)
    mock_tok.fetch_access_token.return_value = "gcp-tok"

    mock_http = MagicMock(spec=RateLimitedHttpClient)
    mock_http.execute_request_with_retry.return_value = HttpResponsePayload(
        200,
        json.dumps({
            "payload": {
                "data": encoded
            }
        }).encode("utf-8"),
        {},
    )
    provider = GcpSecretManagerProvider(token_provider=mock_tok,
                                        http_client=mock_http)
    cfg = CredentialConfig(
        secret_id="projects/p1/secrets/confluence-token/versions/latest")
    assert provider.fetch_secret_payload(cfg) == '{"api_token":"tok-abc"}'
    assert provider.fetch_secret_payload(cfg) == '{"api_token":"tok-abc"}'
    assert mock_http.execute_request_with_retry.call_count == 1


def test_watermark_parsing_lookback_and_monotonic_guard() -> None:
    inst = parse_watermark_instant("2026-10-28T12:00:00Z")
    assert inst.year == 2026 and inst.month == 10 and inst.day == 28
    assert (apply_lookback_margin("2026-10-28T12:00:00Z",
                                  10) == "2026-10-28 11:50:00.000")
    assert apply_lookback_margin("1970-01-01T00:00:00Z",
                                 10) == "1970-01-01 00:00"

    uploaded: List[Dict[str, object]] = []
    mock_sink = MagicMock(spec=UnstructuredStorageSink)
    mock_sink.upload_bytes.side_effect = lambda **kw: (uploaded.append(
        json.loads(kw["raw_bytes"].decode("utf-8"))) or "gs://bkt-1/wm")
    mock_tok = MagicMock(spec=GcpMetadataTokenProvider)
    mock_tok.fetch_access_token.return_value = "tok"
    fake_http = MagicMock(spec=RateLimitedHttpClient)

    wm_store = GcsWatermarkStateStore(
        wm_config=WatermarkConfig(pipeline_name="p-wm", full_refresh=False),
        gcs_config=GcsSinkConfig(bucket_name="bkt-1", root_prefix="raw/conf"),
        token_provider=mock_tok,
        gcs_sink=mock_sink,
        http_client=fake_http,
    )
    wm_store._read_raw_json_object = MagicMock(  # type: ignore[method-assign]
        return_value={"watermark_ts": "2026-10-28T12:00:00Z"})

    # Older candidate must NOT regress watermark.
    wm_store.commit_watermark("2026-10-28T09:00:00Z", "run-old", 5)
    assert uploaded[-1]["watermark_ts"] == "2026-10-28T12:00:00Z"

    # Newer candidate advances watermark.
    wm_store.commit_watermark("2026-10-28T15:30:00Z", "run-new", 8)
    assert uploaded[-1]["watermark_ts"] == "2026-10-28T15:30:00Z"
