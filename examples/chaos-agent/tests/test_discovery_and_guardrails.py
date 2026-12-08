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

"""Tests for App Hub discovery/guardrails, Cloud Asset pagination, metrics, and clock tools."""

from types import SimpleNamespace

from google.api_core.exceptions import PermissionDenied

from chaos_agent.gcp_client import GcpApiError
from chaos_agent.tools.apphub_tools import (
    check_apphub_protection,
    get_app_topology,
    list_apphub_applications,
)
from chaos_agent.tools.asset_tools import get_resource_details
from chaos_agent.tools.monitoring_tools import get_available_metrics, get_current_time
from tests.fake_gcp import FakeGcpTestCase, env_vars, make_apphub_item, make_asset, resp


class TestAppHubDiscoveryAndProtection(FakeGcpTestCase):
    """Tests App Hub listing, topology extraction, and fail-closed production guards."""

    def test_list_applications_and_get_topology(self) -> None:
        self.gcp.apphub_sdk_apps["projects/example-project/locations/-"] = [
            make_apphub_item(
                "projects/example-project/locations/us-central1/applications/checkout",
                "Checkout\nService",
                description="Core\tcheckout",
                uid="uid-1",
                env="STAGING",
                crit="HIGH",
            ),
            make_apphub_item(
                "projects/example-project/locations/global/applications/edge",
                "Edge",
                uid="uid-2",
                env="PRODUCTION",
                crit="MISSION_CRITICAL",
            ),
        ]
        listed = list_apphub_applications("example-project")
        self.assertEqual(listed["status"], "success")
        self.assertEqual(listed["count"], 2)
        self.assertEqual(listed["applications"][0]["location"], "us-central1")
        self.assertEqual(listed["applications"][0]["display_name"], "Checkout Service")
        self.assertEqual(listed["applications"][1]["environment"], "PRODUCTION")
        self.assertEqual(self.gcp.sdk_calls[0][:2], ("AppHub.list_applications", "example-project"))

        parent = "projects/example-project/locations/us-central1/applications/checkout"
        self.gcp.apphub_sdk_services[parent] = [
            make_apphub_item(
                f"{parent}/services/db",
                "Orders DB",
                env="STAGING",
                crit="HIGH",
                ref_attr="service_reference",
                uri="//sqladmin.googleapis.com/projects/example-project/instances/orders-db",
            )
        ]
        self.gcp.apphub_sdk_workloads[parent] = [
            make_apphub_item(
                f"{parent}/workloads/web",
                "Web MIG",
                ref_attr="workload_reference",
                uri="//compute.googleapis.com/projects/example-project/regions/us-central1/instanceGroupManagers/web-mig",
            )
        ]
        topo = get_app_topology("example-project", "us-central1", f"{parent}")
        self.assertEqual(topo["status"], "success")
        self.assertEqual(topo["application_id"], "checkout")
        self.assertEqual(len(topo["services"]), 1)
        self.assertEqual(len(topo["workloads"]), 1)
        self.assertIn("orders-db", topo["services"][0]["service_reference_uri"])

        self.gcp.apphub_sdk_error = PermissionDenied("App Hub denied")
        err = list_apphub_applications("example-project")
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["count"], 0)

    def test_check_protection_host_attachment_numeric_project_and_override(self) -> None:
        self.gcp.apphub_attachments["service-project"] = "host-project"
        app_name = "projects/host-project/locations/global/applications/payments"
        self.gcp.apphub_rest_apps["projects/host-project/locations/-/applications"] = [
            {"name": app_name, "attributes": {"environment": {"type": "PRODUCTION"}}}
        ]
        self.gcp.apphub_rest_children[f"{app_name}/services"] = [
            {
                "name": f"{app_name}/services/sql-1",
                "serviceReference": {"uri": "//sqladmin.googleapis.com/projects/123456789/instances/orders-db"},
                "serviceProperties": {"gcpProject": "projects/service-project"},
                "attributes": {"criticality": {"type": "MISSION_CRITICAL"}},
            }
        ]
        target = "//sqladmin.googleapis.com/projects/service-project/instances/orders-db"
        reason = check_apphub_protection("service-project", target)
        self.assertIsNotNone(reason)
        self.assertIn("MISSION_CRITICAL", reason or "")

        numeric_target = "//sqladmin.googleapis.com/projects/123456789/instances/orders-db"
        self.assertIsNotNone(check_apphub_protection("service-project", numeric_target))

        with env_vars(CHAOS_ALLOW_PRODUCTION="true"):
            self.assertIsNone(check_apphub_protection("service-project", target))

    def test_check_protection_fail_closed_unreachable_pagination_and_disabled(self) -> None:
        target = "//sqladmin.googleapis.com/projects/example-project/instances/orders-db"

        self.gcp.apphub_disabled_projects.add("example-project")
        self.assertIsNone(check_apphub_protection("example-project", target))
        self.gcp.apphub_disabled_projects.clear()

        self.gcp.queue_response(
            "GET",
            ":lookupServiceProjectAttachment",
            resp(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Forbidden"}}),
        )
        with self.assertRaises(GcpApiError) as ctx:
            check_apphub_protection("example-project", target)
        self.assertEqual(ctx.exception.error_code, "APPHUB_HOST_LOOKUP_ERROR")

        self.gcp.apphub_unreachable = ["locations/europe-west4"]
        with self.assertRaises(GcpApiError) as ctx:
            check_apphub_protection("example-project", target)
        self.assertEqual(ctx.exception.error_code, "APPHUB_UNREACHABLE")
        self.gcp.apphub_unreachable = []

        app_name = "projects/example-project/locations/global/applications/app-2"
        self.gcp.apphub_page_size = 1
        self.gcp.apphub_rest_apps["projects/example-project/locations/-/applications"] = [
            {"name": "projects/example-project/locations/global/applications/app-1", "attributes": {}},
            {"name": app_name, "attributes": {"environment": {"type": "PRODUCTION"}}},
        ]
        self.gcp.apphub_rest_children[f"{app_name}/services"] = [
            {"serviceReference": {"uri": target}, "attributes": {}}
        ]
        self.assertEqual(check_apphub_protection("example-project", target), "environment=PRODUCTION")

        with env_vars(CHAOS_MAX_APPHUB_PAGES="1"):
            with self.assertRaises(GcpApiError) as ctx:
                check_apphub_protection("example-project", target)
            self.assertEqual(ctx.exception.error_code, "APPHUB_PAGINATION_TRUNCATED")


class TestAssetInventoryDiscovery(FakeGcpTestCase):
    """Tests Cloud Asset Inventory pagination fidelity, Shared VPC preservation, and Cloud SQL HA."""

    def test_mid_page_pagination_never_drops_items_and_skips_empty_pages(self) -> None:
        self.gcp.asset_raw_pages = [
            SimpleNamespace(results=[], next_page_token="1"),
            SimpleNamespace(
                results=[
                    make_asset("//compute.googleapis.com/projects/example-project/zones/us-central1-a/instances/vm-1", "compute.googleapis.com/Instance", display_name="vm-1"),
                    make_asset("//compute.googleapis.com/projects/example-project/zones/us-central1-a/instances/vm-2", "compute.googleapis.com/Instance", display_name="vm-2"),
                ],
                next_page_token="2",
            ),
            SimpleNamespace(
                results=[
                    make_asset("//compute.googleapis.com/projects/example-project/zones/us-central1-a/instances/vm-3", "compute.googleapis.com/Instance", display_name="vm-3"),
                ],
                next_page_token="",
            ),
        ]
        page1 = get_resource_details("example-project", max_results=2)
        self.assertEqual(page1["status"], "success")
        self.assertEqual([r["display_name"] for r in page1["resources"]], ["vm-1", "vm-2"])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_page_token"], "2")

        page2 = get_resource_details("example-project", max_results=2, page_token=page1["next_page_token"])
        self.assertEqual(page2["status"], "success")
        self.assertEqual([r["display_name"] for r in page2["resources"]], ["vm-3"])
        self.assertFalse(page2["has_more"])
        self.assertEqual(page2["next_page_token"], "")
        self.assertEqual(self.gcp.sdk_calls[0][:2], ("Asset.search_all_resources", "example-project"))

    def test_shared_vpc_numeric_project_and_cloudsql_enrichment(self) -> None:
        self.gcp.cloudsql_instances["projects/example-project/instances/orders-ha"] = {
            "settings": {"availabilityType": "REGIONAL"}
        }
        self.gcp.asset_resources = [
            make_asset(
                "//compute.googleapis.com/projects/987654321/regions/us-central1/subnetworks/shared-sub",
                "compute.googleapis.com/Subnetwork",
                project="projects/987654321",
                display_name="shared-sub",
            ),
            make_asset(
                "//cloudsql.googleapis.com/projects/example-project/instances/orders-ha",
                "sqladmin.googleapis.com/Instance",
                project="projects/example-project",
                display_name="orders-ha",
            ),
        ]
        res = get_resource_details("example-project", query="sqladmin.googleapis.com")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["resources"][0]["project"], "projects/987654321")
        self.assertEqual(res["resources"][1]["availability_type"], "REGIONAL")
        self.assertEqual(self.gcp.sdk_calls[0][2].query, "cloudsql.googleapis.com")


