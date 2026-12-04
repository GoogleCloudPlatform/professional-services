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

"""Unit tests for lazy config getters, input validators, PromQL helpers, and gcp_client."""

import os
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest

from google.oauth2.credentials import Credentials as UserCredentials

from chaos_agent.config import (
    DEFAULT_MODEL,
    NON_REGIONAL_LOCATIONS,
    get_default_location,
    get_fit_api_version,
    get_http_timeout,
    get_local_timezone,
    get_max_duration_seconds,
    get_model,
    get_recovery_poll_interval_seconds,
    get_recovery_timeout_seconds,
    get_stop_timeout_seconds,
    is_production_allowed,
)
from chaos_agent.gcp_client import (
    _credentials_need_quota_project,
    build_sdk_client,
    is_service_disabled_error,
    is_transient_error,
    is_unimplemented_error,
    override_client_providers,
    parse_gcp_error,
    validate_googleapis_url,
)
from chaos_agent.promql import (
    metric_type_to_promql,
    metric_type_to_promql_variants,
    validate_promql_query,
)
from chaos_agent.validators import (
    MAX_GCP_IDENTIFIER_LEN,
    append_gcp_identifier_suffix,
    parse_duration_seconds,
    resolve_project_id,
    sanitize_gcp_identifier,
    validate_cron_schedule,
    validate_fault_percentage,
    validate_gcp_identifier,
    validate_http_abort_code,
    validate_http_delay,
    validate_location,
    validate_project_id,
    validate_service_account_email,
    validate_timezone,
)
from tests.fake_gcp import env_vars


