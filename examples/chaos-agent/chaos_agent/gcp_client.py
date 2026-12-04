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

"""Authenticated Google Cloud HTTP/SDK client factories with SSRF protection and DI hooks."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import threading
from typing import Any, TypeVar, cast
from urllib.parse import urlparse
import warnings

from google.api_core.client_options import ClientOptions
import google.auth
from google.auth import external_account_authorized_user
from google.auth.exceptions import DefaultCredentialsError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials as UserCredentials

from .config import get_http_timeout

_ClientT = TypeVar("_ClientT")
_TRANSIENT_HTTP_CODES = frozenset({409, 429, 500, 502, 503, 504})
_TRANSIENT_GRPC_STATUSES = frozenset(
    {"ABORTED", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "INTERNAL", "DEADLINE_EXCEEDED"}
)

SessionProvider = Callable[[], Any]
SdkClientProvider = Callable[[type[Any], str | None], Any]

_session_local = threading.local()
_provider_lock = threading.Lock()
_session_provider: SessionProvider | None = None
_sdk_client_provider: SdkClientProvider | None = None


@dataclass(frozen=True)
class GcpErrorInfo:
    """Structured fields parsed from a Google Cloud HTTP error response."""

    http_status: int
    code: int | None
    status: str
    message: str
    reasons: tuple[str, ...]

    def summary(self) -> str:
        parts = [f"HTTP {self.http_status}"]
        if self.status:
            parts.append(self.status)
        if self.reasons:
            parts.append(f"reasons={','.join(self.reasons)}")
        if self.message:
            parts.append(self.message)
        return ": ".join(parts[:2]) + (f" ({'; '.join(parts[2:])})" if len(parts) > 2 else "")


class GcpApiError(RuntimeError):
    """Structured exception raised on Google Cloud REST/SDK failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "GCP_API_ERROR",
        http_status: int | None = None,
        gcp_status: str = "",
        reasons: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.http_status = http_status
        self.gcp_status = gcp_status
        self.reasons = reasons


