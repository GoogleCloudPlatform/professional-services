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

"""Tests for FIT templates/experiments/rollback, Cloud Workflows deployment, and static YAML audit."""

import base64
import json
import math
import re
from typing import Any

from google.auth.exceptions import RefreshError
import requests
import yaml

from chaos_agent.agent import SYSTEM_INSTRUCTION
from chaos_agent.gcp_client import override_client_providers
from chaos_agent.tools.fit_client import (
    FitApiError,
    ensure_experiment_template,
    get_experiment_fault_type,
    lookup_experiment_fault_type,
    lookup_forwarding_rule_backend,
    stop_and_delete_experiment,
)
from chaos_agent.tools.fit_tools import (
    NON_REVERSIBLE_NOTE_CLOUDSQL,
    create_fault_injection_test,
    get_fit_capabilities,
    list_fit_experiments,
    rollback_fit_experiment,
)
from chaos_agent.tools.workflow_tools import (
    MAX_RECOVERY_ATTEMPTS,
    MAX_WORKFLOW_POLLS,
    deploy_safety_workflow,
    load_safety_watchdog_yaml,
)
from tests.fake_gcp import FakeGcpTestCase, env_vars, resp

_SA = "chaos-runner@example-project.iam.gserviceaccount.com"
_SQL_TARGET = "//sqladmin.googleapis.com/projects/example-project/instances/orders-db"
_LB_TARGET = "//compute.googleapis.com/projects/example-project/global/forwardingRules/web-fr"