class _FakeHttpResponse:
    """Minimal response double for testing parse_gcp_error without mock libraries."""

    def __init__(self, status_code: int, text: str = "", payload: Any = None) -> None:
        self.status_code = status_code
        self.text = text if text else ("" if payload is None else "json")
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class TestConfigGetters(unittest.TestCase):
    """Tests lazy validated environment variable getters and timezone resolution."""

    def test_model_and_fit_api_version_validation(self) -> None:
        with env_vars(CHAOS_MODEL=None, CHAOS_FIT_API_VERSION=None):
            self.assertEqual(get_model(), DEFAULT_MODEL)
            self.assertEqual(get_fit_api_version(), "v1alpha")
        with env_vars(CHAOS_MODEL="gemini-4-hydrogen", CHAOS_FIT_API_VERSION="v1beta1"):
            self.assertEqual(get_model(), "gemini-4-hydrogen")
            self.assertEqual(get_fit_api_version(), "v1beta1")
        for bad in ("v1/../evil", "alpha", "v1alpha-custom", "http://evil"):
            with env_vars(CHAOS_FIT_API_VERSION=bad):
                with self.assertRaises(ValueError):
                    get_fit_api_version()

    def test_bounded_int_float_and_bool_errors(self) -> None:
        with env_vars(CHAOS_STOP_TIMEOUT_SECONDS=None):
            self.assertEqual(get_stop_timeout_seconds(), 180)
        with env_vars(CHAOS_STOP_TIMEOUT_SECONDS="600"):
            self.assertEqual(get_stop_timeout_seconds(), 600)
        for bad in ("abc", "29", "1801"):
            with env_vars(CHAOS_STOP_TIMEOUT_SECONDS=bad):
                with self.assertRaises(ValueError):
                    get_stop_timeout_seconds()
        with env_vars(CHAOS_RECOVERY_TIMEOUT_SECONDS=None, CHAOS_RECOVERY_POLL_INTERVAL_SECONDS=None):
            self.assertEqual(get_recovery_timeout_seconds(), 300)
            self.assertEqual(get_recovery_poll_interval_seconds(), 20)
        for valid_timeout in ("0", "300", "1800"):
            with env_vars(CHAOS_RECOVERY_TIMEOUT_SECONDS=valid_timeout):
                self.assertEqual(get_recovery_timeout_seconds(), int(valid_timeout))
        for bad_timeout in ("abc", "-1", "1801"):
            with env_vars(CHAOS_RECOVERY_TIMEOUT_SECONDS=bad_timeout):
                with self.assertRaises(ValueError):
                    get_recovery_timeout_seconds()
        for valid_poll in ("1", "20", "300"):
            with env_vars(CHAOS_RECOVERY_POLL_INTERVAL_SECONDS=valid_poll):
                self.assertEqual(get_recovery_poll_interval_seconds(), int(valid_poll))
        for bad_poll in ("abc", "0", "-5", "301"):
            with env_vars(CHAOS_RECOVERY_POLL_INTERVAL_SECONDS=bad_poll):
                with self.assertRaises(ValueError):
                    get_recovery_poll_interval_seconds()
        for bad_float in ("nope", "nan", "inf", "0.5", "301"):
            with env_vars(CHAOS_HTTP_TIMEOUT_SECONDS=bad_float):
                with self.assertRaises(ValueError):
                    get_http_timeout()
        with env_vars(CHAOS_MAX_DURATION_SECONDS="59"):
            with self.assertRaises(ValueError):
                get_max_duration_seconds()
        with env_vars(CHAOS_ALLOW_PRODUCTION="maybe"):
            with self.assertRaises(ValueError):
                is_production_allowed()

    def test_cross_platform_local_timezone_resolution(self) -> None:
        with env_vars(CHAOS_TIMEZONE="Europe/London", TZ="America/New_York"):
            self.assertEqual(get_local_timezone(), "Europe/London")
        with env_vars(CHAOS_TIMEZONE="Invalid/Zone", TZ="America/New_York"):
            self.assertEqual(get_local_timezone(), "America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            fake_tz = os.path.join(tmp, "zoneinfo", "Asia", "Tokyo")
            os.makedirs(os.path.dirname(fake_tz), exist_ok=True)
            with open(fake_tz, "w", encoding="utf-8") as fh:
                fh.write("")
            link = os.path.join(tmp, "localtime")
            os.symlink(fake_tz, link)
            with env_vars(CHAOS_TIMEZONE=None, TZ=None, CHAOS_LOCALTIME_PATH=link):
                self.assertEqual(get_local_timezone(), "Asia/Tokyo")
        with env_vars(CHAOS_TIMEZONE=None, TZ=None, CHAOS_LOCALTIME_PATH="/nonexistent/localtime"):
            self.assertEqual(get_local_timezone(), "UTC")

    def test_default_location_decoupled_from_non_regional_vertex_locations(self) -> None:
        self.assertEqual(NON_REGIONAL_LOCATIONS, frozenset({"global", "us", "eu"}))
        with env_vars(CHAOS_DEFAULT_LOCATION=None, GOOGLE_CLOUD_LOCATION=None):
            self.assertEqual(get_default_location(), "us-central1")
        for non_reg in ("global", "us", "eu", "GLOBAL", "US", "EU"):
            with env_vars(CHAOS_DEFAULT_LOCATION=None, GOOGLE_CLOUD_LOCATION=non_reg):
                self.assertEqual(get_default_location(), "us-central1")
                for passed in ("", "global", "us", "eu", "GLOBAL"):
                    self.assertEqual(validate_location(passed), "us-central1")
                self.assertEqual(validate_location("global", allow_global=True), "global")
                self.assertEqual(validate_location("-", allow_wildcard=True), "-")
                self.assertEqual(validate_location("global", allow_wildcard=True), "us-central1")
        with env_vars(CHAOS_DEFAULT_LOCATION=None, GOOGLE_CLOUD_LOCATION="europe-west1"):
            self.assertEqual(get_default_location(), "europe-west1")
            self.assertEqual(validate_location("global"), "europe-west1")
        with env_vars(CHAOS_DEFAULT_LOCATION="europe-west4", GOOGLE_CLOUD_LOCATION="global"):
            self.assertEqual(get_default_location(), "europe-west4")
            self.assertEqual(validate_location(""), "europe-west4")
            self.assertEqual(validate_location("us"), "europe-west4")
        for bad_default in ("global", "us", "eu", "EU"):
            with env_vars(CHAOS_DEFAULT_LOCATION=bad_default, GOOGLE_CLOUD_LOCATION="us-central1"):
                with self.assertRaises(ValueError):
                    get_default_location()
                with self.assertRaises(ValueError):
                    validate_location("global")


class TestValidatorsAndPromql(unittest.TestCase):
    """Tests cron, SA email, project ID, FIT bounds, identifiers, and PromQL helpers."""

    def test_cron_schedule_validation(self) -> None:
        for valid in ("0 3 * * *", "*/15 1-5 1,15 JAN-JUN MON-FRI", "0-30/10 0 * * 0,6"):
            self.assertEqual(validate_cron_schedule(valid), valid)
        for invalid in (
            "foo bar baz qux quux",
            "99 99 99 99 99",
            "* * * *",
            "* * * * * *",
            "5-1 * * * *",
            "*/0 * * * *",
            "1,,2 * * * *",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject cron: {invalid}"):
                validate_cron_schedule(invalid)

    def test_service_account_and_domain_scoped_project_ids(self) -> None:
        self.assertEqual(
            validate_service_account_email("chaos-runner@example-project.iam.gserviceaccount.com"),
            "chaos-runner@example-project.iam.gserviceaccount.com",
        )
        self.assertEqual(
            validate_service_account_email("chaos-runner@my-proj.example.com.iam.gserviceaccount.com"),
            "chaos-runner@my-proj.example.com.iam.gserviceaccount.com",
        )
        for bad_sa in (
            "short@example-project.iam.gserviceaccount.com",
            f"{'a' * 31}@example-project.iam.gserviceaccount.com",
            "12345-compute@developer.gserviceaccount.com",
            "chaos-runner@bad..domain.iam.gserviceaccount.com",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject SA: {bad_sa}"):
                validate_service_account_email(bad_sa)

        self.assertEqual(validate_project_id("example-project"), "example-project")
        self.assertEqual(validate_project_id("example.com:my-project"), "example.com:my-project")
        with env_vars(GOOGLE_CLOUD_PROJECT="example.com:env-proj"):
            self.assertEqual(resolve_project_id("your-gcp-project-id"), "example.com:env-proj")
        for bad_proj in ("", "your-gcp-project-id", "BadUpper", "a..b", "a" * 64):
            with self.assertRaises(ValueError):
                validate_project_id(bad_proj)

    def test_fit_bounds_and_63_char_suffix_preservation(self) -> None:
        with env_vars(CHAOS_MAX_DURATION_SECONDS="3600", CHAOS_MAX_FAULT_PERCENTAGE="50"):
            self.assertEqual(parse_duration_seconds(60), 60)
            self.assertEqual(parse_duration_seconds("300s"), 300)
            for bad_dur in (59, "59s", 3601, 864001, True, "5m"):
                with self.assertRaises(ValueError):
                    parse_duration_seconds(bad_dur)  # type: ignore[arg-type]
            self.assertEqual(validate_fault_percentage(50), 50)
            for bad_pct in (0, 51, True):
                with self.assertRaises(ValueError):
                    validate_fault_percentage(bad_pct)  # type: ignore[arg-type]

        for code in (500, 503, 599):
            self.assertEqual(validate_http_abort_code(code), code)
        for bad_code in (499, 600, True):
            with self.assertRaises(ValueError):
                validate_http_abort_code(bad_code)  # type: ignore[arg-type]

        for delay in ("0.5s", "3.5s", "10s", "10.0s"):
            self.assertEqual(validate_http_delay(delay), delay)
        for bad_delay in ("0s", "0.0s", "10.1s", "-1s", "500ms"):
            with self.assertRaises(ValueError):
                validate_http_delay(bad_delay)

        self.assertEqual(validate_gcp_identifier("exp-01"), "exp-01")
        self.assertEqual(validate_gcp_identifier("1exp-01", allow_leading_digit=True), "1exp-01")
        with self.assertRaises(ValueError):
            validate_gcp_identifier("abc")
        with self.assertRaises(ValueError):
            validate_gcp_identifier("a" * 64)

        long_base = "tpl-" + "x" * 60
        s1 = append_gcp_identifier_suffix(long_base, "a1b2c3d4", prefix="tpl")
        s2 = append_gcp_identifier_suffix(long_base, "e5f60718", prefix="tpl")
        self.assertLessEqual(len(s1), MAX_GCP_IDENTIFIER_LEN)
        self.assertTrue(s1.endswith("-a1b2c3d4"))
        self.assertNotEqual(s1, s2)
        self.assertEqual(validate_location("global"), "us-central1")
        self.assertEqual(validate_timezone("UTC"), "UTC")
        self.assertEqual(sanitize_gcp_identifier("!!", prefix="exp"), "exp-01")

    def test_promql_gmp_distribution_and_utf8_quoting(self) -> None:
        self.assertEqual(
            metric_type_to_promql("loadbalancing.googleapis.com/https/request_count"),
            "loadbalancing_googleapis_com:https_request_count",
        )
        self.assertEqual(
            metric_type_to_promql("prometheus.googleapis.com/http_requests_total/counter"),
            "http_requests_total",
        )
        self.assertEqual(
            metric_type_to_promql("prometheus.googleapis.com/up_events/unknown:counter"),
            "up_events",
        )
        self.assertEqual(
            metric_type_to_promql("prometheus.googleapis.com/my-app.requests/counter"),
            '{"my-app.requests"}',
        )
        self.assertEqual(
            metric_type_to_promql("loadbalancing.googleapis.com/https/total_latencies", value_type="DISTRIBUTION"),
            "loadbalancing_googleapis_com:https_total_latencies_bucket",
        )
        variants = metric_type_to_promql_variants("prometheus.googleapis.com/http_duration_seconds/histogram")
        self.assertEqual(
            variants,
            {
                "bucket": "http_duration_seconds_bucket",
                "count": "http_duration_seconds_count",
                "sum": "http_duration_seconds_sum",
            },
        )
        self.assertEqual(
            validate_promql_query('sum(rate(http_requests_total{status=~"500|503"}[1m]))'),
            'sum(rate(http_requests_total{status=~"500|503"}[1m]))',
        )
        for bad_q in ("", "fetch cloudsql_database | metric", "up{env='prod'}", "up${1}", "up\ndown"):
            with self.assertRaises(ValueError):
                validate_promql_query(bad_q)


class TestGcpClientSafety(unittest.TestCase):
    """Tests SSRF URL allowlist, quota_project_id propagation, and structured error parsing."""

    def test_ssrf_allowlist_blocks_untrusted_urls(self) -> None:
        self.assertEqual(
            validate_googleapis_url("https://faulttesting.googleapis.com/v1alpha/projects/example-project"),
            "https://faulttesting.googleapis.com/v1alpha/projects/example-project",
        )
        for bad_url in (
            "https://evil.example.com/v1/projects/example-project",
            "https://googleapis.com.evil.example.com/v1/projects/example-project",
            "http://faulttesting.googleapis.com/v1alpha/projects/example-project",
            "https://user:pass@faulttesting.googleapis.com/v1alpha/projects/example-project",
            "https://faulttesting.googleapis.com/v1alpha/projects/../secret",
        ):
            with self.assertRaises(ValueError):
                validate_googleapis_url(bad_url)

    def test_quota_project_detection_and_propagation(self) -> None:
        bare_user = UserCredentials(token=None)
        scoped_user = UserCredentials(token=None, quota_project_id="example-project")
        non_user = SimpleNamespace(quota_project_id=None)
        self.assertTrue(_credentials_need_quota_project(bare_user))
        self.assertFalse(_credentials_need_quota_project(scoped_user))
        self.assertFalse(_credentials_need_quota_project(non_user))

        captured: list[tuple[type[Any], str | None]] = []

        class _DummyClient:
            pass

        def provider(cls: type[Any], qp: str | None) -> Any:
            captured.append((cls, qp))
            return _DummyClient()

        with override_client_providers(sdk_client_provider=provider):
            client = build_sdk_client(_DummyClient, quota_project_id=" example-project ")
        self.assertIsInstance(client, _DummyClient)
        self.assertEqual(captured, [(_DummyClient, "example-project")])

    def test_parse_gcp_error_and_predicates(self) -> None:
        disabled_resp = _FakeHttpResponse(
            403,
            payload={
                "error": {
                    "code": 403,
                    "status": "PERMISSION_DENIED",
                    "message": "App Hub API has not been used.",
                    "details": [{"reason": "SERVICE_DISABLED"}],
                }
            },
        )
        info = parse_gcp_error(disabled_resp)
        self.assertEqual(info.http_status, 403)
        self.assertEqual(info.status, "PERMISSION_DENIED")
        self.assertEqual(info.reasons, ("SERVICE_DISABLED",))
        self.assertIn("SERVICE_DISABLED", info.summary())
        self.assertTrue(is_service_disabled_error(disabled_resp))
        self.assertFalse(is_transient_error(disabled_resp))

        unavail_resp = _FakeHttpResponse(503, payload={"error": {"code": 503, "status": "UNAVAILABLE", "message": "Busy"}})
        self.assertTrue(is_transient_error(unavail_resp))
        unimpl_resp = _FakeHttpResponse(501, payload={"error": {"code": 501, "status": "UNIMPLEMENTED", "message": "No"}})
        self.assertTrue(is_unimplemented_error(unimpl_resp))
