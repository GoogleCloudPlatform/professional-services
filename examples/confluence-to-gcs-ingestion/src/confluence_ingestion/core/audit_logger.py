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
"""GCS structured governance and audit logger for batch ingestion runs."""

from __future__ import annotations

import datetime
import json
from typing import Any, Dict, List, Optional

from confluence_ingestion.core.config import (
    AclGrantRecord,
    AuditEventRecord,
    GcsSinkConfig,
)
from confluence_ingestion.core.storage_sink import UnstructuredStorageSink


def build_batch_run_summary_record(
    batch_run_id: str,
    pipeline_name: str,
    copied_count: int,
    excluded_count: int,
    failed_count: int,
    attachments_uploaded_count: int,
    effective_watermark_from: str,
    committed_watermark_to: str,
    deleted_count: int = 0,
    status: Optional[str] = None,
    completed_at: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Constructs a canonical batch run summary record."""
    ts = completed_at or datetime.datetime.now(datetime.timezone.utc)
    resolved_status = status or ("SUCCEEDED" if int(failed_count) == 0 else
                                 "COMPLETED_WITH_FAILURES")
    return {
        "batch_run_id": str(batch_run_id),
        "pipeline_name": str(pipeline_name),
        "status": str(resolved_status),
        "copied_count": int(copied_count),
        "excluded_count": int(excluded_count),
        "deleted_count": int(deleted_count),
        "failed_count": int(failed_count),
        "attachments_uploaded_count": int(attachments_uploaded_count),
        "effective_watermark_from": str(effective_watermark_from or ""),
        "committed_watermark_to": str(committed_watermark_to or ""),
        "completed_at": ts,
    }


class GcsAuditLogger:
    """Writes JSONL file events, ACL grants, and run summaries to `_audit/`."""

    JSONL_MEDIA_TYPE = "application/x-ndjson; charset=UTF-8"
    JSON_MEDIA_TYPE = "application/json; charset=UTF-8"

    def __init__(self, config: GcsSinkConfig,
                 storage_sink: UnstructuredStorageSink) -> None:
        self.config = config
        self.storage_sink = storage_sink

    def flush_partition_audit_events(
        self,
        batch_run_id: str,
        partition_id: int,
        events: List[AuditEventRecord],
        gcp_token: str,
    ) -> Optional[str]:
        """Flushes per-partition document audit records as a JSONL shard."""
        if not events:
            return None
        lines = [
            json.dumps({
                "batch_run_id": audit_event.batch_run_id,
                "document_id": audit_event.document_id,
                "container_key": audit_event.container_key,
                "title": audit_event.title,
                "version_number": audit_event.version_number,
                "status": audit_event.status,
                "attachments_uploaded": audit_event.attachments_uploaded,
                "error_message": audit_event.error_message,
                "last_modified_at": audit_event.last_modified_at_iso,
                "recorded_at": audit_event.recorded_at_iso,
            }) for audit_event in events
        ]
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        object_key = (f"{self.config.normalized_prefix}/_audit/files/"
                      f"batch={batch_run_id}/part-{partition_id:05d}.jsonl")
        return self.storage_sink.upload_bytes(
            bucket=self.config.bucket_name,
            object_key=object_key,
            raw_bytes=payload,
            content_type=self.JSONL_MEDIA_TYPE,
            gcp_token=gcp_token,
        )

    def flush_partition_acl_grants(
        self,
        batch_run_id: str,
        partition_id: int,
        grants: List[AclGrantRecord],
        gcp_token: str,
    ) -> Optional[str]:
        """Flushes per-partition ACL grant records as a JSONL shard."""
        if not grants:
            return None
        lines = [
            json.dumps({
                "document_id": grant.document_id,
                "container_key": grant.container_key,
                "principal_type": grant.principal_type,
                "principal_id": grant.principal_id,
                "is_inherited": grant.is_inherited,
                "role": getattr(grant, "role", "read") or "read",
            }) for grant in grants
        ]
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        object_key = (f"{self.config.normalized_prefix}/_audit/acls/"
                      f"batch={batch_run_id}/part-{partition_id:05d}.jsonl")
        return self.storage_sink.upload_bytes(
            bucket=self.config.bucket_name,
            object_key=object_key,
            raw_bytes=payload,
            content_type=self.JSONL_MEDIA_TYPE,
            gcp_token=gcp_token,
        )

    def write_run_summary(
        self,
        batch_run_id: str,
        copied_count: int,
        excluded_count: int,
        failed_count: int,
        attachments_uploaded_count: int,
        effective_watermark_used: str,
        committed_watermark: str,
        gcp_token: str,
        deleted_count: int = 0,
        pipeline_name: str = "confluence_to_gcs",
    ) -> str:
        """Writes the driver-level JSON summary for a completed batch run."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        summary_obj = build_batch_run_summary_record(
            batch_run_id=batch_run_id,
            pipeline_name=pipeline_name,
            copied_count=copied_count,
            excluded_count=excluded_count,
            failed_count=failed_count,
            attachments_uploaded_count=attachments_uploaded_count,
            effective_watermark_from=effective_watermark_used,
            committed_watermark_to=committed_watermark,
            deleted_count=deleted_count,
            completed_at=now_utc,
        )
        summary_obj["completed_at"] = now_utc.isoformat().replace("+00:00", "Z")
        object_key = (
            f"{self.config.normalized_prefix}/_audit/runs/{batch_run_id}.json")
        return self.storage_sink.upload_bytes(
            bucket=self.config.bucket_name,
            object_key=object_key,
            raw_bytes=json.dumps(summary_obj, indent=2).encode("utf-8"),
            content_type=self.JSON_MEDIA_TYPE,
            gcp_token=gcp_token,
        )
