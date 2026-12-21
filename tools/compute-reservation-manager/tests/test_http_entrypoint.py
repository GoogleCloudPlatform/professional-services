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
"""Unit tests for the Cloud Run Function HTTP entrypoint (src/main.py)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import flask
import pytest

import main as app_main
from reservation_manager.config import CONFIG_ENV_VAR
from reservation_manager.models import SyncReport


def _make_report(*, has_error: bool = False) -> SyncReport:
    return SyncReport(
        dry_run=True,
        cai_parent="organizations/999",
        central_project_id="central-res-project",
        central_project_number="100",
        instances_scanned=10,
        instances_eligible=10,
        skipped_instances={},
        errors=[{
            "category": "stockout",
            "message": "stockout"
        }] if has_error else [],
    )


def test_http_post_with_override_returns_200(
        monkeypatch: pytest.MonkeyPatch) -> None:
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

    app = flask.Flask(__name__)
    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({
                "dry_run": False,
                "reconcile_mode": "grow_only",
                "max_scale_down_percent": 15.0,
            }),
            content_type="application/json",
    ):
        resp = app_main.handle_sync_request(flask.request, service=mock_service)

    assert resp.status_code == 200
    body = json.loads(resp.get_data(as_text=True))
    assert body["status"] == "ok"
    passed_cfg = mock_service.run.call_args.args[0]
    assert passed_cfg.dry_run is False
    assert passed_cfg.reconcile_mode == "grow_only"
    assert passed_cfg.max_scale_down_percent == 15.0


def test_http_returns_400_on_invalid_reconcile_mode_override(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )
    app = flask.Flask(__name__)
    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({"reconcile_mode": "invalid_mode"}),
            content_type="application/json",
    ):
        resp = app_main.handle_sync_request(flask.request)
    assert resp.status_code == 400


def test_http_returns_500_when_report_has_errors(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )
    mock_service = MagicMock()
    mock_service.run.return_value = _make_report(has_error=True)

    app = flask.Flask(__name__)
    with app.test_request_context("/", method="GET"):
        resp = app_main.handle_sync_request(flask.request, service=mock_service)

    assert resp.status_code == 500
    body = json.loads(resp.get_data(as_text=True))
    assert body["status"] == "error"
    assert body["errors"][0]["category"] == "stockout"


def test_http_returns_400_on_missing_config(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    app = flask.Flask(__name__)
    with app.test_request_context("/", method="POST"):
        resp = app_main.handle_sync_request(flask.request)
    assert resp.status_code == 400


def test_http_returns_400_on_malformed_json_body(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )
    app = flask.Flask(__name__)
    with app.test_request_context("/", method="POST", data="{bad"):
        resp = app_main.handle_sync_request(flask.request)
    assert resp.status_code == 400


def test_http_returns_500_on_fatal_api_error_with_json_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from reservation_manager.errors import ReservationApiError

    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )
    mock_service = MagicMock()
    mock_service.run.side_effect = ReservationApiError(
        "Permission denied listing reservations",
        category="permission_or_policy_denied",
        action_type="LIST_RESERVATIONS",
        zone="all",
        reservation_name="",
        http_status=403,
    )

    app = flask.Flask(__name__)
    with app.test_request_context("/", method="POST"):
        resp = app_main.handle_sync_request(flask.request, service=mock_service)

    assert resp.status_code == 500
    body = json.loads(resp.get_data(as_text=True))
    assert body["error"]["category"] == "permission_or_policy_denied"

    captured = capsys.readouterr()
    err_logs = [
        json.loads(line) for line in captured.err.splitlines() if line.strip()
    ]
    assert any(e.get("event") == "fatal_api_error" for e in err_logs)


def test_http_post_with_gke_override_and_validation(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )

    mock_service = MagicMock()
    mock_service.run.return_value = _make_report(has_error=False)

    app = flask.Flask(__name__)
    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({
                "gke": {
                    "project_include": [r"^gke-prod-"],
                    "excluded_machine_types": ["c3-*"],
                }
            }),
            content_type="application/json",
    ):
        resp = app_main.handle_sync_request(flask.request, service=mock_service)

    assert resp.status_code == 200
    passed_cfg = mock_service.run.call_args.args[0]
    assert passed_cfg.gke.enabled is True
    assert passed_cfg.gke.project_include == (r"^gke-prod-",)
    assert passed_cfg.gke.excluded_machine_types == frozenset({"c3-*"})

    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({"gke": {
                "unknown_key": True
            }}),
            content_type="application/json",
    ):
        bad_resp = app_main.handle_sync_request(flask.request,
                                                service=mock_service)
    assert bad_resp.status_code == 400


def test_http_post_with_extra_capacity_override_and_validation(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        CONFIG_ENV_VAR,
        json.dumps({
            "cai_parent": "organizations/999",
            "central_project_id": "central-res-project",
        }),
    )

    mock_service = MagicMock()
    mock_service.run.return_value = _make_report(has_error=False)

    app = flask.Flask(__name__)
    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({
                "extra_capacity": {
                    "^n2-": {
                        "percent": 5.0,
                        "maximum_extra": 5,
                        "minimum_extra": 1,
                        "rounding": "ceil",
                    }
                }
            }),
            content_type="application/json",
    ):
        resp = app_main.handle_sync_request(flask.request, service=mock_service)

    assert resp.status_code == 200
    passed_cfg = mock_service.run.call_args.args[0]
    assert len(passed_cfg.extra_capacity) == 1
    pattern, rule = passed_cfg.extra_capacity[0]
    assert pattern == "^n2-"
    assert rule.percent == 5.0
    assert rule.minimum_extra == 1
    assert rule.maximum_extra == 5
    assert rule.rounding == "ceil"

    with app.test_request_context(
            "/",
            method="POST",
            data=json.dumps({
                "extra_capacity": {
                    "^n2-": {
                        "minimum_extra": 10,
                        "maximum_extra": 2,
                    }
                }
            }),
            content_type="application/json",
    ):
        bad_resp = app_main.handle_sync_request(flask.request,
                                                service=mock_service)
    assert bad_resp.status_code == 400
