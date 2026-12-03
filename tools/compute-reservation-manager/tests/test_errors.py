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
"""Unit tests for Compute Engine Reservations API error classification."""

from __future__ import annotations

import pytest
from google.api_core import exceptions as api_exceptions

from reservation_manager.errors import ReservationApiError, classify_api_error


def test_classify_zone_stockout_from_lro_error_code() -> None:
    err = classify_api_error(
        RuntimeError(
            "The zone 'projects/p/zones/us-central1-a' does not have enough resources"
        ),
        action_type="CREATE",
        zone="us-central1-a",
        reservation_name="auto-res-n2-standard-4-111111111111",
        operation_id="operation-123",
        operation_error_code="ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
        operation_error_message="Zone us-central1-a stockout for n2-standard-4",
    )
    assert isinstance(err, ReservationApiError)
    assert err.category == "stockout"
    assert err.gcp_error_code == "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS"
    assert err.operation_id == "operation-123"
    serialized = err.to_dict()
    assert serialized["category"] == "stockout"
    assert serialized["zone"] == "us-central1-a"


def test_classify_quota_exceeded() -> None:
    exc = api_exceptions.Forbidden(
        "Quota 'N2_CPUS' exceeded. Limit: 100.0 in region us-central1.",
        errors=[{
            "code": "QUOTA_EXCEEDED",
            "message": "Quota N2_CPUS exceeded"
        }],
    )
    err = classify_api_error(
        exc,
        action_type="RESIZE_UP",
        zone="us-central1-a",
        reservation_name="auto-res-n2-standard-4-111111111111",
    )
    assert err.category == "quota_exceeded"
    assert err.gcp_error_code == "QUOTA_EXCEEDED"
    assert err.http_status == 403


def test_classify_org_policy_denied() -> None:
    exc = api_exceptions.PermissionDenied(
        "Constraint constraints/compute.sharedReservationsOwnerProjects violated"
    )
    err = classify_api_error(
        exc,
        action_type="CREATE",
        zone="us-central1-a",
        reservation_name="auto-res-n2-standard-4-111111111111",
    )
    assert err.category == "permission_or_policy_denied"
    assert err.http_status == 403


def test_classify_reservation_limit_exceeded() -> None:
    exc = api_exceptions.BadRequest(
        "Maximum shared reservation count exceeded for this VM shape.")
    err = classify_api_error(
        exc,
        action_type="CREATE",
        zone="us-central1-a",
        reservation_name="auto-res-n2-standard-4-111111111111",
    )
    assert err.category == "reservation_limit_exceeded"


@pytest.mark.parametrize(
    "exc,expected_category",
    [
        (api_exceptions.Conflict("Reservation already exists"),
         "conflict_or_in_use"),
        (
            api_exceptions.FailedPrecondition(
                "Cannot remove project while instances are consuming the reservation"
            ),
            "conflict_or_in_use",
        ),
        (api_exceptions.NotFound("Reservation not found"), "not_found"),
        (TimeoutError("LRO wait timed out"), "operation_timeout"),
        (api_exceptions.TooManyRequests("Rate limit exceeded"),
         "transient_api_error"),
        (api_exceptions.ServiceUnavailable("Backend unavailable"),
         "transient_api_error"),
        (RuntimeError("Unexpected unknown issue"), "api_error"),
    ],
)
def test_classify_other_error_categories(exc: Exception,
                                         expected_category: str) -> None:
    err = classify_api_error(
        exc,
        action_type="DELETE",
        zone="europe-west1-b",
        reservation_name="auto-res-e2-standard-2-abcdef123456",
    )
    assert err.category == expected_category
