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
"""CLI entrypoint for local execution and Cloud Run Jobs."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence

from reservation_manager.config import CONFIG_ENV_VAR, Config, ConfigError
from reservation_manager.errors import ReservationApiError
from reservation_manager.logging_utils import configure_logging, log_event
from reservation_manager.service import ReservationSyncService

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="compute-reservation-manager",
        description=
        ("Reconcile Compute Engine reservations in a central project against running VM "
         f"usage from Cloud Asset Inventory. Reads JSON config from {CONFIG_ENV_VAR} "
         "or --config-file."),
    )
    parser.add_argument(
        "--config-file",
        default=None,
        help=f"Path to JSON config file (overrides {CONFIG_ENV_VAR} env var).",
    )
    dry_run_group = parser.add_mutually_exclusive_group()
    dry_run_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=None,
        help="Force dry-run mode (plan only, no API mutations).",
    )
    dry_run_group.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Execute live Compute Engine reservation mutations.",
    )
    parser.add_argument(
        "--reconcile-mode",
        dest="reconcile_mode",
        default=None,
        choices=["grow_and_shrink", "grow_only"],
        help=
        ("Reconciliation mode: 'grow_only' (only create/scale up/add sharing) "
         "or 'grow_and_shrink' (full bidirectional reconciliation)."),
    )
    parser.add_argument(
        "--force-scale-down",
        dest="force_scale_down",
        action="store_true",
        default=None,
        help="Bypass the percentage scale-down safety guard for this run.",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help=
        "Override logging severity threshold (JSON output always goes to stderr).",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print the final JSON SyncReport written to stdout.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    service: ReservationSyncService | None = None,
) -> int:
    """Run reservation synchronization in CLI / Cloud Run Job mode.

    Exit codes:
        0: Synchronization completed with no API errors.
        1: Synchronization encountered one or more API / runtime errors.
        2: Invalid or missing configuration.
    """
    configure_logging("INFO")
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        config = Config.from_file(
            args.config_file) if args.config_file else Config.from_env()
        overrides = {
            "dry_run": args.dry_run,
            "reconcile_mode": args.reconcile_mode,
            "force_scale_down": args.force_scale_down,
            "log_level": args.log_level,
        }
        config = config.with_overrides(overrides)
    except ConfigError as exc:
        log_event(
            logger,
            logging.ERROR,
            "config_error",
            f"Configuration error: {exc}",
        )
        return 2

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
        return 1
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "unhandled_error",
            f"Unhandled error during reservation sync: {exc}",
            exc_info=exc,
        )
        return 1

    indent = 2 if args.pretty else None
    sys.stdout.write(json.dumps(report.to_dict(), indent=indent) + "\n")
    sys.stdout.flush()
    return 1 if report.has_errors else 0