class TestFitClientAndTools(FakeGcpTestCase):
    """Tests FIT discovery, template upsert, backend lookup, creation guards, list, and rollback."""

    def test_get_fit_capabilities_live_and_fallback(self) -> None:
        fallback = get_fit_capabilities()
        self.assertEqual(fallback["status"], "success")
        self.assertIn("Fallback", fallback["source"])

        self.gcp.queue_response(
            "GET",
            "/$discovery/rest",
            resp(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Forbidden"}}),
        )
        fallback_403 = get_fit_capabilities()
        self.assertEqual(fallback_403["status"], "success")
        self.assertIn("Fallback", fallback_403["source"])

        self.gcp.fit_discovery = {
            "schemas": {
                "Action": {"properties": {"cloudSqlFailover": {"$ref": "Sql"}, "gceFailCompute": {"$ref": "Gce"}}},
                "Sql": {"description": "SQL failover action"},
                "Gce": {"description": "GCE action"},
            }
        }
        live = get_fit_capabilities()
        self.assertEqual(live["source"], "Google Cloud FIT Discovery Document")
        by_type = {a["type"]: a for a in live["supported_faults"]}
        self.assertTrue(by_type["cloudSqlFailover"]["supported"])
        self.assertFalse(by_type["gceFailCompute"]["supported"])

    def test_ensure_experiment_template_patch_errors_empty_body_and_63_char_hash(self) -> None:
        tpl_id = "tpl-" + "a" * 59
        tpl_name = f"projects/example-project/locations/us-central1/experimentTemplates/{tpl_id}"
        self.gcp.fit_templates[tpl_name] = {"name": tpl_name, "duration": "120s", "action": {"cloudSqlFailover": {"instance": "projects/example-project/instances/old"}}}
        desired = {"duration": "300s", "action": {"cloudSqlFailover": {"instance": "projects/example-project/instances/orders-db"}}}

        for status in (403, 500):
            self.gcp.queue_response("PATCH", f"/experimentTemplates/{tpl_id}", resp(status, {"error": {"code": status, "message": "Denied"}}))
            with self.assertRaises(FitApiError) as ctx:
                ensure_experiment_template(self._session, "example-project", "us-central1", tpl_id, desired)
            self.assertEqual(ctx.exception.http_status, status)
        self.assertEqual(len(self.gcp.fit_templates), 1)

        self.gcp.patch_returns_empty = True
        updated = ensure_experiment_template(self._session, "example-project", "us-central1", tpl_id, desired)
        self.assertEqual(updated["template_id"], tpl_id)
        patch_reqs = [r for r in self.gcp.requests if r.method == "PATCH"]
        self.assertEqual(patch_reqs[-1].params.get("updateMask"), "display_name,description,duration,action")

        self.gcp.patch_ignores_update = True
        desired2 = {"duration": "600s", "action": desired["action"]}
        hashed = ensure_experiment_template(self._session, "example-project", "us-central1", tpl_id, desired2)
        self.assertNotEqual(hashed["template_id"], tpl_id)
        self.assertLessEqual(len(hashed["template_id"]), 63)

    def test_lookup_forwarding_rule_backend_404_vs_errors_and_happy_path(self) -> None:
        self.assertIsNone(lookup_forwarding_rule_backend(self._session, "example-project", _LB_TARGET))
        for code in (403, 500):
            self.gcp.queue_response("GET", "/forwardingRules/web-fr", resp(code, {"error": {"code": code, "message": "Err"}}))
            with self.assertRaises(FitApiError) as ctx:
                lookup_forwarding_rule_backend(self._session, "example-project", _LB_TARGET)
            self.assertEqual(ctx.exception.error_code, "COMPUTE_LOOKUP_ERROR")

        self.gcp.compute_resources["projects/example-project/global/forwardingRules/web-fr"] = {
            "target": "https://compute.googleapis.com/compute/v1/projects/example-project/global/targetHttpProxies/web-proxy"
        }
        self.gcp.compute_resources["projects/example-project/global/targetHttpProxies/web-proxy"] = {
            "urlMap": "https://compute.googleapis.com/compute/v1/projects/example-project/global/urlMaps/web-map"
        }
        self.gcp.compute_resources["projects/example-project/global/urlMaps/web-map"] = {
            "defaultRouteAction": {
                "weightedBackendServices": [
                    {"backendService": "https://compute.googleapis.com/compute/v1/projects/example-project/global/backendServices/web-bs"}
                ]
            }
        }
        self.assertEqual(
            lookup_forwarding_rule_backend(self._session, "example-project", _LB_TARGET),
            "projects/example-project/global/backendServices/web-bs",
        )

    def test_create_fault_injection_test_guards_l7_lb_and_409_rename(self) -> None:
        self.gcp.cloudsql_instances["projects/example-project/instances/orders-db"] = {"settings": {"availabilityType": "ZONAL"}}
        zonal = create_fault_injection_test("example-project", "us-central1", "sql-fail", _SQL_TARGET, "cloudSqlFailover")
        self.assertEqual(zonal["status"], "error")
        self.assertEqual(zonal["error_code"], "NON_HA_CLOUDSQL_INSTANCE")

        self.gcp.cloudsql_instances["projects/example-project/instances/orders-db"] = {"settings": {"availabilityType": "REGIONAL"}}
        app_name = "projects/example-project/locations/global/applications/prod-app"
        self.gcp.apphub_rest_apps["projects/example-project/locations/-/applications"] = [
            {"name": app_name, "attributes": {"environment": {"type": "PRODUCTION"}}}
        ]
        self.gcp.apphub_rest_children[f"{app_name}/services"] = [{"serviceReference": {"uri": _SQL_TARGET}}]
        blocked = create_fault_injection_test("example-project", "us-central1", "sql-fail", _SQL_TARGET, "cloudSqlFailover")
        self.assertEqual(blocked["error_code"], "PRODUCTION_TARGET_BLOCKED")
        self.gcp.apphub_rest_apps.clear()

        self.gcp.seed_experiment("example-project", "us-central1", "sql-fail", "PREPARED")
        renamed = create_fault_injection_test("example-project", "us-central1", "sql-fail", _SQL_TARGET, "cloudSqlFailover")
        self.assertEqual(renamed["status"], "success")
        self.assertTrue(renamed["experiment_name"].startswith("sql-fail-"))
        self.assertEqual(renamed["fault_type"], "cloudSqlFailover")
        self.assertFalse(renamed["reversible"])
        self.assertEqual(renamed["reversibility_note"], NON_REVERSIBLE_NOTE_CLOUDSQL)

        bad_abort = create_fault_injection_test("example-project", "us-central1", "lb-test", _LB_TARGET, "l7LbHttpFault_abort", abort_status_code=404)
        self.assertEqual(bad_abort["status"], "error")
        bad_delay = create_fault_injection_test("example-project", "us-central1", "lb-test", _LB_TARGET, "l7LbHttpFault_delay", delay_duration="11s")
        self.assertEqual(bad_delay["status"], "error")

        ok_delay = create_fault_injection_test("example-project", "us-central1", "lb-delay", _LB_TARGET, "l7LbHttpFault_delay", fault_percentage=10, delay_duration="2.5s")
        self.assertEqual(ok_delay["status"], "success")
        self.assertEqual(ok_delay["fault_type"], "l7LbHttpFault")
        self.assertTrue(ok_delay["reversible"])
        self.assertIn("automatically reverts", ok_delay["reversibility_note"])
        self.assertIn("2 to 3 minutes", ok_delay["reversibility_note"])
        self.assertNotIn("warnings", ok_delay)

        short_lb = create_fault_injection_test("example-project", "us-central1", "lb-short", _LB_TARGET, "l7LbHttpFault_abort", duration="120s")
        self.assertEqual(short_lb["status"], "success")
        self.assertEqual(len(short_lb.get("warnings", [])), 1)
        self.assertIn("Envoy/xDS", short_lb["warnings"][0])
        self.assertIn("300s", short_lb["warnings"][0])

        short_sql = create_fault_injection_test("example-project", "us-central1", "sql-short", _SQL_TARGET, "cloudSqlFailover", duration="60s")
        self.assertEqual(short_sql["status"], "success")
        self.assertNotIn("warnings", short_sql)

        ok_abort = create_fault_injection_test("example-project", "us-central1", "lb-abort", _LB_TARGET, "l7LbHttpFault_abort", duration="180s", fault_percentage=5, abort_status_code=503)
        self.assertEqual(ok_abort["status"], "success")
        self.assertEqual(ok_abort["fault_type"], "l7LbHttpFault")
        self.assertTrue(ok_abort["reversible"])
        self.assertNotIn("warnings", ok_abort)
        gce_res = create_fault_injection_test("example-project", "us-central1", "gce-test", "//compute.googleapis.com/projects/example-project/zones/us-central1-a/instances/vm-1", "gceFailCompute")
        self.assertEqual(gce_res["error_code"], "UNSUPPORTED_FAULT_TYPE")
        gke_res = create_fault_injection_test("example-project", "us-central1", "gke-test", "//container.googleapis.com/projects/example-project/locations/us-central1/clusters/prod-gke", "gkeFailCompute")
        self.assertEqual(gke_res["error_code"], "UNSUPPORTED_FAULT_TYPE")
        for illegal_state in ("RUNNING", "FAILED"):
            with self.assertRaises(ValueError):
                self.gcp.seed_experiment("example-project", "us-central1", "bad-state", illegal_state)

    def test_list_and_rollback_experiments_retry_and_renamed_discovery(self) -> None:
        self.gcp.seed_experiment("example-project", "us-central1", "exp-done", "COMPLETED")
        self.gcp.seed_experiment("example-project", "us-central1", "exp-run", "INJECTED")
        listed = list_fit_experiments("example-project", "us-central1", ongoing_only=True)
        self.assertEqual(listed["status"], "success")
        self.assertEqual(listed["count"], 1)
        list_req = next(r for r in self.gcp.requests if r.method == "GET" and r.path.endswith("/experiments"))
        self.assertEqual(list_req.params.get("pageSize"), "1000")
        self.assertEqual(list_req.params.get("filter"), 'state!="COMPLETED"')

        self.gcp.fit_unreachable = ["locations/us-east1"]
        unreach = list_fit_experiments("example-project", "-", ongoing_only=False)
        self.assertEqual(unreach["error_code"], "FIT_UNREACHABLE")
        self.gcp.fit_unreachable = []

        self.gcp.fit_stop_polls_before_completed = 2
        exp_run_body = {"name": "projects/example-project/locations/us-central1/experiments/exp-run", "state": "INJECTED"}
        self.gcp.queue_response("GET", "/experiments/exp-run", resp(200, exp_run_body))
        self.gcp.queue_response("GET", "/experiments/exp-run", resp(200, exp_run_body))
        self.gcp.queue_response("GET", "/experiments/exp-run", resp(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "Retry"}}))
        rb = rollback_fit_experiment("example-project", "us-central1", "exp-run")
        self.assertEqual(rb["status"], "success")
        self.assertTrue(rb["stop_issued"])
        self.assertEqual(rb["initial_state"], "INJECTED")
        self.assertTrue(rb["deleted"])
        del_req = next(r for r in self.gcp.requests if r.method == "DELETE")
        self.assertEqual(del_req.params.get("force"), "true")

        self.gcp.seed_experiment("example-project", "us-central1", "exp-base-a1b2c3", "INJECTING", fault_type="l7LbHttpFault")
        rb2 = rollback_fit_experiment("example-project", "us-central1", "exp-base")
        self.assertEqual(rb2["status"], "success")
        self.assertEqual(rb2["experiment_name"], "exp-base-a1b2c3")
        self.assertTrue(rb2["stop_issued"])
        self.assertTrue(rb2["reversible"])

        def _expired_session() -> Any:
            raise RefreshError("Reauthentication is needed.")

        with override_client_providers(session_provider=_expired_session):
            auth_err = list_fit_experiments("example-project", "us-central1", ongoing_only=True)
        self.assertEqual(auth_err["status"], "error")
        self.assertIn("Reauthentication", auth_err["message"])

    def test_rollback_truthfulness_for_lb_cloudsql_completed_and_absent(self) -> None:
        self.gcp.seed_experiment("example-project", "us-central1", "exp-lb-act", "INJECTED", fault_type="l7LbHttpFault")
        self.assertEqual(get_experiment_fault_type(self._session, "example-project", "us-central1", "exp-lb-act"), "l7LbHttpFault")
        lb_rb = rollback_fit_experiment("example-project", "us-central1", "exp-lb-act")
        self.assertEqual((lb_rb["status"], lb_rb["stop_issued"], lb_rb["initial_state"], lb_rb["deleted"], lb_rb["fault_type"], lb_rb["reversible"]), ("success", True, "INJECTED", True, "l7LbHttpFault", True))
        self.assertIn("rolled back active L7 LB", lb_rb["message"])
        self.assertIn("2 to 3 minutes", lb_rb["message"])

        # Unstarted PREPARED and PREPARING experiments report disarmed/cancelled before injection
        for st in ("PREPARING", "PREPARED"):
            eid_lb = f"exp-lb-{st.lower()}"
            self.gcp.seed_experiment("example-project", "us-central1", eid_lb, st, fault_type="l7LbHttpFault")
            rb_unstarted_lb = rollback_fit_experiment("example-project", "us-central1", eid_lb)
            self.assertEqual((rb_unstarted_lb["status"], rb_unstarted_lb["stop_issued"], rb_unstarted_lb["initial_state"]), ("success", True, st))
            self.assertIn("unstarted", rb_unstarted_lb["message"].lower())
            self.assertIn(f"before fault injection (initial state: '{st}') and deleted.", rb_unstarted_lb["message"])
            self.assertNotIn("and deleted before fault injection", rb_unstarted_lb["message"])
            self.assertNotIn("rolled back active L7 LB", rb_unstarted_lb["message"])

        self.gcp.seed_experiment("example-project", "us-central1", "exp-sql-prep", "PREPARED", fault_type="cloudSqlFailover")
        rb_unstarted_sql = rollback_fit_experiment("example-project", "us-central1", "exp-sql-prep")
        self.assertEqual(
            rb_unstarted_sql["message"],
            "Disarmed/cancelled unstarted Cloud SQL failover FIT experiment 'exp-sql-prep' "
            "before fault injection (initial state: 'PREPARED') and deleted.",
        )

        self.gcp.seed_experiment("example-project", "us-central1", "exp-unk-prep", "PREPARING")
        rb_unstarted_unk = rollback_fit_experiment("example-project", "us-central1", "exp-unk-prep")
        self.assertEqual(
            rb_unstarted_unk["message"],
            "Disarmed/cancelled unstarted FIT experiment 'exp-unk-prep' "
            "before fault injection (initial state: 'PREPARING') and deleted.",
        )

        self.gcp.seed_experiment("example-project", "us-central1", "exp-sql-act", "INJECTED", fault_type="cloudSqlFailover")
        sql_rb = rollback_fit_experiment("example-project", "us-central1", "exp-sql-act")
        self.assertEqual((sql_rb["status"], sql_rb["stop_issued"], sql_rb["initial_state"], sql_rb["deleted"], sql_rb["fault_type"], sql_rb["reversible"]), ("success", True, "INJECTED", True, "cloudSqlFailover", False))
        self.assertIn("does NOT fail Cloud SQL primary back", sql_rb["message"])
        self.assertIn("manual failback required", sql_rb["message"])
        self.assertNotIn("rolled back", sql_rb["message"].lower())

        self.gcp.seed_experiment("example-project", "us-central1", "exp-sql-done", "COMPLETED", fault_type="cloudSqlFailover")
        self.gcp.requests.clear()
        done_keep = rollback_fit_experiment("example-project", "us-central1", "exp-sql-done", delete_after_stop=False)
        self.assertEqual((done_keep["stop_issued"], done_keep["initial_state"], done_keep["deleted"]), (False, "COMPLETED", False))
        self.assertIn("already COMPLETED", done_keep["message"])
        self.assertIn("was not deleted", done_keep["message"])
        self.assertNotIn("rolled back", done_keep["message"].lower())
        self.assertFalse(any(r.path.endswith(":stop") for r in self.gcp.requests))

        done_del = rollback_fit_experiment("example-project", "us-central1", "exp-sql-done", delete_after_stop=True)
        self.assertEqual((done_del["stop_issued"], done_del["initial_state"], done_del["deleted"]), (False, "COMPLETED", True))
        self.assertIn("was deleted", done_del["message"])
        self.assertNotIn("rolled back", done_del["message"].lower())

        self.gcp.seed_experiment("example-project", "us-central1", "exp-race", "INJECTED", fault_type="l7LbHttpFault")
        self.gcp.queue_response("POST", "/experiments/exp-race:stop", resp(400, {"error": {"code": 400, "message": "Already completed"}}))
        self.gcp.fit_experiments["projects/example-project/locations/us-central1/experiments/exp-race"]["state"] = "COMPLETED"
        self.gcp.queue_response("GET", "/experiments/exp-race", resp(200, {"name": "projects/example-project/locations/us-central1/experiments/exp-race", "state": "INJECTED"}))
        race_res = stop_and_delete_experiment(self._session, "example-project", "us-central1", "exp-race", delete_when_completed=False)
        self.assertEqual(race_res, {"status": "already_completed", "initial_state": "INJECTED", "stop_issued": False, "deleted": False, "stop_rejected_400": True})

        absent_raw = stop_and_delete_experiment(self._session, "example-project", "us-central1", "exp-missing")
        self.assertEqual(absent_raw, {"status": "already_absent", "initial_state": "", "stop_issued": False, "deleted": False, "stop_rejected_400": False})
        absent_rb = rollback_fit_experiment("example-project", "us-central1", "exp-missing")
        self.assertEqual(absent_rb["error_code"], "EXPERIMENT_NOT_FOUND")
        self.assertNotIn("rolled back", absent_rb["message"].lower())

    def test_rollback_reverting_400_race_absent_and_unknown_messages(self) -> None:
        self.gcp.seed_experiment("example-project", "us-central1", "exp-rev", "REVERTING", fault_type="l7LbHttpFault")
        rev_name = "projects/example-project/locations/us-central1/experiments/exp-rev"
        self.gcp.fit_stop_countdown[rev_name] = 3
        self.gcp.requests.clear()
        rev_rb = rollback_fit_experiment("example-project", "us-central1", "exp-rev", delete_after_stop=False)
        self.assertEqual((rev_rb["status"], rev_rb["stop_issued"], rev_rb["stop_rejected_400"], rev_rb["initial_state"], rev_rb["deleted"]), ("success", False, False, "REVERTING", False))
        self.assertIn("already REVERTING; :stop was skipped", rev_rb["message"])
        self.assertFalse(any(r.path.endswith(":stop") for r in self.gcp.requests))

        # 400 race into COMPLETED and into REVERTING via rollback_fit_experiment
        self.gcp.seed_experiment("example-project", "us-central1", "exp-r400", "COMPLETED", fault_type="l7LbHttpFault")
        r400_name = "projects/example-project/locations/us-central1/experiments/exp-r400"
        self.gcp.queue_response("GET", "/experiments/exp-r400", resp(200, {"name": r400_name, "state": "INJECTED"}))
        self.gcp.queue_response("GET", "/experiments/exp-r400", resp(200, {"name": r400_name, "state": "INJECTED"}))
        self.gcp.queue_response("POST", "/experiments/exp-r400:stop", resp(400, {"error": {"code": 400, "message": "Already reverting"}}))
        self.gcp.queue_response("GET", "/experiments/exp-r400", resp(200, {"name": r400_name, "state": "REVERTING"}))
        r400_rb = rollback_fit_experiment("example-project", "us-central1", "exp-r400", delete_after_stop=False)
        self.assertEqual((r400_rb["stop_issued"], r400_rb["stop_rejected_400"]), (False, True))
        self.assertIn(":stop returned HTTP 400 (experiment was already REVERTING or COMPLETED)", r400_rb["message"])
        self.assertNotIn(":stop was skipped", r400_rb["message"])

        # 400 race followed by 404 on recheck
        self.gcp.queue_response("GET", "/experiments/exp-r404", resp(200, {"name": "projects/example-project/locations/us-central1/experiments/exp-r404", "state": "INJECTED"}))
        self.gcp.queue_response("GET", "/experiments/exp-r404", resp(200, {"name": "projects/example-project/locations/us-central1/experiments/exp-r404", "state": "INJECTED"}))
        self.gcp.queue_response("POST", "/experiments/exp-r404:stop", resp(400, {"error": {"code": 400, "message": "Gone"}}))
        r404_rb = rollback_fit_experiment("example-project", "us-central1", "exp-r404")
        self.assertEqual((r404_rb["final_state"], r404_rb["stop_issued"], r404_rb["stop_rejected_400"]), ("ABSENT", False, True))
        self.assertIn("HTTP 400 before recheck returned 404", r404_rb["message"])

        # 404 on DELETE after active :stop succeeded + unknown fault_type without em-dashes
        self.gcp.seed_experiment("example-project", "us-central1", "exp-del404", "INJECTED")
        self.gcp.queue_response("DELETE", "/experiments/exp-del404", resp(404, {}))
        del404_rb = rollback_fit_experiment("example-project", "us-central1", "exp-del404", delete_after_stop=True)
        self.assertEqual((del404_rb["final_state"], del404_rb["stop_issued"], del404_rb["deleted"]), ("ABSENT", True, False))
        self.assertIn("subsequently absent/404; not deleted", del404_rb["message"])
        self.assertIn("fault type unknown: verify target health manually", del404_rb["message"])
        self.assertNotIn("\u2014", del404_rb["message"])

        # 404 directly on POST :stop
        self.gcp.queue_response("GET", "/experiments/exp-stop404", resp(200, {"name": "projects/example-project/locations/us-central1/experiments/exp-stop404", "state": "INJECTED"}))
        self.gcp.queue_response("GET", "/experiments/exp-stop404", resp(200, {"name": "projects/example-project/locations/us-central1/experiments/exp-stop404", "state": "INJECTED"}))
        stop404_rb = rollback_fit_experiment("example-project", "us-central1", "exp-stop404")
        self.assertEqual((stop404_rb["final_state"], stop404_rb["stop_issued"]), ("ABSENT", False))
        self.assertIn(":stop returned HTTP 404", stop404_rb["message"])

        # Verify no Unicode em-dash in cloudSqlFailover stop message
        self.gcp.seed_experiment("example-project", "us-central1", "exp-sql-nodash", "INJECTED", fault_type="cloudSqlFailover")
        sql_msg = rollback_fit_experiment("example-project", "us-central1", "exp-sql-nodash")["message"]
        self.assertNotIn("\u2014", sql_msg)

    def test_lookup_experiment_fault_type_pinning_errors_and_fake_non_regional_reject(self) -> None:
        # Live FIT v1alpha returns inline effectiveAction; resolves even when template is deleted (404)
        # or uses a project number instead of project ID, without calling GET /experimentTemplates/.
        exp_eff = "projects/example-project/locations/us-central1/experiments/exp-eff-deleted-tpl"
        self.gcp.fit_experiments[exp_eff] = {
            "name": exp_eff,
            "state": "PREPARED",
            "experimentTemplate": "projects/example-project/locations/us-central1/experimentTemplates/tpl-deleted",
            "effectiveAction": {"l7LbHttpFault": {"forwardingRule": "projects/example-project/global/forwardingRules/web-fr"}},
        }
        exp_eff_projnum = "projects/example-project/locations/us-central1/experiments/exp-eff-projnum"
        self.gcp.fit_experiments[exp_eff_projnum] = {
            "name": exp_eff_projnum,
            "state": "PREPARED",
            "experimentTemplate": "projects/123456789012/locations/us-central1/experimentTemplates/tpl-sql",
            "effectiveAction": {"cloudSqlFailover": {"instance": "projects/example-project/instances/orders-db"}},
        }
        self.gcp.requests.clear()
        self.assertEqual(
            lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-eff-deleted-tpl"),
            ("l7LbHttpFault", None),
        )
        self.assertEqual(
            lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-eff-projnum"),
            ("cloudSqlFailover", None),
        )
        self.assertFalse(any("/experimentTemplates/" in r.path for r in self.gcp.requests))

        # Populated unknown effectiveAction fails closed without falling back to action or template GET
        tpl_lb = "projects/example-project/locations/us-central1/experimentTemplates/tpl-mutated-lb"
        self.gcp.fit_templates[tpl_lb] = {"name": tpl_lb, "action": {"l7LbHttpFault": {}}}
        exp_eff_unk = "projects/example-project/locations/us-central1/experiments/exp-eff-unknown"
        self.gcp.fit_experiments[exp_eff_unk] = {
            "name": exp_eff_unk,
            "state": "PREPARED",
            "experimentTemplate": tpl_lb,
            "action": {"l7LbHttpFault": {}},
            "effectiveAction": {"gceFailCompute": {}},
        }
        self.gcp.requests.clear()
        self.assertEqual(
            lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-eff-unknown"),
            ("", None),
        )
        self.assertFalse(any("/experimentTemplates/" in r.path for r in self.gcp.requests))

        # Empty effectiveAction dict still falls back to experimentTemplate
        exp_eff_empty = "projects/example-project/locations/us-central1/experiments/exp-eff-empty"
        self.gcp.fit_experiments[exp_eff_empty] = {
            "name": exp_eff_empty,
            "state": "PREPARED",
            "experimentTemplate": tpl_lb,
            "effectiveAction": {},
        }
        self.assertEqual(
            lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-eff-empty"),
            ("l7LbHttpFault", None),
        )

        # Legacy inline "action" fallback
        exp_inline = "projects/example-project/locations/us-central1/experiments/exp-inline"
        self.gcp.fit_experiments[exp_inline] = {"name": exp_inline, "state": "PREPARED", "action": {"l7LbHttpFault": {}}}
        self.assertEqual(lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-inline"), ("l7LbHttpFault", None))

        # Template GET fallback when neither effectiveAction nor action is inline
        tpl_fb = "projects/example-project/locations/us-central1/experimentTemplates/tpl-fallback-sql"
        self.gcp.fit_templates[tpl_fb] = {"name": tpl_fb, "action": {"cloudSqlFailover": {}}}
        self.gcp.seed_experiment("example-project", "us-central1", "exp-tpl-fb", "PREPARED", template_path=tpl_fb)
        self.assertEqual(lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-tpl-fb"), ("cloudSqlFailover", None))

        self.gcp.queue_response("GET", "/experiments/exp-nonjson", resp(200, text_body="not-json"))
        self.assertEqual(lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-nonjson"), ("", None))

        bad_tpl_refs = (
            "projects/other-project/locations/us-central1/experimentTemplates/tpl-evil",
            "projects/example-project/locations/europe-west1/experimentTemplates/tpl-evil",
            "projects/example-project/locations/us-central1/experimentTemplates/tpl-evil/sub:act",
            "projects/example-project/locations/us-central1/experimentTemplates/%2e%2e/secret",
            "projects/example-project/locations/us-central1//experimentTemplates/tpl-evil",
            "https://faulttesting.googleapis.com/foo/experimentTemplates/tpl-evil",
            "https://evil.googleapis.com/v1alpha/projects/example-project/locations/us-central1/experimentTemplates/tpl-evil",
            "prefix/projects/example-project/locations/us-central1/experimentTemplates/tpl-evil",
        )
        self.gcp.requests.clear()
        for idx, bad_ref in enumerate(bad_tpl_refs):
            eid = f"exp-badtpl-{idx}"
            self.gcp.seed_experiment("example-project", "us-central1", eid, "PREPARED", template_path=bad_ref)
            ft, err = lookup_experiment_fault_type(self._session, "example-project", "us-central1", eid)
            self.assertEqual(ft, "", msg=f"Should reject {bad_ref}")
            self.assertIsNotNone(err, msg=f"Should report error for {bad_ref}")
            self.assertEqual(get_experiment_fault_type(self._session, "example-project", "us-central1", eid), "")
        self.assertFalse(any("/experimentTemplates/" in r.path for r in self.gcp.requests))

        # 404 fallback to template_id
        tpl_path = "projects/example-project/locations/us-central1/experimentTemplates/tpl-rec-lb"
        self.gcp.fit_templates[tpl_path] = {"name": tpl_path, "action": {"l7LbHttpFault": {}}}
        self.assertEqual(lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-deleted", template_id="tpl-rec-lb"), ("l7LbHttpFault", None))
        self.assertEqual(lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-deleted", template_id="tpl-missing"), ("", None))

        # 403/500 errors propagate error string instead of hiding
        for code in (403, 500):
            self.gcp.queue_response("GET", "/experiments/exp-err", resp(code, {"error": {"code": code, "message": "Denied"}}))
            ft, err = lookup_experiment_fault_type(self._session, "example-project", "us-central1", "exp-err")
            self.assertEqual(ft, "")
            self.assertIn(f"HTTP {code}:", err or "")

        # FakeGcpState rejects non-regional global/us/eu on FIT and Workflows
        for non_reg in ("global", "us", "eu"):
            fit_bad = self._session.get(f"https://faulttesting.googleapis.com/v1alpha/projects/example-project/locations/{non_reg}/experiments")
            wf_bad = self._session.get(f"https://workflows.googleapis.com/v1/projects/example-project/locations/{non_reg}/workflows/wf-1")
            self.assertEqual(fit_bad.status_code, 400)
            self.assertEqual(fit_bad.json()["error"]["status"], "INVALID_ARGUMENT")
            self.assertEqual(wf_bad.status_code, 400)
            self.assertEqual(wf_bad.json()["error"]["status"], "INVALID_ARGUMENT")


class TestDeploySafetyWorkflow(FakeGcpTestCase):
    """Tests immediate execution, scheduled/recurring triggers, LRO fast-fail, preflight, and PAUSED resume."""

    def test_run_now_immediate_execution_without_scheduler(self) -> None:
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA, CHAOS_STOP_TIMEOUT_SECONDS="240"):
            res = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-now",
                target_resource=_SQL_TARGET, experiment_name="exp-now", duration_seconds=300,
                poll_interval_seconds=30, threshold=0.05, promql_query='avg(up{job="api"})',
                metric_name_human="API Availability", comparison_operator="<=", run_now=True,
            )
        self.assertEqual(res["status"], "success")
        self.assertIsNone(res["scheduler_job_id"])
        self.assertEqual(len(self.gcp.scheduler_jobs), 0)
        self.assertEqual(len(self.gcp.workflow_executions), 1)
        args = self.gcp.workflow_executions[0]["argument"]
        self.assertEqual(args["stop_timeout_seconds"], 240)
        self.assertEqual(args["recovery_timeout_seconds"], 300)
        self.assertEqual(args["recovery_poll_interval_seconds"], 20)
        self.assertEqual(res["recovery_timeout_seconds"], 300)
        self.assertEqual(res["recovery_poll_interval_seconds"], 20)
        self.assertEqual(args["promql_query"], 'avg(up{job="api"})')
        self.assertEqual(args["comparison_operator"], "<=")
        self.assertTrue(args["one_shot"])

    def test_cross_project_workflow_sa_and_capabilities_error_contract(self) -> None:
        cross_sa = "chaos-runner@shared-ops-proj.iam.gserviceaccount.com"
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=cross_sa):
            res = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-xproj",
                target_resource=_SQL_TARGET, experiment_name="exp-xproj", threshold=0.9,
                promql_query="up", metric_name_human="Availability", run_now=True,
            )
        self.assertEqual(res["status"], "success")
        wf = self.gcp.workflows["projects/example-project/locations/us-central1/workflows/wf-xproj"]
        self.assertEqual(wf["serviceAccount"], f"projects/shared-ops-proj/serviceAccounts/{cross_sa}")

        with env_vars(CHAOS_FIT_API_VERSION="v1/../evil"):
            cap_err = get_fit_capabilities()
        self.assertEqual(cap_err["status"], "error")
        self.assertEqual(cap_err["error_code"], "INVALID_ARGUMENT")

    def test_scheduled_one_shot_recurring_preflight_lro_fast_fail_and_paused_resume(self) -> None:
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA):
            bad_reg = deploy_safety_workflow(
                project_id="example-project", location="asia-south2", workflow_id="wf-bad-loc",
                cron_schedule="0 3 * * *", target_resource=_SQL_TARGET, experiment_name="exp-1",
                threshold=1.0, promql_query="up", metric_name_human="up",
            )
            self.assertEqual(bad_reg["status"], "error")
            self.assertEqual(len(self.gcp.workflows), 0)

            self.gcp.queue_response("GET", "/operations/op-wf-lro", resp(403, {"error": {"code": 403, "message": "Forbidden"}}))
            lro_err = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-lro",
                target_resource=_SQL_TARGET, experiment_name="exp-lro", threshold=1.0,
                promql_query="up", metric_name_human="up", run_now=True,
            )
            self.assertEqual(lro_err["error_code"], "WORKFLOW_LRO_ERROR")
            op_polls = [r for r in self.gcp.requests if "/operations/op-wf-lro" in r.path]
            self.assertEqual(len(op_polls), 1)

            sched_one = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-once",
                scheduler_job_id="sched-once", cron_schedule="30 14 15 6 *", target_resource=_SQL_TARGET,
                experiment_name="exp-once", threshold=0.1, promql_query="up", metric_name_human="up",
                one_shot=True,
            )
            self.assertEqual(sched_one["status"], "success")
            self.assertTrue(sched_one["one_shot"])
            job = self.gcp.scheduler_jobs[sched_one["scheduler_job_name"]]
            self.assertEqual(job["httpTarget"]["oauthToken"]["serviceAccountEmail"], _SA)
            decoded_args = json.loads(json.loads(base64.b64decode(job["httpTarget"]["body"]).decode("utf-8"))["argument"])
            self.assertTrue(decoded_args["one_shot"])

            job["state"] = "PAUSED"
            resumed = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-once",
                scheduler_job_id="sched-once", cron_schedule="0 4 * * 1", target_resource=_SQL_TARGET,
                experiment_name="exp-once", threshold=0.2, promql_query="up", metric_name_human="up",
                one_shot=False,
            )
            self.assertEqual(resumed["status"], "success")
            self.assertTrue(resumed["resumed_from_paused"])
            self.assertFalse(resumed["one_shot"])
            self.assertEqual(self.gcp.scheduler_jobs[resumed["scheduler_job_name"]]["state"], "ENABLED")

    def test_deploy_safety_workflow_fault_type_reversibility_and_mismatch(self) -> None:
        self.gcp.seed_experiment("example-project", "us-central1", "exp-sql-auto", "PREPARED", fault_type="cloudSqlFailover")
        self.gcp.seed_experiment("example-project", "us-central1", "exp-lb-auto", "PREPARED", fault_type="l7LbHttpFault")
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA):
            sql_auto = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-sql-auto",
                target_resource=_SQL_TARGET, experiment_name="exp-sql-auto", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", comparison_operator="<", run_now=True,
            )
            self.assertEqual((sql_auto["status"], sql_auto["fault_type"], sql_auto["reversible"]), ("success", "cloudSqlFailover", False))
            self.assertEqual(sql_auto["reversibility_note"], NON_REVERSIBLE_NOTE_CLOUDSQL)
            self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["reversible"], False)
            self.assertIn("(cloudSqlFailover)", self.gcp.workflows["projects/example-project/locations/us-central1/workflows/wf-sql-auto"]["description"])

            sql_exp = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-sql-exp",
                target_resource=_SQL_TARGET, experiment_name="exp-sql-new", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", run_now=True, fault_type="cloudSqlFailover",
            )
            self.assertEqual((sql_exp["status"], sql_exp["fault_type"], sql_exp["reversible"]), ("success", "cloudSqlFailover", False))

            lb_alias = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-lb-alias",
                target_resource=_LB_TARGET, experiment_name="exp-lb-auto", threshold=0.05,
                promql_query="up", metric_name_human="5xx Rate", run_now=True, fault_type="l7LbHttpFault_abort",
            )
            self.assertEqual((lb_alias["status"], lb_alias["fault_type"], lb_alias["reversible"]), ("success", "l7LbHttpFault", True))
            self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["fault_type"], "l7LbHttpFault")
            self.assertTrue(self.gcp.workflow_executions[-1]["argument"]["reversible"])
            self.assertIn("(l7LbHttpFault)", self.gcp.workflows["projects/example-project/locations/us-central1/workflows/wf-lb-alias"]["description"])

            mismatch = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-mismatch",
                target_resource=_SQL_TARGET, experiment_name="exp-sql-auto", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True, fault_type="l7LbHttpFault_delay",
            )
            self.assertEqual((mismatch["status"], mismatch["error_code"]), ("error", "INVALID_ARGUMENT"))
            self.assertIn("Mismatch", mismatch["message"])
            self.assertNotIn("projects/example-project/locations/us-central1/workflows/wf-mismatch", self.gcp.workflows)

            bad_ft = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-bad-ft",
                target_resource=_LB_TARGET, experiment_name="exp-lb-auto", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True, fault_type="gceFailCompute",
            )
            self.assertEqual((bad_ft["status"], bad_ft["error_code"]), ("error", "INVALID_ARGUMENT"))

    def test_deploy_global_env_fail_closed_errors_and_recurring_404_template_fallback(self) -> None:
        # GOOGLE_CLOUD_LOCATION="global" uses CHAOS_DEFAULT_LOCATION (or us-central1) instead of breaking
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA, GOOGLE_CLOUD_LOCATION="global", CHAOS_DEFAULT_LOCATION=None):
            res_default = deploy_safety_workflow(
                project_id="example-project", location="global", workflow_id="wf-glob-def",
                target_resource=_SQL_TARGET, experiment_name="exp-glob-def", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", run_now=True,
            )
        self.assertEqual(res_default["status"], "success")
        self.assertIn("projects/example-project/locations/us-central1/workflows/wf-glob-def", self.gcp.workflows)
        self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["location"], "us-central1")

        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA, GOOGLE_CLOUD_LOCATION="global", CHAOS_DEFAULT_LOCATION="europe-west1"):
            res_eu = deploy_safety_workflow(
                project_id="example-project", location="", workflow_id="wf-glob-eu",
                target_resource=_LB_TARGET, experiment_name="exp-glob-eu", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True,
            )
            fit_eu = create_fault_injection_test("example-project", "us", "exp-eu-lb", _LB_TARGET, "l7LbHttpFault_abort")
        self.assertEqual(res_eu["status"], "success")
        self.assertIn("projects/example-project/locations/europe-west1/workflows/wf-glob-eu", self.gcp.workflows)
        self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["location"], "europe-west1")
        self.assertEqual((fit_eu["status"], fit_eu["location"]), ("success", "europe-west1"))

        # Recurring 404 after DELETE falls back to template_id
        tpl_rec = "projects/example-project/locations/us-central1/experimentTemplates/tpl-exp-lb-rec"
        self.gcp.fit_templates[tpl_rec] = {"name": tpl_rec, "action": {"l7LbHttpFault": {}}}
        with env_vars(CHAOS_WORKFLOW_SA_EMAIL=_SA):
            rec_auto = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-lb-rec",
                target_resource=_LB_TARGET, experiment_name="exp-lb-rec", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True,
            )
            self.assertEqual((rec_auto["status"], rec_auto["fault_type"], rec_auto["reversible"]), ("success", "l7LbHttpFault", True))

            rec_mismatch = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-lb-rec-bad",
                target_resource=_LB_TARGET, experiment_name="exp-lb-rec", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True, fault_type="cloudSqlFailover",
            )
            self.assertEqual((rec_mismatch["status"], rec_mismatch["error_code"]), ("error", "INVALID_ARGUMENT"))

            # 403/500 fail closed when explicit fault_type supplied, fail-honest when omitted
            for code in (403, 500):
                self.gcp.queue_response("GET", "/experiments/exp-err-check", resp(code, {"error": {"code": code, "message": "Err"}}))
                fc = deploy_safety_workflow(
                    project_id="example-project", location="us-central1", workflow_id=f"wf-fc-{code}",
                    target_resource=_LB_TARGET, experiment_name="exp-err-check", threshold=0.05,
                    promql_query="up", metric_name_human="5xx", run_now=True, fault_type="l7LbHttpFault",
                )
                self.assertEqual((fc["status"], fc["error_code"]), ("error", "FAULT_TYPE_VERIFICATION_ERROR"))
                self.assertNotIn(f"projects/example-project/locations/us-central1/workflows/wf-fc-{code}", self.gcp.workflows)

            self.gcp.queue_response("GET", "/experiments/exp-err-omit", resp(500, {"error": {"code": 500, "message": "Err"}}))
            fh = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-fh-omit",
                target_resource=_LB_TARGET, experiment_name="exp-err-omit", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True,
            )
            self.assertEqual((fh["status"], fh["fault_type"], fh["reversible"]), ("success", "", False))

            # Transient RequestException: fail-closed with explicit fault_type, fail-honest when omitted
            class _FlakyFitGetSession:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def get(self, url: str, *args: Any, **kwargs: Any) -> Any:
                    if "/experiments/exp-net-err" in url:
                        raise requests.ConnectionError("transient drop")
                    return self._inner.get(url, *args, **kwargs)

                def post(self, url: str, *args: Any, **kwargs: Any) -> Any:
                    return self._inner.post(url, *args, **kwargs)

                def patch(self, url: str, *args: Any, **kwargs: Any) -> Any:
                    return self._inner.patch(url, *args, **kwargs)

            flaky = _FlakyFitGetSession(self._session)
            with override_client_providers(session_provider=lambda: flaky, sdk_client_provider=self.gcp.build_sdk_client):
                net_fc = deploy_safety_workflow(
                    project_id="example-project", location="us-central1", workflow_id="wf-net-fc",
                    target_resource=_LB_TARGET, experiment_name="exp-net-err", threshold=0.05,
                    promql_query="up", metric_name_human="5xx", run_now=True, fault_type="l7LbHttpFault",
                )
                self.assertEqual((net_fc["status"], net_fc["error_code"]), ("error", "FAULT_TYPE_VERIFICATION_ERROR"))
                net_fh = deploy_safety_workflow(
                    project_id="example-project", location="us-central1", workflow_id="wf-net-fh",
                    target_resource=_LB_TARGET, experiment_name="exp-net-err", threshold=0.05,
                    promql_query="up", metric_name_human="5xx", run_now=True,
                )
                self.assertEqual((net_fh["status"], net_fh["fault_type"], net_fh["reversible"]), ("success", "", False))

            # Cross-project experimentTemplate also fails closed on explicit fault_type
            self.gcp.seed_experiment(
                "example-project", "us-central1", "exp-xprj", "PREPARED",
                template_path="projects/other-project/locations/us-central1/experimentTemplates/tpl-evil",
            )
            xprj_fc = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-xprj-fc",
                target_resource=_LB_TARGET, experiment_name="exp-xprj", threshold=0.05,
                promql_query="up", metric_name_human="5xx", run_now=True, fault_type="l7LbHttpFault",
            )
            self.assertEqual((xprj_fc["status"], xprj_fc["error_code"]), ("error", "FAULT_TYPE_VERIFICATION_ERROR"))

    def test_recovery_timeout_and_poll_interval_validation_and_propagation(self) -> None:
        # Env var overrides propagate to both run_now and scheduled payloads
        with env_vars(
            CHAOS_WORKFLOW_SA_EMAIL=_SA,
            CHAOS_RECOVERY_TIMEOUT_SECONDS="420",
            CHAOS_RECOVERY_POLL_INTERVAL_SECONDS="15",
        ):
            r_now = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-rec-env",
                target_resource=_SQL_TARGET, experiment_name="exp-rec-env", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", run_now=True,
            )
            self.assertEqual((r_now["status"], r_now["recovery_timeout_seconds"], r_now["recovery_poll_interval_seconds"]), ("success", 420, 15))
            self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["recovery_timeout_seconds"], 420)
            self.assertEqual(self.gcp.workflow_executions[-1]["argument"]["recovery_poll_interval_seconds"], 15)

            r_sched = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-rec-sched",
                scheduler_job_id="sched-rec", cron_schedule="0 4 * * *", target_resource=_SQL_TARGET,
                experiment_name="exp-rec-sched", threshold=0.9, promql_query="up", metric_name_human="DB Up",
                recovery_timeout_seconds=0, recovery_poll_interval_seconds=25,
            )
            self.assertEqual((r_sched["status"], r_sched["recovery_timeout_seconds"], r_sched["recovery_poll_interval_seconds"]), ("success", 0, 25))
            job = self.gcp.scheduler_jobs[r_sched["scheduler_job_name"]]
            decoded = json.loads(json.loads(base64.b64decode(job["httpTarget"]["body"]).decode("utf-8"))["argument"])
            self.assertEqual((decoded["recovery_timeout_seconds"], decoded["recovery_poll_interval_seconds"]), (0, 25))

            # Clamping: high timeout with 1s poll stays within MAX_RECOVERY_ATTEMPTS <= MAX_WORKFLOW_POLLS
            r_clamp = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-rec-clamp",
                target_resource=_SQL_TARGET, experiment_name="exp-rec-clamp", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", run_now=True,
                recovery_timeout_seconds=1800, recovery_poll_interval_seconds=1,
            )
            self.assertEqual(r_clamp["status"], "success")
            clamped_poll = r_clamp["recovery_poll_interval_seconds"]
            self.assertLessEqual(1 + math.ceil(1800 / clamped_poll), MAX_RECOVERY_ATTEMPTS)
            self.assertLessEqual(1 + math.ceil(1800 / clamped_poll), MAX_WORKFLOW_POLLS)

            # Small timeout clamps oversized poll interval to timeout
            r_small = deploy_safety_workflow(
                project_id="example-project", location="us-central1", workflow_id="wf-rec-small",
                target_resource=_SQL_TARGET, experiment_name="exp-rec-small", threshold=0.9,
                promql_query="up", metric_name_human="DB Up", run_now=True,
                recovery_timeout_seconds=10, recovery_poll_interval_seconds=60,
            )
            self.assertEqual((r_small["status"], r_small["recovery_poll_interval_seconds"]), ("success", 10))

            # Reject bool, negative timeout, >1800 timeout, <=0 poll interval
            bad_cases: list[dict[str, Any]] = [
                {"recovery_timeout_seconds": True},
                {"recovery_timeout_seconds": False},
                {"recovery_timeout_seconds": -1},
                {"recovery_timeout_seconds": 1801},
                {"recovery_poll_interval_seconds": True},
                {"recovery_poll_interval_seconds": False},
                {"recovery_poll_interval_seconds": 0},
                {"recovery_poll_interval_seconds": -5},
            ]
            for kwargs in bad_cases:
                res = deploy_safety_workflow(
                    project_id="example-project", location="us-central1", workflow_id="wf-rec-bad",
                    target_resource=_SQL_TARGET, experiment_name="exp-rec-bad", threshold=0.9,
                    promql_query="up", metric_name_human="DB Up", run_now=True, **kwargs,
                )
                self.assertEqual((res["status"], res["error_code"]), ("error", "INVALID_ARGUMENT"), msg=f"Should reject {kwargs}")


