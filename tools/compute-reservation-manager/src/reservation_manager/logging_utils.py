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
"""Structured JSON logging configuration outputting exclusively to stderr."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

_LEVEL_TO_SEVERITY: dict[int, str] = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}

_RESERVED_CONTEXT_KEYS = frozenset(
    {"timestamp", "severity", "logger", "message", "exception"})


class JsonStderrFormatter(logging.Formatter):
    """Formats log records as single-line Cloud Logging-compatible JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp":
                datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "severity":
                _LEVEL_TO_SEVERITY.get(record.levelno, "DEFAULT"),
            "logger":
                record.name,
            "message":
                record.getMessage(),
        }

        event = getattr(record, "event", None)
        if event is not None:
            payload["event"] = str(event)

        context = getattr(record, "context", None)
        if isinstance(context, dict):
            for key, value in context.items():
                if key in _RESERVED_CONTEXT_KEYS:
                    payload[f"ctx_{key}"] = value
                else:
                    payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload,
                          default=str,
                          separators=(",", ":"),
                          sort_keys=False)


def configure_logging(level: str = "INFO",
                      stream: TextIO | None = None) -> None:
    """Configure root logger to emit structured JSON exclusively to stderr.

    Args:
        level: Log level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        stream: Optional stream override (defaults to sys.stderr).
    """
    target_stream = stream if stream is not None else sys.stderr
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    handler = logging.StreamHandler(target_stream)
    handler.setFormatter(JsonStderrFormatter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(numeric_level)
    root_logger.addHandler(handler)


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    /,
    *,
    exc_info: Any = None,
    **context: Any,
) -> None:
    """Emit a structured JSON log event with uniform metadata."""
    logger.log(
        level,
        message,
        exc_info=exc_info,
        extra={
            "event": event,
            "context": context
        },
    )
