# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Structured Compute Engine Reservations API error classification."""

from __future__ import annotations

from typing import Any

from google.api_core import exceptions as api_exceptions

_STOCKOUT_MARKERS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "RESOURCE_POOL_EXHAUSTED",
    "DOES NOT HAVE ENOUGH RESOURCES AVAILABLE",
    "STOCKOUT",
)

_QUOTA_MARKERS = (
    "QUOTA_EXCEEDED",
    "EXCEEDED_QUOTA",
)

_LIMIT_MARKERS = (
    "MAXIMUM SHARED RESERVATION COUNT EXCEEDED",
    "LIMIT_EXCEEDED",
    "RESERVATION_LIMIT",
)

_POLICY_OR_PERMISSION_MARKERS = (
    "CONSTRAINT_VIOLATED",
    "SHAREDRESERVATIONSOWNERPROJECTS",
    "PERMISSION_DENIED",
    "ACCESS_DENIED",
)

_CONFLICT_OR_IN_USE_MARKERS = (
    "RESOURCE_IN_USE",
    "ALREADY_EXISTS",
    "FAILED_PRECONDITION",
    "IN_USE_BY",
    "CONSUMING THE RESERVATION",
)


class ReservationApiError(Exception):
    """Structured error raised when a Compute Engine Reservations API call fails."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        action_type: str,
        zone: str,
        reservation_name: str,
        gcp_error_code: str | None = None,
        http_status: int | None = None,
        operation_id: str | None = None,
        details: list[dict[str, Any]] | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.category = category
        self.action_type = action_type
        self.zone = zone
        self.reservation_name = reservation_name
        self.gcp_error_code = gcp_error_code
        self.http_status = http_status
        self.operation_id = operation_id
        self.details = details or []
        self.__cause__ = cause

    def to_dict(self) -> dict[str, Any]:
        """Serialize error details for JSON logs and SyncReport."""
        payload: dict[str, Any] = {
            "category": self.category,
            "action_type": self.action_type,
            "zone": self.zone,
            "reservation_name": self.reservation_name,
            "message": self.message,
        }
        if self.gcp_error_code:
            payload["gcp_error_code"] = self.gcp_error_code
        if self.http_status is not None:
            payload["http_status"] = self.http_status
        if self.operation_id:
            payload["operation_id"] = self.operation_id
        if self.details:
            payload["details"] = self.details
        return payload


def _extract_error_codes_and_details(
        exc: Exception) -> tuple[str | None, list[dict[str, Any]]]:
    """Extract Compute Engine error code(s) and structured details from an exception."""
    error_code: str | None = None
    details: list[dict[str, Any]] = []

    raw_errors = getattr(exc, "errors", None)
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, dict):
                code = err.get("code") or err.get("reason")
                if code and error_code is None:
                    error_code = str(code)
                details.append(err)
            else:
                code = getattr(err, "code", None)
                msg = getattr(err, "message", None)
                if code and error_code is None:
                    error_code = str(code)
                details.append({
                    "code": str(code or ""),
                    "message": str(msg or err)
                })

    reason = getattr(exc, "reason", None)
    if reason and error_code is None:
        error_code = str(reason)

    return error_code, details


def _classify_category(
    exc: Exception,
    upper_text: str,
    http_status: int | None,
) -> str:
    if any(marker in upper_text for marker in _STOCKOUT_MARKERS):
        return "stockout"
    if any(marker in upper_text for marker in _QUOTA_MARKERS):
        return "quota_exceeded"
    if any(marker in upper_text for marker in _LIMIT_MARKERS):
        return "reservation_limit_exceeded"
    if isinstance(exc, (TimeoutError, api_exceptions.DeadlineExceeded)):
        return "operation_timeout"
    if isinstance(
            exc,
        (api_exceptions.PermissionDenied,
         api_exceptions.Forbidden)) or (http_status == 403 or any(
             marker in upper_text for marker in _POLICY_OR_PERMISSION_MARKERS)):
        return "permission_or_policy_denied"
    if isinstance(exc, api_exceptions.NotFound) or http_status == 404:
        return "not_found"
    if isinstance(
            exc,
        (
            api_exceptions.Conflict,
            api_exceptions.AlreadyExists,
            api_exceptions.FailedPrecondition,
        ),
    ) or http_status in (409, 412) or any(
            marker in upper_text for marker in _CONFLICT_OR_IN_USE_MARKERS):
        return "conflict_or_in_use"
    if isinstance(
            exc,
        (
            api_exceptions.TooManyRequests,
            api_exceptions.ServiceUnavailable,
            api_exceptions.InternalServerError,
        ),
    ) or http_status in (429, 500, 502, 503, 504):
        return "transient_api_error"
    return "api_error"


def classify_api_error(
    exc: Exception,
    *,
    action_type: str,
    zone: str,
    reservation_name: str,
    operation_id: str | None = None,
    operation_error_code: str | None = None,
    operation_error_message: str | None = None,
) -> ReservationApiError:
    """Wrap and classify a Compute Engine API or LRO exception into ReservationApiError."""
    if isinstance(exc, ReservationApiError):
        return exc

    extracted_code, details = _extract_error_codes_and_details(exc)
    gcp_error_code = operation_error_code or extracted_code

    http_status: int | None = None
    raw_code = getattr(exc, "code", None)
    if isinstance(raw_code, int):
        http_status = raw_code
    elif hasattr(exc, "response") and getattr(exc.response, "status_code",
                                              None):
        http_status = int(exc.response.status_code)

    message = operation_error_message or getattr(exc, "message",
                                                 None) or str(exc)
    combined_text = " ".join(part for part in (
        str(gcp_error_code or ""),
        str(message),
        " ".join(str(d) for d in details),
    ) if part).upper()

    category = _classify_category(exc, combined_text, http_status)

    return ReservationApiError(
        message=str(message),
        category=category,
        action_type=action_type,
        zone=zone,
        reservation_name=reservation_name,
        gcp_error_code=gcp_error_code,
        http_status=http_status,
        operation_id=operation_id,
        details=details,
        cause=exc,
    )