def validate_googleapis_url(url: str) -> str:
    """Enforces https://*.googleapis.com with no embedded credentials or path traversal."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not (host == "googleapis.com" or host.endswith(".googleapis.com"))
        or parsed.username is not None
        or parsed.password is not None
        or "\\" in (url or "")
        or ".." in parsed.path.split("/")
    ):
        raise ValueError(f"Blocked outbound request to untrusted or malformed URL: {url}")
    return url


def parse_gcp_error(response: Any) -> GcpErrorInfo:
    """Extracts structured error code, status, message, and ErrorInfo reasons from a response."""
    http_status = int(getattr(response, "status_code", 0) or 0)
    raw_text = str(getattr(response, "text", "") or "").strip()
    body: Any = None
    try:
        body = response.json() if raw_text else None
    except (ValueError, TypeError):
        body = None

    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return GcpErrorInfo(
            http_status=http_status,
            code=None,
            status="",
            message=raw_text or f"HTTP {http_status}",
            reasons=(),
        )

    code_val = err.get("code")
    parsed_code = int(code_val) if isinstance(code_val, int) else None
    grpc_status = str(err.get("status") or "").strip().upper()
    message = str(err.get("message") or raw_text or f"HTTP {http_status}").strip()

    reasons: list[str] = []
    for key in ("details", "errors"):
        entries = err.get(key)
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict):
                    reason = str(item.get("reason") or "").strip()
                    if reason and reason not in reasons:
                        reasons.append(reason)

    return GcpErrorInfo(
        http_status=http_status,
        code=parsed_code,
        status=grpc_status,
        message=message,
        reasons=tuple(reasons),
    )


def is_service_disabled_error(response: Any) -> bool:
    """Returns True when a 403 response carries a structured SERVICE_DISABLED reason."""
    info = parse_gcp_error(response)
    return info.http_status == 403 and (
        "SERVICE_DISABLED" in info.reasons or "accessNotConfigured" in info.reasons
    )


def is_transient_error(response: Any) -> bool:
    """Returns True when an HTTP response indicates a retryable conflict or transient error."""
    info = parse_gcp_error(response)
    return (
        info.http_status in _TRANSIENT_HTTP_CODES
        or info.status in _TRANSIENT_GRPC_STATUSES
    )


def is_unimplemented_error(response: Any) -> bool:
    """Returns True when a response indicates HTTP 501 or gRPC UNIMPLEMENTED."""
    info = parse_gcp_error(response)
    return info.http_status == 501 or info.status == "UNIMPLEMENTED"


class GcpHttpSession(AuthorizedSession):
    """AuthorizedSession enforcing googleapis.com allowlisting and dynamic default timeouts."""

    def __init__(
        self,
        credentials: Any,
        default_timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(credentials, **kwargs)
        self._explicit_timeout = default_timeout

    def request(
        self,
        method: str | bytes,
        url: str | bytes,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        url_str = url.decode("utf-8", errors="strict") if isinstance(url, bytes) else url
        validate_googleapis_url(url_str)
        timeout = (
            self._explicit_timeout
            if self._explicit_timeout is not None
            else get_http_timeout()
        )
        kwargs.setdefault("timeout", timeout)
        return super().request(method, url_str, *args, **kwargs)


def configure_client_providers(
    *,
    session_provider: SessionProvider | None = None,
    sdk_client_provider: SdkClientProvider | None = None,
) -> None:
    """Configures dependency-injection providers for HTTP sessions and GAPIC SDK clients."""
    global _session_provider, _sdk_client_provider
    with _provider_lock:
        _session_provider = session_provider
        _sdk_client_provider = sdk_client_provider
    _session_local.session = None


def reset_client_providers() -> None:
    """Clears custom client providers and resets the thread-local cached HTTP session."""
    configure_client_providers(session_provider=None, sdk_client_provider=None)


@contextmanager
def override_client_providers(
    *,
    session_provider: SessionProvider | None = None,
    sdk_client_provider: SdkClientProvider | None = None,
) -> Iterator[None]:
    """Temporarily overrides HTTP/SDK client providers and restores previous state on exit."""
    with _provider_lock:
        prev_session = _session_provider
        prev_sdk = _sdk_client_provider
    configure_client_providers(
        session_provider=session_provider,
        sdk_client_provider=sdk_client_provider,
    )
    try:
        yield
    finally:
        configure_client_providers(
            session_provider=prev_session,
            sdk_client_provider=prev_sdk,
        )


def get_session() -> Any:
    """Returns the injected test session or a thread-local cached ADC GcpHttpSession."""
    with _provider_lock:
        provider = _session_provider
    if provider is not None:
        return provider()

    session = getattr(_session_local, "session", None)
    if session is None:
        credentials, _ = google.auth.default()
        session = GcpHttpSession(credentials)
        _session_local.session = session
    return session


def _credentials_need_quota_project(creds: Any) -> bool:
    """Returns True when creds are end-user ADC lacking an explicit quota_project_id."""
    if getattr(creds, "quota_project_id", None):
        return False
    return isinstance(
        creds, (UserCredentials, external_account_authorized_user.Credentials)
    )


def build_sdk_client(
    client_cls: type[_ClientT],
    quota_project_id: str | None = None,
) -> _ClientT:
    """Instantiates a GAPIC SDK client, applying quota_project_id only for bare end-user ADC."""
    clean_quota_project = (quota_project_id or "").strip() or None
    with _provider_lock:
        provider = _sdk_client_provider
    if provider is not None:
        return cast(_ClientT, provider(client_cls, clean_quota_project))

    if clean_quota_project:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                creds, _ = google.auth.default()
            needs_quota = _credentials_need_quota_project(creds)
        except DefaultCredentialsError:
            needs_quota = False
        if needs_quota:
            return cast(
                _ClientT,
                cast(Any, client_cls)(
                    client_options=ClientOptions(quota_project_id=clean_quota_project)
                ),
            )
    return client_cls()