class TestStaticSafetyWatchdogYaml(FakeGcpTestCase):
    """Structural and Cloud Workflows compiler-law audit of packaged safety_watchdog.yaml."""

    def test_yaml_compiler_laws_and_hygiene(self) -> None:
        raw = load_safety_watchdog_yaml()
        parsed = yaml.safe_load(raw)
        self.assertIsInstance(parsed, dict)
        for sub in ("main", "evaluate_threshold", "wait_for_recurring_prepared", "query_promql_scalar", "stop_and_delete_experiment", "pause_one_shot_scheduler_job"):
            self.assertIn(sub, parsed)

        self.assertNotIn("{{", raw)
        self.assertNotIn("}}", raw)
        self.assertNotIn("\u2014", raw)
        self.assertNotIn("\u2013", raw)
        self.assertNotIn("@google.com", raw.lower())
        self.assertRegex(raw, r"-\s+empty_map:\s*\{\}")
        self.assertRegex(raw, r"-\s+cleanup_res:\s*\{\}")
        self.assertIn("runtime_args: '${default(args, empty_map)}'", raw)
        self.assertIn("stop_timeout_seconds", raw)
        self.assertNotRegex(raw, r"\b\w*err\w*\.message\b")
        self.assertNotRegex(raw, r"\$\{[^}\n]*\{", "Curly brace / map literal inside ${...} (e.g. ${{}})")

        for expr in re.findall(r"\$\{([^}]+)\}", raw):
            self.assertNotIn("{", expr, f"Curly brace / map literal inside ${{...}}: {expr}")
            for call in re.finditer(r"map\.get\(([^()]*)\)", expr):
                # Strip bracketed key lists before counting top-level args.
                stripped = re.sub(r"\[[^\]]*\]", "KEYLIST", call.group(1))
                self.assertEqual(len([a for a in stripped.split(",") if a.strip()]), 2, f"map.get must take 2 args: {call.group(0)}")

        eval_ops = {arm.get("condition", "") for arm in parsed["evaluate_threshold"]["steps"][0]["compare_values"]["switch"]}
        for op in (">", ">=", "<", "<="):
            self.assertTrue(any(f'"{op}"' in c for c in eval_ops), f"evaluate_threshold missing operator {op}")

        rec_yaml = yaml.safe_dump(parsed["wait_for_recurring_prepared"])
        for code in ("429", "500", "502", "503", "504"):
            self.assertIn(code, rec_yaml)
        self.assertIn('${existing_state == "PREPARED"}', raw)
        self.assertIn("mark_existing_recurring_prepared:", raw)
        self.assertIn('fault_type: \'${default(map.get(runtime_args, "fault_type"), "")}\'', raw)
        self.assertIn('reversible: \'${default(map.get(runtime_args, "reversible"), false)}\'', raw)
        self.assertIn("route_fault_monitoring_mode:", raw)
        self.assertIn("wait_non_reverting_completion_loop:", raw)
        self.assertIn("result: cleanup_res", raw)
        self.assertIn('default(map.get(stop_res, "stop_issued"), false) == true', raw)
        self.assertIn('default(map.get(alert_stop_res, "stop_issued"), false)', raw)
        self.assertIn("Experiment rolled back (active fault stopped)", raw)
        self.assertIn("already reached COMPLETED (no :stop issued; resource ", raw)
        self.assertIn("does NOT automatically fail back primary zone; manual failback required", raw)
        self.assertIn("non-reverting or untyped fault", raw.lower())
        self.assertIn("manual verification or remediation may be required", raw.lower())
        self.assertIn('condition: \'${alert_status == "already_absent"}\'', raw)

        # Verify check_rollback_state never unconditionally claims "cleaned up"
        main_step_names = [next(iter(s)) for s in parsed["main"]["steps"]]
        main_steps_by_name = {next(iter(s)): next(iter(s.values())) for s in parsed["main"]["steps"]}
        self.assertNotIn("cleaned up", yaml.safe_dump(main_steps_by_name["check_rollback_state"]))
        self.assertEqual(main_steps_by_name["stop_experiment_on_success"].get("result"), "cleanup_res")

        # Verify byte size stays well under Cloud Workflows 128 KB sourceContents limit (and < 100 KB target)
        raw_bytes = len(raw.encode("utf-8"))
        self.assertLess(raw_bytes, 131072, f"safety_watchdog.yaml exceeds 128 KB limit: {raw_bytes}")
        self.assertLess(raw_bytes, 102400, f"safety_watchdog.yaml exceeds 100 KB target: {raw_bytes}")

        # Verify pause_scheduler_on_success runs strictly BEFORE steady_state_after, while
        # recurring create_prewarmed_experiment runs strictly AFTER evaluate_post_recovery_outcome
        pause_step_dump = yaml.safe_dump(main_steps_by_name["pause_one_shot_after_success"])
        prewarm_step_dump = yaml.safe_dump(main_steps_by_name["prewarm_recurring_after_recovery"])
        self.assertIn("pause_scheduler_on_success", pause_step_dump)
        self.assertNotIn("create_prewarmed_experiment", pause_step_dump)
        self.assertIn("create_prewarmed_experiment", prewarm_step_dump)
        self.assertLess(main_step_names.index("pause_one_shot_after_success"), main_step_names.index("steady_state_after"))
        self.assertLess(main_step_names.index("steady_state_after"), main_step_names.index("evaluate_post_recovery_outcome"))
        self.assertLess(main_step_names.index("evaluate_post_recovery_outcome"), main_step_names.index("prewarm_recurring_after_recovery"))
        self.assertLess(main_step_names.index("prewarm_recurring_after_recovery"), main_step_names.index("finish_step"))

        # Verify direct runtime_args recovery timing upper/lower clamps match config.py
        timeout_arms = {arm["condition"]: arm["steps"] for arm in main_steps_by_name["clamp_recovery_timeout"]["switch"]}
        self.assertIn("${recovery_timeout_seconds < 0}", timeout_arms)
        self.assertIn("${recovery_timeout_seconds > 1800}", timeout_arms)
        self.assertEqual(timeout_arms["${recovery_timeout_seconds > 1800}"][0]["set_max_recovery_timeout"]["assign"], [{"recovery_timeout_seconds": 1800}])
        poll_arms = {arm["condition"]: arm["steps"] for arm in main_steps_by_name["clamp_recovery_poll_interval"]["switch"]}
        self.assertIn("${recovery_poll_interval_seconds < 1}", poll_arms)
        self.assertIn("${recovery_poll_interval_seconds > 300}", poll_arms)
        self.assertEqual(poll_arms["${recovery_poll_interval_seconds > 300}"][0]["set_max_recovery_poll_interval"]["assign"], [{"recovery_poll_interval_seconds": 300}])

        # Verify recovery polling loop and structured fail-closed raise payloads
        self.assertEqual(main_steps_by_name["steady_state_after"]["for"]["range"], "${[1, recovery_max_attempts]}")
        outcome_arms = main_steps_by_name["evaluate_post_recovery_outcome"]["switch"]
        degraded_raise = next(s["raise_post_recovery_degraded"]["raise"] for s in outcome_arms[0]["steps"] if "raise_post_recovery_degraded" in s)
        self.assertEqual(degraded_raise["code"], "POST_EXPERIMENT_STEADY_STATE_FAILED")
        self.assertEqual(
            set(degraded_raise.keys()),
            {
                "code", "fault_type", "reversible", "metric_name", "post_value", "threshold",
                "comparison_operator", "attempts", "recovery_timeout_seconds",
                "cleanup_status", "cleanup_deleted", "message",
            },
        )
        telem_raise = next(s["raise_post_recovery_telemetry_error"]["raise"] for s in outcome_arms[1]["steps"] if "raise_post_recovery_telemetry_error" in s)
        self.assertEqual(telem_raise["code"], "POST_EXPERIMENT_TELEMETRY_UNAVAILABLE")
        self.assertEqual(
            set(telem_raise.keys()),
            {
                "code", "fault_type", "reversible", "metric_name", "attempts",
                "recovery_timeout_seconds", "cleanup_status", "cleanup_deleted",
                "error", "message",
            },
        )

        # Verify "post-failover", "primary zone", and "original zone" only appear in cloudSqlFailover-guarded arms
        def _audit_sql_phrasing(steps: list[dict[str, Any]]) -> None:
            for item in steps:
                for step_name, body in item.items():
                    if not isinstance(body, dict):
                        continue
                    if step_name in ("return_alert_push", "format_post_degraded_msg", "format_post_telemetry_msg", "finish_step"):
                        for arm in body.get("switch") or []:
                            cond = str(arm.get("condition", ""))
                            payload_text = (str(arm.get("return", "")) + yaml.safe_dump(arm.get("steps") or [])).lower()
                            for phrase in ("post-failover", "primary zone", "original zone"):
                                if phrase in payload_text:
                                    self.assertIn('fault_type == "cloudSqlFailover"', cond, f"'{phrase}' in '{step_name}' not guarded by cloudSqlFailover: {cond}")
                    if "for" in body:
                        _audit_sql_phrasing(body["for"].get("steps") or [])
                    if "try" in body and isinstance(body["try"], dict):
                        _audit_sql_phrasing(body["try"].get("steps") or [])
                    if "except" in body:
                        _audit_sql_phrasing(body["except"].get("steps") or [])
                    if "switch" in body:
                        for arm in body["switch"]:
                            if "steps" in arm:
                                _audit_sql_phrasing(arm["steps"])

        _audit_sql_phrasing(parsed["main"]["steps"])

        # Verify EVERY return: node in stop_and_delete_experiment is a 4-key map (never inline on a switch arm)
        expected_stop_keys = {"status", "initial_state", "stop_issued", "deleted"}
        stop_returns: list[tuple[str, Any]] = []

        def _collect_stop_returns(steps: list[dict[str, Any]]) -> None:
            for item in steps:
                for step_name, body in item.items():
                    if not isinstance(body, dict):
                        continue
                    if "return" in body:
                        stop_returns.append((step_name, body["return"]))
                    if "for" in body:
                        _collect_stop_returns(body["for"].get("steps") or [])
                    if "try" in body and isinstance(body["try"], dict):
                        _collect_stop_returns(body["try"].get("steps") or [])
                    if "except" in body:
                        _collect_stop_returns(body["except"].get("steps") or [])
                    if "switch" in body:
                        for arm in body["switch"]:
                            if "return" in arm:
                                self.assertNotIsInstance(arm["return"], dict, f"Inline map return on switch arm in '{step_name}'")
                                stop_returns.append((f"{step_name}.switch", arm["return"]))
                            if "steps" in arm:
                                _collect_stop_returns(arm["steps"])

        _collect_stop_returns(parsed["stop_and_delete_experiment"]["steps"])
        self.assertEqual(len(stop_returns), 12)
        for step_name, ret_val in stop_returns:
            self.assertIsInstance(ret_val, dict, f"Return in '{step_name}' must be a map")
            self.assertEqual(set(ret_val.keys()), expected_stop_keys, f"Return in '{step_name}' missing/extra keys: {ret_val}")

        def _audit_steps(steps: list[dict[str, Any]], in_try_since_loop: bool, in_main: bool) -> None:
            for item in steps:
                for step_name, body in item.items():
                    self.assertIsInstance(body, dict, f"Step '{step_name}' must be a mapping")
                    self.assertFalse(set(body.keys()) == {"next"}, f"Standalone next: step '{step_name}' is invalid")
                    if body.get("next") in ("break", "continue"):
                        self.assertFalse(in_try_since_loop, f"'{step_name}' uses next:{body['next']} inside try/except")
                    if in_main and "assign" in body:
                        for entry in body["assign"]:
                            self.assertNotIn("args", entry, f"Reassigned 'args' param in main step '{step_name}'")
                    if "for" in body:
                        rng = body["for"].get("range")
                        if rng is not None:
                            if isinstance(rng, list):
                                self.assertEqual(len(rng), 2, f"for.range in '{step_name}' must have 2 elements")
                                for elem in rng:
                                    self.assertIsInstance(
                                        elem, int, f"Static for.range element in '{step_name}' must be int"
                                    )
                            else:
                                self.assertIsInstance(
                                    rng, str, f"for.range in '{step_name}' must be a 2-int list or '${{[1, var]}}'"
                                )
                                self.assertRegex(
                                    rng,
                                    r"^\$\{\[\s*\d+\s*,\s*[a-zA-Z_][a-zA-Z0-9_]*\s*\]\}$",
                                    f"Dynamic for.range in '{step_name}' must use live-proven '${{[1, <var>]}}': {rng}",
                                )
                        _audit_steps(body["for"].get("steps") or [], False, in_main)
                    if "try" in body:
                        t = body["try"]
                        _audit_steps(t.get("steps") or [] if isinstance(t, dict) else [], True, in_main)
                    if "except" in body:
                        _audit_steps(body["except"].get("steps") or [], True, in_main)
                    if "switch" in body:
                        for arm in body["switch"]:
                            extra = set(arm.keys()) - {"condition", "steps", "next", "return", "raise"}
                            self.assertFalse(extra, f"Invalid switch arm keys {extra} in '{step_name}'")
                            cond = str(arm.get("condition", ""))
                            self.assertTrue(cond.startswith("${") and cond.endswith("}"), f"condition must use ${{...}}: {cond}")
                            if arm.get("next") in ("break", "continue"):
                                self.assertFalse(in_try_since_loop, f"Switch in '{step_name}' uses next:{arm['next']} inside try/except")
                            if "steps" in arm:
                                _audit_steps(arm["steps"], in_try_since_loop, in_main)

        for name, sub in parsed.items():
            _audit_steps(sub.get("steps") or [], False, name == "main")

    def test_every_workflow_expression_within_400_char_limit(self) -> None:
        """Cloud Workflows rejects any ${...} expression whose inner length exceeds 400 chars."""
        raw = load_safety_watchdog_yaml()
        parsed = yaml.safe_load(raw)

        def _extract_expressions(text: str) -> list[tuple[str, bool]]:
            exprs: list[tuple[str, bool]] = []
            idx = 0
            while True:
                start = text.find("${", idx)
                if start == -1:
                    break
                depth = 0
                in_quote: str | None = None
                escaped = False
                end = -1
                for pos in range(start + 2, len(text)):
                    ch = text[pos]
                    if in_quote is not None:
                        if escaped:
                            escaped = False
                        elif ch == "\\":
                            escaped = True
                        elif ch == in_quote:
                            in_quote = None
                    elif ch in ('"', "'"):
                        in_quote = ch
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        if depth == 0:
                            end = pos
                            break
                        depth -= 1
                if end == -1:
                    exprs.append((text[start + 2 :], False))
                    break
                exprs.append((text[start + 2 : end], True))
                idx = end + 1
            return exprs

        line_count = 0
        for lineno, line in enumerate(raw.splitlines(), 1):
            for inner, closed in _extract_expressions(line):
                line_count += 1
                self.assertTrue(closed, f"Unclosed ${{...}} expression at line {lineno}: {inner[:120]!r}")
                self.assertLessEqual(
                    len(inner),
                    400,
                    f"Expression at line {lineno} has length {len(inner)} (max 400): {inner[:140]!r}",
                )
        self.assertGreater(line_count, 400)

        def _walk_yaml_strings(node: Any, path: str) -> None:
            if isinstance(node, str):
                for inner, closed in _extract_expressions(node):
                    self.assertTrue(closed, f"Unclosed ${{...}} expression at {path}: {inner[:120]!r}")
                    self.assertLessEqual(
                        len(inner),
                        400,
                        f"Expression at {path} has length {len(inner)} (max 400): {inner[:140]!r}",
                    )
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    _walk_yaml_strings(item, f"{path}[{idx}]")
            elif isinstance(node, dict):
                for key, value in node.items():
                    _walk_yaml_strings(value, f"{path}.{key}")

        _walk_yaml_strings(parsed, "$")

    def test_every_sys_log_has_explicit_severity(self) -> None:
        parsed = yaml.safe_load(load_safety_watchdog_yaml())
        allowed_severities = {"INFO", "WARNING", "ERROR"}
        seen: list[tuple[str, Any]] = []

        def _collect_sys_logs(steps: list[dict[str, Any]], scope: str) -> None:
            for item in steps:
                for step_name, body in item.items():
                    if not isinstance(body, dict):
                        continue
                    if body.get("call") == "sys.log":
                        log_args = body.get("args") or {}
                        seen.append((f"{scope}.{step_name}", log_args.get("severity")))
                    if "for" in body:
                        _collect_sys_logs(body["for"].get("steps") or [], scope)
                    if "try" in body and isinstance(body["try"], dict):
                        _collect_sys_logs(body["try"].get("steps") or [], scope)
                    if "except" in body:
                        _collect_sys_logs(body["except"].get("steps") or [], scope)
                    if "switch" in body:
                        for arm in body["switch"]:
                            if "steps" in arm:
                                _collect_sys_logs(arm["steps"], scope)

        for name, sub in parsed.items():
            _collect_sys_logs(sub.get("steps") or [], name)

        self.assertGreaterEqual(len(seen), 40)
        for step_ref, severity in seen:
            self.assertIn(severity, allowed_severities, f"{step_ref} missing valid severity (got {severity!r})")

    def test_system_instruction_hitl_summary_and_unspecified_env_wording(self) -> None:
        self.assertIn("[HITL confirm]", SYSTEM_INSTRUCTION)
        self.assertIn("exact `yes`", SYSTEM_INSTRUCTION)
        self.assertIn("TYPE_UNSPECIFIED", SYSTEM_INSTRUCTION)
        self.assertIn("unspecified (not confirmed non-production)", SYSTEM_INSTRUCTION)
        self.assertIn("2 to 3 minutes", SYSTEM_INSTRUCTION)
