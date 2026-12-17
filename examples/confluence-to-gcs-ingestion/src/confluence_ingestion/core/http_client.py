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
"""Rate-limited, retry-resilient HTTP client with pooled keep-alive sessions."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import random
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests
from requests.adapters import HTTPAdapter

from confluence_ingestion.core.config import HttpRateLimitConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HttpAuthContext:
    """Resolved authentication context bound into `RateLimitedHttpClient`."""

    request_headers: Dict[str, str] = field(default_factory=dict, repr=False)
    session_auth: Optional[Any] = field(default=None, repr=False)
    token_refresher: Optional[Callable[[bool], Dict[str,
                                                    str]]] = field(default=None,
                                                                   repr=False)


@dataclass(frozen=True)
class HttpResponsePayload:
    """Immutable HTTP response status code, raw bytes, and headers."""

    status_code: int
    body: bytes
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Decodes `body` as a UTF-8 string."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parses `body` as JSON, returning `{}` when empty."""
        if not self.body:
            return {}
        return json.loads(self.body.decode("utf-8"))


class RateLimitedHttpClient:
    """Thread-safe HTTP keep-alive pooled client with QPS pacing and backoff."""

    def __init__(
        self,
        config: HttpRateLimitConfig,
        auth_context: Optional[HttpAuthContext] = None,
        http_session: Optional[Any] = None,
    ) -> None:
        self.config = config
        self._auth_context = auth_context
        self._lock = threading.Lock()
        self._next_allowed_epoch = 0.0
        self._min_interval_sec = (1.0 / config.requests_per_sec_per_partition
                                  if config.requests_per_sec_per_partition > 0
                                  else 0.0)
        if config.skip_ssl_verify:
            logger.warning(
                "TLS certificate verification is disabled (skip_ssl_verify=True). "
                "Use ssl_cert_path with your private CA bundle in production.")
        self._session = http_session or requests.Session()
        self._session.verify = config.verify_setting
        if auth_context is not None:
            if auth_context.request_headers:
                self._session.headers.update(auth_context.request_headers)
            if auth_context.session_auth is not None:
                self._session.auth = auth_context.session_auth
        if config.proxy_url and config.proxy_url.strip():
            clean_proxy = config.proxy_url.strip()
            self._session.proxies = {"http": clean_proxy, "https": clean_proxy}
        if hasattr(self._session, "mount"):
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            self._session.mount("https://", adapter)
            self._session.mount("http://", adapter)

    @classmethod
    def for_gcp_api(
        cls,
        token_provider: Optional[Any] = None,
        requests_per_sec: float = 20.0,
        max_retries: int = 4,
        connect_timeout_seconds: int = 15,
        read_timeout_seconds: int = 60,
        quota_project_id: str = "",
        http_session: Optional[Any] = None,
    ) -> "RateLimitedHttpClient":
        """Builds a client pre-configured for Google Cloud REST APIs."""
        auth_ctx: Optional[HttpAuthContext] = None
        if token_provider is not None:

            def _refresh_gcp_headers(_force: bool = False) -> Dict[str, str]:
                tok = token_provider.fetch_access_token()
                hdrs: Dict[str, str] = {"Authorization": f"Bearer {tok}"}
                if quota_project_id:
                    hdrs["x-goog-user-project"] = quota_project_id
                return hdrs

            auth_ctx = HttpAuthContext(token_refresher=_refresh_gcp_headers)

        return cls(
            config=HttpRateLimitConfig(
                requests_per_sec_per_partition=requests_per_sec,
                max_retries=max_retries,
                connect_timeout_seconds=connect_timeout_seconds,
                read_timeout_seconds=read_timeout_seconds,
            ),
            auth_context=auth_ctx,
            http_session=http_session,
        )

    @property
    def session(self) -> Any:
        """Returns the underlying pooled `requests.Session`."""
        return self._session

    def _refresh_auth_headers_if_supported(self,
                                           force_refresh: bool = False) -> bool:
        if (self._auth_context is None or
                self._auth_context.token_refresher is None):
            return False
        refreshed = self._auth_context.token_refresher(force_refresh)
        if refreshed:
            with self._lock:
                self._session.headers.update(refreshed)
            return True
        return False

    def pace_next_request(self) -> None:
        """Enforces per-partition QPS pacing across worker requests."""
        if self._min_interval_sec <= 0.0:
            return
        with self._lock:
            now = time.time()
            wait_sec = self._next_allowed_epoch - now
            if wait_sec > 0.0:
                time.sleep(wait_sec)
                self._next_allowed_epoch += self._min_interval_sec
            else:
                self._next_allowed_epoch = now + self._min_interval_sec

    @staticmethod
    def _compute_backoff_seconds(
        attempt: int,
        retry_after: Optional[str] = None,
        cap_seconds: float = 30.0,
    ) -> float:
        if retry_after:
            try:
                parsed = float(str(retry_after).strip())
                if parsed >= 0.0:
                    return min(cap_seconds, parsed) + random.uniform(0.05, 0.35)
            except ValueError:
                pass
        return min(cap_seconds, 0.5 * (2**attempt)) + random.uniform(0.05, 0.35)

    def open_binary_stream_with_retry(self,
                                      url: str,
                                      headers: Optional[Dict[str, str]] = None
                                     ) -> Any:
        """Opens an unbuffered HTTP stream (`stream=True`) with retries."""
        hdrs = dict(headers or {})
        timeout = (
            self.config.connect_timeout_seconds,
            self.config.read_timeout_seconds,
        )
        refreshed_401 = False
        for attempt in range(self.config.max_retries + 1):
            try:
                self._refresh_auth_headers_if_supported(force_refresh=False)
                resp = self._session.get(
                    url,
                    headers=hdrs,
                    timeout=timeout,
                    verify=self.config.verify_setting,
                    stream=True,
                )
                code = resp.status_code
                if (code == 401 and not refreshed_401 and
                        self._refresh_auth_headers_if_supported(
                            force_refresh=True)):
                    refreshed_401 = True
                    resp.close()
                    continue
                if code == 429 or code >= 500:
                    retry_after = resp.headers.get("Retry-After")
                    resp.close()
                    if attempt == self.config.max_retries:
                        raise RuntimeError(
                            f"HTTP stream download failed ({code}) after "
                            f"{attempt} retries: {url}")
                    time.sleep(
                        self._compute_backoff_seconds(attempt, retry_after))
                    continue
                return resp
            except requests.RequestException:
                if attempt == self.config.max_retries:
                    raise
                time.sleep(
                    self._compute_backoff_seconds(attempt, cap_seconds=15.0))
        raise RuntimeError(f"Unreachable HTTP stream retry exit for {url}")

    def _dispatch_session_request(
        self,
        verb: str,
        url: str,
        headers: Dict[str, str],
        params: Optional[Dict[str, Any]],
        data: Optional[Any],
        timeout: Any,
    ) -> Any:
        verify_opt = getattr(self._session, "verify",
                             self.config.verify_setting)
        if params is not None and hasattr(self._session, "request"):
            return self._session.request(
                verb,
                url,
                params=params,
                data=data,
                headers=headers,
                timeout=timeout,
            )
        if verb == "GET" and data is None and hasattr(self._session, "get"):
            return self._session.get(url,
                                     headers=headers,
                                     timeout=timeout,
                                     verify=verify_opt)
        if verb == "POST" and hasattr(self._session, "post"):
            return self._session.post(
                url,
                data=data,
                headers=headers,
                timeout=timeout,
                verify=verify_opt,
            )
        if verb == "PUT" and hasattr(self._session, "put"):
            return self._session.put(
                url,
                data=data,
                headers=headers,
                timeout=timeout,
                verify=verify_opt,
            )
        if verb == "DELETE" and data is None and hasattr(
                self._session, "delete"):
            return self._session.delete(url,
                                        headers=headers,
                                        timeout=timeout,
                                        verify=verify_opt)
        return self._session.request(
            verb,
            url,
            params=params,
            data=data,
            headers=headers,
            timeout=timeout,
        )

    @staticmethod
    def _extract_response_bytes(resp: Any) -> bytes:
        raw_content = getattr(resp, "content", None)
        if isinstance(raw_content, (bytes, bytearray)):
            return bytes(raw_content)
        raw_text = getattr(resp, "text", None)
        if isinstance(raw_text, str):
            return raw_text.encode("utf-8")
        return b""

    def execute_request_with_retry(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_payload: Optional[Dict[str, Any]] = None,
        data: Optional[Any] = None,
        timeout: Optional[Any] = None,
        retry_on_504: bool = True,
    ) -> HttpResponsePayload:
        """Executes an HTTP request with QPS pacing, 401 refresh, and backoff."""
        verb = (method or "GET").strip().upper()
        hdrs = dict(headers or {})
        if json_payload is not None:
            hdrs.setdefault("Content-Type", "application/json")
            body_data: Any = json.dumps(json_payload).encode("utf-8")
        else:
            body_data = data

        req_timeout = (timeout if timeout is not None else (
            self.config.connect_timeout_seconds,
            self.config.read_timeout_seconds,
        ))
        self.pace_next_request()
        refreshed_401 = False
        for attempt in range(self.config.max_retries + 1):
            try:
                if "Authorization" not in hdrs:
                    self._refresh_auth_headers_if_supported(force_refresh=False)
                resp = self._dispatch_session_request(
                    verb=verb,
                    url=url,
                    headers=hdrs,
                    params=params,
                    data=body_data,
                    timeout=req_timeout,
                )
                code = int(getattr(resp, "status_code", 200))
                payload_bytes = self._extract_response_bytes(resp)
                resp_headers = dict(getattr(resp, "headers", None) or {})

                if (code == 401 and not refreshed_401 and
                        self._refresh_auth_headers_if_supported(
                            force_refresh=True)):
                    refreshed_401 = True
                    continue
                is_retryable = code == 429 or (code >= 500 and
                                               (retry_on_504 or code != 504))
                if is_retryable and attempt < self.config.max_retries:
                    time.sleep(
                        self._compute_backoff_seconds(
                            attempt, resp_headers.get("Retry-After")))
                    continue
                return HttpResponsePayload(
                    status_code=code,
                    body=payload_bytes,
                    headers=resp_headers,
                )
            except requests.RequestException:
                if attempt == self.config.max_retries:
                    raise
                time.sleep(
                    self._compute_backoff_seconds(attempt, cap_seconds=15.0))
        return HttpResponsePayload(status_code=599, body=b"", headers={})

    def execute_bytes_with_retry(
            self,
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        """Executes an HTTP GET request with exponential backoff and jitter."""
        return self.execute_request_with_retry(method="GET",
                                               url=url,
                                               headers=headers)

    def execute_string_with_retry(
            self,
            url: str,
            headers: Optional[Dict[str, str]] = None) -> HttpResponsePayload:
        """Alias for `execute_bytes_with_retry` returning raw bytes."""
        return self.execute_bytes_with_retry(url, headers)
