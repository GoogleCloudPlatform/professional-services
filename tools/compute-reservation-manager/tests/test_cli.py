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
"""Unit tests for the local / Cloud Run Job CLI entrypoint."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reservation_manager.cli import main as cli_main
from reservation_manager.config import CONFIG_ENV_VAR
from reservation_manager.models import SyncReport


def _make_report(*, has_error: bool = False) -> SyncReport:
    return SyncReport(
        dry_run=True,
        cai_parent="organizations/999",
        central_project_id="central-res-project",
        central_project_number="100",
        instances_scanned=5,
        instances_eligible=5,
        skipped_instances={},
        errors=[{
            "category": "stockout",
            "message": "stockout"
        }] if has_error else [],
    )


def test_cli_reads_env_json_outputs_report_to_stdout_and_logs_json_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
            "dry_run": True,
        }),
    )

    mock_service = MagicMock()
    mock_service.run.return_value = _make_report(has_error=False)

    code = cli_main(
        ["--no-dry-run", "--reconcile-mode", "grow_only", "--force-scale-down"],
        service=mock_service,
    )
    assert code == 0

    passed_cfg = mock_service.run.call_args.args[0]
    assert passed_cfg.dry_run is False
    assert passed_cfg.reconcile_mode == "grow_only"
    assert passed_cfg.force_scale_down is True

    captured = capsys.readouterr()
    report_json = json.loads(captured.out)
    assert report_json["status"] == "ok"
    for line in captured.err.splitlines():
        if line.strip():
            json.loads(line)  # Every stderr line must be valid JSON


def test_cli_reads_config_file_and_returns_1_on_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(
        json.dumps({
            "cai_parent": "projects/my-proj",
            "central_project_id": "central-res-project",
        }),
        encoding="utf-8",
    )

    mock_service = MagicMock()
    mock_service.run.return_value = _make_report(has_error=True)

    code = cli_main(["--config-file", str(cfg_file)], service=mock_service)
    assert code == 1
    report_json = json.loads(capsys.readouterr().out)
    assert report_json["status"] == "error"


def test_cli_returns_2_and_logs_json_to_stderr_on_missing_config(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    code = cli_main([])
    assert code == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [
        json.loads(line) for line in captured.err.splitlines() if line.strip()
    ]
    assert len(err_lines) == 1
    assert err_lines[0]["severity"] == "ERROR"
    assert err_lines[0]["event"] == "config_error"