class TestMonitoringAndClockTools(FakeGcpTestCase):
    """Tests Cloud Monitoring pagination, dual LB/GMP HTTP matching, fallback, and clock output."""

    def test_metrics_pagination_http_dual_domain_fallback_and_distribution(self) -> None:
        self.gcp.metric_page_size = 1
        self.gcp.metric_descriptors = [
            {
                "type": "loadbalancing.googleapis.com/https/request_count",
                "metricKind": "DELTA",
                "valueType": "INT64",
                "labels": [{"key": "response_code_class"}],
                "description": "Count of HTTP requests including 5xx server errors.",
            },
            {
                "type": "prometheus.googleapis.com/http_server_duration_seconds/histogram",
                "metricKind": "CUMULATIVE",
                "valueType": "DISTRIBUTION",
                "labels": [{"key": "status"}],
                "description": "HTTP server request duration histogram.",
            },
        ]

        http_res = get_available_metrics("example-project", query="http")
        self.assertEqual(http_res["status"], "success")
        self.assertEqual(http_res["count"], 2)
        types_found = {m["metric_type"] for m in http_res["metrics"]}
        self.assertIn("loadbalancing.googleapis.com/https/request_count", types_found)
        self.assertIn("prometheus.googleapis.com/http_server_duration_seconds/histogram", types_found)

        hist = next(m for m in http_res["metrics"] if m["value_type"] == "DISTRIBUTION")
        self.assertEqual(
            hist["promql_distribution_metrics"],
            {
                "bucket": "http_server_duration_seconds_bucket",
                "count": "http_server_duration_seconds_count",
                "sum": "http_server_duration_seconds_sum",
            },
        )

        # Description-only match ("5xx" is absent from metric.type, triggering full scan fallback)
        err_res = get_available_metrics("example-project", query="5xx")
        self.assertEqual(err_res["status"], "success")
        self.assertEqual(err_res["count"], 1)
        self.assertEqual(err_res["metrics"][0]["metric_type"], "loadbalancing.googleapis.com/https/request_count")

    def test_metrics_single_clause_filters_deduplication_and_or_rejection(self) -> None:
        self.gcp.metric_descriptors = [
            {
                "type": "cloudsql.googleapis.com/database/cpu/utilization",
                "metricKind": "GAUGE",
                "valueType": "DOUBLE",
                "labels": [],
                "description": "Cloud SQL CPU utilization.",
            },
            {
                "type": "loadbalancing.googleapis.com/https/request_count",
                "metricKind": "DELTA",
                "valueType": "INT64",
                "labels": [{"key": "response_code_class"}],
                "description": "HTTP requests count.",
            },
            {
                "type": "compute.googleapis.com/instance/cpu/utilization",
                "metricKind": "GAUGE",
                "valueType": "DOUBLE",
                "labels": [],
                "description": "Compute instance CPU utilization.",
            },
            {
                "type": "prometheus.googleapis.com/http_server_requests_total/counter",
                "metricKind": "CUMULATIVE",
                "valueType": "DOUBLE",
                "labels": [{"key": "status"}],
                "description": "Prometheus HTTP requests counter.",
            },
            {
                "type": "custom.googleapis.com/service/error_rate",
                "metricKind": "GAUGE",
                "valueType": "DOUBLE",
                "labels": [],
                "description": "Service error rate percentage.",
            },
            {
                "type": "custom.googleapis.com/service/rate_limit_errors",
                "metricKind": "DELTA",
                "valueType": "INT64",
                "labels": [],
                "description": "Rate-limited error count.",
            },
            {
                "type": "custom.googleapis.com/service/error_only",
                "metricKind": "GAUGE",
                "valueType": "DOUBLE",
                "labels": [],
                "description": "Tracks failure rate of downstream calls.",
            },
            {
                "type": "custom.googleapis.com/service/fallback_only",
                "metricKind": "GAUGE",
                "valueType": "DOUBLE",
                "labels": [],
                "description": "Tracks checkout saturation anomalies.",
            },
        ]

        # Confirm fake Cloud Monitoring enforces real GCP grammar by rejecting OR across metric.type
        bad_resp = self._session.get(
            "https://monitoring.googleapis.com/v3/projects/example-project/metricDescriptors",
            params={"filter": 'metric.type = starts_with("a") OR metric.type = starts_with("b")'},
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(bad_resp.json()["error"]["status"], "INVALID_ARGUMENT")
        self.assertIn("Within the 'metric' prefix, OR can only be used", bad_resp.json()["error"]["message"])

        # 1. Empty query -> single-clause starts_with filters for default prefixes, no OR
        self.gcp.requests.clear()
        empty_res = get_available_metrics("example-project", query="")
        self.assertEqual(empty_res["status"], "success")
        empty_types = [m["metric_type"] for m in empty_res["metrics"]]
        self.assertEqual(len(empty_types), len(set(empty_types)))
        self.assertEqual(
            set(empty_types),
            {
                "cloudsql.googleapis.com/database/cpu/utilization",
                "loadbalancing.googleapis.com/https/request_count",
                "compute.googleapis.com/instance/cpu/utilization",
            },
        )
        empty_filters = [r.params.get("filter", "") for r in self.gcp.requests if r.host == "monitoring.googleapis.com"]
        self.assertEqual(
            empty_filters,
            [
                'metric.type = starts_with("cloudsql.googleapis.com/")',
                'metric.type = starts_with("loadbalancing.googleapis.com/")',
                'metric.type = starts_with("compute.googleapis.com/")',
            ],
        )
        self.assertTrue(all(" OR " not in f for f in empty_filters))

        # 2. Dual-domain query ("http requests") -> separate LB & Prometheus starts_with filters, no OR
        self.gcp.requests.clear()
        http_req_res = get_available_metrics("example-project", query="http requests")
        self.assertEqual(http_req_res["status"], "success")
        http_req_types = [m["metric_type"] for m in http_req_res["metrics"]]
        self.assertEqual(len(http_req_types), len(set(http_req_types)))
        self.assertEqual(
            set(http_req_types),
            {
                "loadbalancing.googleapis.com/https/request_count",
                "prometheus.googleapis.com/http_server_requests_total/counter",
            },
        )
        http_filters = [r.params.get("filter", "") for r in self.gcp.requests if r.host == "monitoring.googleapis.com"]
        self.assertEqual(
            http_filters,
            [
                'metric.type = starts_with("loadbalancing.googleapis.com/")',
                'metric.type = starts_with("prometheus.googleapis.com/")',
            ],
        )
        self.assertTrue(all(" OR " not in f for f in http_filters))

        # 3. Multi-substring query ("error rate") -> separate has_substring filters, deduplicated results
        self.gcp.requests.clear()
        err_rate_res = get_available_metrics("example-project", query="error rate")
        self.assertEqual(err_rate_res["status"], "success")
        err_rate_types = [m["metric_type"] for m in err_rate_res["metrics"]]
        self.assertEqual(len(err_rate_types), len(set(err_rate_types)))
        self.assertEqual(
            set(err_rate_types),
            {
                "custom.googleapis.com/service/error_rate",
                "custom.googleapis.com/service/rate_limit_errors",
                "custom.googleapis.com/service/error_only",
            },
        )
        err_filters = [r.params.get("filter", "") for r in self.gcp.requests if r.host == "monitoring.googleapis.com"]
        self.assertEqual(
            err_filters,
            [
                'metric.type = has_substring("error")',
                'metric.type = has_substring("rate")',
            ],
        )
        self.assertTrue(all(" OR " not in f for f in err_filters))

        # 4. Multi-token description-only query falls back to unfiltered scan after single-clause probes
        self.gcp.requests.clear()
        fb_res = get_available_metrics("example-project", query="checkout saturation")
        self.assertEqual(fb_res["status"], "success")
        self.assertEqual([m["metric_type"] for m in fb_res["metrics"]], ["custom.googleapis.com/service/fallback_only"])
        fb_filters = [r.params.get("filter", "") for r in self.gcp.requests if r.host == "monitoring.googleapis.com"]
        self.assertEqual(
            fb_filters,
            [
                'metric.type = has_substring("checkout")',
                'metric.type = has_substring("saturation")',
                "",
            ],
        )

    def test_get_current_time_contract(self) -> None:
        with env_vars(CHAOS_TIMEZONE="Europe/London"):
            now = get_current_time()
        self.assertEqual(now["status"], "success")
        self.assertEqual(now["local_timezone"], "Europe/London")
        self.assertTrue(now["utc_time"].endswith("UTC"))
        self.assertRegex(now["local_time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
