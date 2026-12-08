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
"""Unit tests ensuring all logging writes well-defined single-line JSON exclusively to stderr."""

from __future__ import annotations

import io
import json
import logging

import pytest

from reservation_manager.logging_utils import configure_logging, log_event


def test_configure_logging_outputs_json_to_stderr_only(
    capsys: pytest.CaptureFixture[str],) -> None:
    configure_logging("DEBUG")
    test_logger = logging.getLogger("reservation_manager.test_stderr")

    log_event(
        test_logger,
        logging.WARNING,
        "scale_down_blocked_by_guard",
        "Blocked scale-down",
        reservation_name="auto-res-n2-standard-4-abc123def456",
        drop_percent=25.0,
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1

    payload = json.loads(lines[0])
    assert payload["severity"] == "WARNING"
    assert payload["logger"] == "reservation_manager.test_stderr"
    assert payload["event"] == "scale_down_blocked_by_guard"
    assert payload["message"] == "Blocked scale-down"
    assert payload["reservation_name"] == "auto-res-n2-standard-4-abc123def456"
    assert payload["drop_percent"] == 25.0
    assert "timestamp" in payload


def test_exception_and_reserved_context_keys_formatted_as_json() -> None:
    buf = io.StringIO()
    configure_logging("INFO", stream=buf)
    test_logger = logging.getLogger("reservation_manager.test_exc")

    try:
        raise ValueError("stockout happened")
    except ValueError as err:
        log_event(
            test_logger,
            logging.ERROR,
            "reservation_api_error",
            "API failure",
            exc_info=err,
            message="inner_context_message",
            zone="us-central1-a",
        )

    lines = buf.getvalue().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["severity"] == "ERROR"
    assert payload["message"] == "API failure"
    assert payload["ctx_message"] == "inner_context_message"
    assert payload["zone"] == "us-central1-a"
    assert "ValueError: stockout happened" in payload["exception"]
