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
"""Unit tests for docker-entrypoint.sh Cloud Run Job vs HTTP mode auto-detection."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parent.parent / "docker-entrypoint.sh"


def _make_stub_bin(tmp_path: Path) -> Path:
    """Create stub python and functions-framework binaries that echo their invocation."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("python", "functions-framework"):
        script = bin_dir / tool
        script.write_text(
            f'#!/bin/sh\nprintf "%s" "{tool}"\nfor arg in "$@"; do printf " %s" "$arg"; done\n',
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _run_entrypoint(
    tmp_path: Path,
    env_overrides: dict[str, str],
    extra_args: list[str] | None = None,
) -> str:
    bin_dir = _make_stub_bin(tmp_path)
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        **env_overrides,
    }
    cmd = ["sh", str(ENTRYPOINT), *(extra_args or [])]
    proc = subprocess.run(cmd,
                          env=env,
                          capture_output=True,
                          text=True,
                          check=True)
    return proc.stdout.strip()


def test_entrypoint_syntax_is_valid_posix_sh() -> None:
    proc = subprocess.run(["sh", "-n", str(ENTRYPOINT)],
                          capture_output=True,
                          text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "env_vars,extra_args,expected_cmd",
    [
        # Local default (no PORT, no K_SERVICE, no CLOUD_RUN_JOB) -> CLI/Job mode
        ({}, ["--pretty"], "python main.py --pretty"),
        # Cloud Run Job signal -> CLI/Job mode
        ({
            "CLOUD_RUN_JOB": "compute-reservation-manager"
        }, [], "python main.py"),
        # CLOUD_RUN_JOB takes precedence even if PORT is somehow set
        (
            {
                "CLOUD_RUN_JOB": "compute-reservation-manager",
                "PORT": "8080"
            },
            [],
            "python main.py",
        ),
        # PORT set locally -> HTTP server mode on custom port
        (
            {
                "PORT": "9090"
            },
            [],
            "functions-framework --source=main.py --target=sync_reservations "
            "--host=0.0.0.0 --port=9090",
        ),
        # Cloud Run Service / Function (K_SERVICE + PORT) -> HTTP server mode
        (
            {
                "K_SERVICE": "compute-reservation-manager",
                "PORT": "8080"
            },
            [],
            "functions-framework --source=main.py --target=sync_reservations "
            "--host=0.0.0.0 --port=8080",
        ),
        # K_SERVICE set without explicit PORT -> HTTP server mode defaulting to 8080
        (
            {
                "K_SERVICE": "compute-reservation-manager"
            },
            [],
            "functions-framework --source=main.py --target=sync_reservations "
            "--host=0.0.0.0 --port=8080",
        ),
    ],
)
def test_entrypoint_mode_detection(
    tmp_path: Path,
    env_vars: dict[str, str],
    extra_args: list[str],
    expected_cmd: str,
) -> None:
    actual = _run_entrypoint(tmp_path, env_vars, extra_args)
    assert actual == expected_cmd
