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
"""Incremental high-water mark store on GCS with monotonic regression guard."""

from __future__ import annotations

import abc
import datetime
import json
import logging
from typing import Any, Dict, Optional
import urllib.parse

from confluence_ingestion.core.config import GcsSinkConfig, WatermarkConfig
from confluence_ingestion.core.credentials import GcpMetadataTokenProvider
from confluence_ingestion.core.http_client import RateLimitedHttpClient
from confluence_ingestion.core.storage_sink import (
    GcsMultipartStorageSink,
    UnstructuredStorageSink,
)

logger = logging.getLogger(__name__)


def parse_watermark_instant(raw: str) -> datetime.datetime:
    """Parses an ISO-8601 or space-delimited timestamp into UTC `datetime`."""
    trimmed = (raw or "").strip()
    if not trimmed:
        return datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    normalized = trimmed
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    elif "T" in normalized and "+" not in normalized:
        normalized = normalized + "+00:00"
    elif " " in normalized:
        with_t = normalized.replace(" ", "T")
        if with_t.count(":") == 1:
            normalized = with_t + ":00+00:00"
        elif "+" not in with_t:
            normalized = with_t + "+00:00"
    try:
        parsed_dt = datetime.datetime.fromisoformat(normalized)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=datetime.timezone.utc)
        return parsed_dt.astimezone(datetime.timezone.utc)
    except Exception:
        return datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def apply_lookback_margin(raw_ts: str, lookback_minutes: int) -> str:
    """Subtracts `lookback_minutes` from `raw_ts` to guard against clock skew."""
    parsed_dt = parse_watermark_instant(raw_ts)
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    if parsed_dt <= epoch:
        return "1970-01-01 00:00"
    adjusted = max(
        epoch,
        parsed_dt - datetime.timedelta(minutes=max(0, lookback_minutes)),
    )
    millis = adjusted.microsecond // 1000
    return f"{adjusted.strftime('%Y-%m-%d %H:%M:%S')}.{millis:03d}"


class WatermarkStateStore(abc.ABC):
    """Abstract incremental watermark state store."""

    @abc.abstractmethod
    def read_watermark_iso(self) -> str:
        """Reads the effective high-water mark timestamp string."""
        raise NotImplementedError

    @abc.abstractmethod
    def commit_watermark(self, max_mod_str: str, batch_run_id: str,
                         row_count: int) -> None:
        """Atomically commits the new high-water mark after a batch succeeds."""
        raise NotImplementedError


class GcsWatermarkStateStore(WatermarkStateStore):
    """Atomic GCS object state store (`<prefix>/_state/watermark.json`)."""

    GCS_API_BASE = "https://storage.googleapis.com/storage/v1/b"
    STATE_RELATIVE_PATH = "_state/watermark.json"

    def __init__(
        self,
        wm_config: WatermarkConfig,
        gcs_config: GcsSinkConfig,
        token_provider: Optional[GcpMetadataTokenProvider] = None,
        gcs_sink: Optional[UnstructuredStorageSink] = None,
        http_session: Optional[Any] = None,
        http_client: Optional[RateLimitedHttpClient] = None,
    ) -> None:
        self.wm_config = wm_config
        self.gcs_config = gcs_config
        self.token_provider = token_provider or GcpMetadataTokenProvider()
        self._http_client = http_client or RateLimitedHttpClient.for_gcp_api(
            token_provider=self.token_provider,
            http_session=http_session,
        )
        self.gcs_sink = gcs_sink or GcsMultipartStorageSink(
            http_client=self._http_client)

    @property
    def http_client(self) -> RateLimitedHttpClient:
        """Returns the underlying `RateLimitedHttpClient`."""
        return self._http_client

    @property
    def state_object_key(self) -> str:
        return f"{self.gcs_config.normalized_prefix}/{self.STATE_RELATIVE_PATH}"

    def _read_raw_json_object(self, object_key: str,
                              gcp_token: str) -> Dict[str, Any]:
        enc_obj = urllib.parse.quote(object_key, safe="")
        url = (f"{self.GCS_API_BASE}/{self.gcs_config.bucket_name}/o/{enc_obj}"
               "?alt=media")
        resp = self._http_client.execute_request_with_retry(
            method="GET",
            url=url,
            headers={"Authorization": f"Bearer {gcp_token}"},
            timeout=(10, 15),
        )
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        if resp.status_code == 404:
            return {}
        raise RuntimeError(
            f"GCS watermark GET failed ({resp.status_code}) for "
            f"gs://{self.gcs_config.bucket_name}/{object_key}: {resp.text[:250]}"
        )

    def read_watermark_iso(self) -> str:
        if self.wm_config.full_refresh:
            return "1970-01-01 00:00"
        if (self.wm_config.modified_since_override and
                self.wm_config.modified_since_override.strip()):
            return self.wm_config.modified_since_override.strip()
        gcp_token = self.token_provider.fetch_access_token()
        payload = self._read_raw_json_object(self.state_object_key, gcp_token)
        ts_str = str(payload.get("watermark_ts", "")).strip()
        if ts_str:
            return apply_lookback_margin(ts_str,
                                         self.wm_config.lookback_minutes)
        return "1970-01-01 00:00"

    def commit_watermark(self, max_mod_str: str, batch_run_id: str,
                         row_count: int) -> None:
        gcp_token = self.token_provider.fetch_access_token()
        existing_payload = self._read_raw_json_object(self.state_object_key,
                                                      gcp_token)
        effective_ts = max_mod_str
        if not self.wm_config.full_refresh:
            existing_raw_ts = str(existing_payload.get("watermark_ts",
                                                       "")).strip()
            if existing_raw_ts:
                existing_dt = parse_watermark_instant(existing_raw_ts)
                candidate_dt = parse_watermark_instant(max_mod_str)
                if candidate_dt < existing_dt:
                    logger.warning(
                        "Preserving stored high-water mark %s over older "
                        "candidate %s for batch %s (monotonic guard).",
                        existing_raw_ts,
                        max_mod_str,
                        batch_run_id,
                    )
                    effective_ts = existing_raw_ts

        updated_iso = (datetime.datetime.now(
            datetime.timezone.utc).isoformat().replace("+00:00", "Z"))
        state_obj: Dict[str, Any] = {
            "pipeline_name": self.wm_config.pipeline_name,
            "watermark_ts": effective_ts,
            "batch_run_id": batch_run_id,
            "rows_processed": int(row_count),
            "status": "SUCCEEDED",
            "updated_at": updated_iso,
        }
        self.gcs_sink.upload_bytes(
            bucket=self.gcs_config.bucket_name,
            object_key=self.state_object_key,
            raw_bytes=json.dumps(state_obj, indent=2).encode("utf-8"),
            content_type="application/json; charset=UTF-8",
            gcp_token=gcp_token,
        )
