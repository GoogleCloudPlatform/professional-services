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
"""Cloud Run Function (HTTP) and local / Cloud Run Job entrypoint."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

import flask
import functions_framework

from reservation_manager.cli import main as run_cli
from reservation_manager.config import Config, ConfigError
from reservation_manager.errors import ReservationApiError
from reservation_manager.logging_utils import configure_logging, log_event
from reservation_manager.service import ReservationSyncService

logger = logging.getLogger(__name__)


def _json_response(payload: dict[str, Any], status_code: int) -> flask.Response:
    return flask.Response(
        response=json.dumps(payload),
        status=status_code,
        mimetype="application/json",
    )


def handle_sync_request(
    request: flask.Request,
    *,
    service: ReservationSyncService | None = None,
) -> flask.Response:
    """Handle HTTP trigger requests with optional JSON override payload."""
    configure_logging("INFO")

    try:
        config = Config.from_env()
    except ConfigError as exc:
        log_event(
            logger,
            logging.ERROR,
            "config_error",
            f"Configuration error: {exc}",
        )
        return _json_response({"status": "error", "error": str(exc)}, 400)

    if request.method == "POST":
        raw_body = request.get_data(as_text=True) or ""
        if raw_body.strip():
            try:
                overrides = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                log_event(
                    logger,
                    logging.ERROR,
                    "invalid_request_json",
                    f"Request body is not valid JSON: {exc}",
                )
                return _json_response(
                    {
                        "status": "error",
                        "error": f"Invalid JSON request body: {exc}"
                    },
                    400,
                )
            try:
                config = config.with_overrides(overrides)
            except ConfigError as exc:
                log_event(
                    logger,
                    logging.ERROR,
                    "config_override_error",
                    f"Invalid request override: {exc}",
                )
                return _json_response({
                    "status": "error",
                    "error": str(exc)
                }, 400)

    configure_logging(config.log_level)

    runner = service or ReservationSyncService()
    try:
        report = runner.run(config)
    except ReservationApiError as api_err:
        log_event(
            logger,
            logging.ERROR,
            "fatal_api_error",
            f"Fatal Compute Engine API error ({api_err.category}): {api_err.message}",
            **api_err.to_dict(),
        )
        return _json_response({
            "status": "error",
            "error": api_err.to_dict()
        }, 500)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "unhandled_error",
            f"Unhandled error during reservation sync: {exc}",
            exc_info=exc,
        )
        return _json_response({"status": "error", "error": str(exc)}, 500)

    status_code = 500 if report.has_errors else 200
    return _json_response(report.to_dict(), status_code)


@functions_framework.http
def sync_reservations(request: flask.Request) -> flask.Response:
    """Cloud Run Function HTTP entrypoint."""
    return handle_sync_request(request)


if __name__ == "__main__":
    sys.exit(run_cli())
