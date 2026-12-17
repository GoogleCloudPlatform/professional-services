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
"""GCP Metadata Server token provider and Secret Manager credential provider."""

from __future__ import annotations

import abc
import base64
import json
import os
import re
import subprocess
import threading
import time
from typing import Any, Dict, Optional
import urllib.request

from confluence_ingestion.core.config import CredentialConfig
from confluence_ingestion.core.http_client import RateLimitedHttpClient

try:
    from google.cloud import secretmanager  # type: ignore[import-untyped]
except ImportError:
    secretmanager = None  # type: ignore[assignment]

_SECRET_RESOURCE_RE = re.compile(
    r"^projects/([^/]+)/secrets/([^/]+)(?:/versions/([^/:]+))?$")


class GcpMetadataTokenProvider:
    """Thread-safe GCP OAuth2 token provider using GCE Metadata or ADC."""

    METADATA_TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/"
                          "instance/service-accounts/default/token")
    EXPIRY_SAFETY_MARGIN_SEC = 120.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached_token: str = ""
        self._expires_at_epoch: float = 0.0

    def fetch_access_token(self) -> str:
        """Returns a valid GCP OAuth2 access token, refreshing before expiry."""
        now = time.time()
        if self._cached_token and now < self._expires_at_epoch:
            return self._cached_token

        with self._lock:
            now = time.time()
            if self._cached_token and now < self._expires_at_epoch:
                return self._cached_token

            token, ttl = self._fetch_from_metadata_server()
            if token:
                self._cached_token = token
                self._expires_at_epoch = now + max(
                    60.0, ttl - self.EXPIRY_SAFETY_MARGIN_SEC)
                return token

            fallback_token = self._fetch_from_adc_or_env()
            self._cached_token = fallback_token
            self._expires_at_epoch = now + 1800.0
            return self._cached_token

    def _fetch_from_metadata_server(self) -> tuple[str, float]:
        try:
            req = urllib.request.Request(
                self.METADATA_TOKEN_URL,
                headers={"Metadata-Flavor": "Google"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return (
                    str(payload["access_token"]),
                    float(payload.get("expires_in", 3600)),
                )
        except Exception:
            return "", 0.0

    @staticmethod
    def _fetch_from_adc_or_env() -> str:
        env_tok = os.environ.get("GCP_ACCESS_TOKEN", "").strip()
        if env_tok:
            return env_tok
        try:
            import google.auth
            import google.auth.transport.requests

            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"])
            creds.refresh(google.auth.transport.requests.Request())
            return str(creds.token)
        except Exception:
            out = subprocess.check_output(
                ["gcloud", "auth", "print-access-token"],
                timeout=20,
                text=True,
            )
            return out.strip()


class CredentialProvider(abc.ABC):
    """Abstract collaborator returning raw secret payloads."""

    @abc.abstractmethod
    def fetch_secret_payload(self, config: CredentialConfig) -> str:
        """Fetches the plaintext secret payload for the given configuration."""
        raise NotImplementedError


class GcpSecretManagerProvider(CredentialProvider):
    """Thread-safe, per-process cached GCP Secret Manager resolver."""

    SM_BASE_URL = "https://secretmanager.googleapis.com/v1"

    def __init__(
        self,
        token_provider: Optional[GcpMetadataTokenProvider] = None,
        http_client: Optional[RateLimitedHttpClient] = None,
        http_session: Optional[Any] = None,
    ) -> None:
        self._has_custom_transport = bool(token_provider is not None or
                                          http_client is not None or
                                          http_session is not None)
        self.token_provider = token_provider or GcpMetadataTokenProvider()
        self._lock = threading.Lock()
        self._cache: Dict[str, str] = {}
        self._http_client = http_client or RateLimitedHttpClient.for_gcp_api(
            token_provider=self.token_provider,
            http_session=http_session,
        )

    @property
    def http_client(self) -> RateLimitedHttpClient:
        """Returns the underlying `RateLimitedHttpClient`."""
        return self._http_client

    def fetch_secret_payload(self, config: CredentialConfig) -> str:
        """Resolves and caches secret payloads from GCP Secret Manager."""
        if not config.secret_id:
            return config.fallback_payload

        cached = self._cache.get(config.secret_id)
        if cached is not None:
            return cached

        with self._lock:
            cached = self._cache.get(config.secret_id)
            if cached is not None:
                return cached

            decoded = self._resolve_secret(config.secret_id.strip())
            self._cache[config.secret_id] = decoded
            return decoded

    def _resolve_secret(self, secret_resource: str) -> str:
        match = _SECRET_RESOURCE_RE.match(secret_resource)
        if (match and not self._has_custom_transport and
                secretmanager is not None):
            proj_id, sec_name, ver = (
                match.group(1),
                match.group(2),
                match.group(3) or "latest",
            )
            full_name = f"projects/{proj_id}/secrets/{sec_name}/versions/{ver}"
            client = secretmanager.SecretManagerServiceClient()
            response = client.access_secret_version(request={"name": full_name})
            return response.payload.data.decode("utf-8").strip()

        if match and not match.group(3):
            secret_resource = f"{secret_resource}/versions/latest"

        gcp_token = self.token_provider.fetch_access_token()
        url = f"{self.SM_BASE_URL}/{secret_resource}:access"
        resp = self._http_client.execute_request_with_retry(
            method="GET",
            url=url,
            headers={
                "Authorization": f"Bearer {gcp_token}",
                "Accept": "application/json",
            },
            timeout=(10, 15),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Secret Manager HTTP {resp.status_code} accessing "
                f"'{secret_resource}'")
        data = resp.json()
        return base64.b64decode(data["payload"]["data"]).decode("utf-8").strip()
