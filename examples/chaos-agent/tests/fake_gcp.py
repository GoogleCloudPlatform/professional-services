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

"""Offline TCP loopback GCP server and fake GAPIC clients for zero-mock testing."""

from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
from types import SimpleNamespace
from typing import Any
import unittest
from urllib.parse import parse_qs, urlparse

from google.cloud import apphub_v1, asset_v1
import requests

from chaos_agent.config import NON_REGIONAL_LOCATIONS, get_http_timeout
from chaos_agent.gcp_client import override_client_providers, validate_googleapis_url

VALID_FIT_STATES = frozenset({"PREPARING", "PREPARED", "INJECTING", "INJECTED", "REVERTING", "COMPLETED"})
STOPPABLE_FIT_STATES = frozenset({"PREPARING", "PREPARED", "INJECTING", "INJECTED"})
_TPL_RE = re.compile(r"^[a-z][a-z0-9-]{2,61}[a-z0-9]$")
_EXP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,61}[a-z0-9]$")
_DUR_RE, _DELAY_RE = re.compile(r"^(\d+)s$"), re.compile(r"^(\d+(?:\.\d{1,9})?)s$")
_LOC_SEGMENT_RE = re.compile(r"^projects/[^/]+/locations/([^/]+)(?:/|$)")


@contextlib.contextmanager
def env_vars(**kwargs: str | None) -> Iterator[None]:
    """Temporarily sets or unsets environment variables and restores them on exit."""
    saved = {k: os.environ.get(k) for k in kwargs}
    try:
        for k, v in kwargs.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        yield
    finally:
        for k, orig in saved.items():
            os.environ.pop(k, None) if orig is None else os.environ.__setitem__(k, orig)


@dataclass
class RecordedRequest:
    method: str
    host: str
    path: str
    full_url: str
    params: dict[str, str]
    body: str
    json: Any = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class HttpResponseSpec:
    status_code: int = 200
    json_body: Any | None = None
    text_body: str | None = None


def resp(status_code: int = 200, json_body: Any | None = None, text_body: str | None = None) -> HttpResponseSpec:
    return HttpResponseSpec(status_code=status_code, json_body=json_body, text_body=text_body)


def _err(code: int, message: str, status: str = "") -> HttpResponseSpec:
    return resp(code, {"error": {"code": code, "message": message, **({"status": status} if status else {})}})


class RedirectingSession(requests.Session):
    """Test-only Session routing https://<host>/<path> -> http://127.0.0.1:<port>/<host>/<path>."""

    def __init__(self, loopback_base_url: str) -> None:
        super().__init__()
        self._base = loopback_base_url.rstrip("/")

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        validate_googleapis_url(url)
        p = urlparse(url)
        rewritten = f"{self._base}/{p.hostname}{p.path}" + (f"?{p.query}" if p.query else "")
        kwargs.setdefault("timeout", get_http_timeout())
        return super().request(method, rewritten, *args, **kwargs)


def _validate_fit_template(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return "ExperimentTemplate payload must be a JSON object."
    if "duration" in payload:
        m = _DUR_RE.match(str(payload.get("duration") or ""))
        if not m or not (60 <= int(m.group(1)) <= 864000):
            return f"Invalid FIT duration '{payload.get('duration')}' (expected 60..864000s)."
    lb = (payload.get("action") or {}).get("l7LbHttpFault") if isinstance(payload.get("action"), dict) else None
    if isinstance(lb, dict):
        if "abort" in lb:
            c = lb["abort"].get("statusCode")
            if not isinstance(c, int) or isinstance(c, bool) or not (500 <= c <= 599):
                return f"Invalid HTTPAbort statusCode '{c}' (expected 500..599)."
        if "delay" in lb:
            raw_d = str(lb["delay"].get("delay") or "")
            m = _DELAY_RE.match(raw_d)
            try:
                secs = Decimal(m.group(1)) if m else Decimal("-1")
            except InvalidOperation:
                secs = Decimal("-1")
            if not m or secs <= Decimal("0") or secs > Decimal("10"):
                return f"Invalid HTTPDelay '{raw_d}' (expected (0s, 10s])."
    return None


def make_apphub_item(
    name: str, display_name: str = "", *, description: str = "", uid: str = "uid-1",
    env: str = "DEVELOPMENT", crit: str = "LOW", ref_attr: str = "", uri: str = "",
) -> Any:
    attrs = SimpleNamespace(
        environment=SimpleNamespace(type_=SimpleNamespace(name=env)),
        criticality=SimpleNamespace(type_=SimpleNamespace(name=crit)),
    )
    fields: dict[str, Any] = {"name": name, "display_name": display_name, "description": description, "uid": uid, "attributes": attrs}
    if ref_attr:
        fields[ref_attr] = SimpleNamespace(uri=uri)
    return SimpleNamespace(**fields)


def make_asset(name: str, asset_type: str, *, project: str = "projects/example-project", location: str = "us-central1", display_name: str = "") -> Any:
    return SimpleNamespace(name=name, asset_type=asset_type, project=project, location=location, display_name=display_name)


class FakeAppHubClient:
    def __init__(self, state: "FakeGcpState", quota_project_id: str | None) -> None:
        self.state, self.quota_project_id = state, quota_project_id

    def _call(self, method: str, store: dict[str, list[Any]], req: Any) -> list[Any]:
        self.state.sdk_calls.append((f"AppHub.{method}", self.quota_project_id, req))
        if self.state.apphub_sdk_error is not None:
            raise self.state.apphub_sdk_error
        return list(store.get(req.parent, []))

    def list_applications(self, request: Any) -> list[Any]:
        return self._call("list_applications", self.state.apphub_sdk_apps, request)

    def list_services(self, request: Any) -> list[Any]:
        return self._call("list_services", self.state.apphub_sdk_services, request)

    def list_workloads(self, request: Any) -> list[Any]:
        return self._call("list_workloads", self.state.apphub_sdk_workloads, request)


class FakeAssetServiceClient:
    def __init__(self, state: "FakeGcpState", quota_project_id: str | None) -> None:
        self.state, self.quota_project_id = state, quota_project_id

    def search_all_resources(self, request: Any) -> Any:
        self.state.sdk_calls.append(("Asset.search_all_resources", self.quota_project_id, request))
        if self.state.asset_sdk_error is not None:
            raise self.state.asset_sdk_error
        if self.state.asset_raw_pages is not None:
            return SimpleNamespace(pages=self.state.asset_raw_pages[int(request.page_token) if request.page_token else 0 :])
        ps, idx, items, pages = max(1, int(request.page_size or 25)), (int(request.page_token) if request.page_token else 0), list(self.state.asset_resources), []
        while True:
            nxt = idx + ps
            tok = str(nxt) if nxt < len(items) else ""
            pages.append(SimpleNamespace(results=items[idx:nxt], next_page_token=tok))
            if not tok:
                return SimpleNamespace(pages=pages)
            idx = nxt


class FakeGcpState:
    """Contract-enforcing in-memory GCP simulator backing FakeGcpServer and fake GAPIC clients."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list[RecordedRequest] = []
        self.sdk_calls: list[tuple[str, str | None, Any]] = []
        self.queued: list[tuple[str, str, HttpResponseSpec]] = []
        self.custom_handler: Callable[[RecordedRequest], HttpResponseSpec | None] | None = None
        self.fit_discovery: dict[str, Any] | None = None
        self.fit_templates, self.fit_experiments, self.fit_stop_countdown = {}, {}, {}
        self.fit_stop_polls_before_completed, self.fit_page_size, self.fit_unreachable = 1, 1000, []
        self.patch_returns_empty = self.patch_ignores_update = False
        self.apphub_attachments, self.apphub_disabled_projects = {}, set()
        self.apphub_rest_apps, self.apphub_rest_children, self.apphub_unreachable, self.apphub_page_size = {}, {}, [], 1000
        self.apphub_sdk_apps, self.apphub_sdk_services, self.apphub_sdk_workloads = {}, {}, {}
        self.apphub_sdk_error: Exception | None = None
        self.asset_resources, self.asset_raw_pages, self.asset_sdk_error = [], None, None
        self.cloudsql_instances, self.compute_resources = {}, {}
        self.metric_descriptors, self.metric_page_size = [], 100
        self.workflows, self.workflow_ops, self.workflow_executions = {}, {}, []
        self.scheduler_locations, self.scheduler_jobs = {"us-central1", "europe-west1"}, {}

    def queue_response(self, method: str, path_substring: str, spec: HttpResponseSpec) -> None:
        self.queued.append((method.upper(), path_substring, spec))

    def seed_experiment(
        self,
        project: str,
        location: str,
        exp_id: str,
        state: str = "PREPARED",
        *,
        template_path: str = "",
        fault_type: str = "",
    ) -> str:
        if state not in VALID_FIT_STATES:
            raise ValueError(f"Illegal FIT v1alpha state '{state}'.")
        name = f"projects/{project}/locations/{location}/experiments/{exp_id}"
        resolved_tpl = template_path
        effective_action: dict[str, Any] | None = None
        if fault_type:
            action: dict[str, Any] = (
                {"cloudSqlFailover": {"instance": f"projects/{project}/instances/orders-db"}}
                if fault_type == "cloudSqlFailover"
                else {"l7LbHttpFault": {"forwardingRule": f"projects/{project}/global/forwardingRules/web-fr"}}
            )
            effective_action = dict(action)
            if not resolved_tpl:
                tpl_id = f"tpl-{exp_id}"[:63].rstrip("-")
                resolved_tpl = f"projects/{project}/locations/{location}/experimentTemplates/{tpl_id}"
                self.fit_templates[resolved_tpl] = {"name": resolved_tpl, "duration": "300s", "action": action}
        record: dict[str, Any] = {"name": name, "state": state}
        if resolved_tpl:
            record["experimentTemplate"] = resolved_tpl
        if effective_action is not None:
            record["effectiveAction"] = effective_action
        self.fit_experiments[name] = record
        return name

    def build_sdk_client(self, client_cls: type[Any], quota_project_id: str | None) -> Any:
        if client_cls is apphub_v1.AppHubClient:
            return FakeAppHubClient(self, quota_project_id)
        if client_cls is asset_v1.AssetServiceClient:
            return FakeAssetServiceClient(self, quota_project_id)
        raise ValueError(f"Unsupported fake SDK client: {client_cls}")

    def _paged(self, items: list[Any], key: str, ps: int, tok: str, unreach: list[str] | None = None) -> HttpResponseSpec:
        start = int(tok) if tok else 0
        body: dict[str, Any] = {key: items[start : start + ps]}
        if start + ps < len(items):
            body["nextPageToken"] = str(start + ps)
        if unreach:
            body["unreachable"] = list(unreach)
        return resp(200, body)

    def _lookup(self, store: dict[str, dict[str, Any]], key: str) -> HttpResponseSpec:
        return resp(200, dict(store[key])) if key in store else resp(404, {})

    def handle(self, req: RecordedRequest) -> HttpResponseSpec:
        self.requests.append(req)
        for i, (m, sub, _spec) in enumerate(self.queued):
            if m == req.method and sub in req.full_url:
                return self.queued.pop(i)[2]
        if self.custom_handler and (ov := self.custom_handler(req)) is not None:
            return ov
        dispatch = {
            "faulttesting.googleapis.com": self._fit,
            "apphub.googleapis.com": self._apphub,
            "sqladmin.googleapis.com": lambda r: self._lookup(self.cloudsql_instances, re.sub(r"^/v1/", "", r.path)),
            "compute.googleapis.com": lambda r: self._lookup(self.compute_resources, re.sub(r"^/compute/v1/", "", r.path)),
            "monitoring.googleapis.com": self._monitoring,
            "workflows.googleapis.com": self._workflows,
            "workflowexecutions.googleapis.com": self._executions,
            "cloudscheduler.googleapis.com": self._scheduler,
        }
        return dispatch[req.host](req) if req.host in dispatch else _err(404, f"Unknown host {req.host}")

    def _fit(self, req: RecordedRequest) -> HttpResponseSpec:
        if req.path == "/$discovery/rest":
            return resp(200, self.fit_discovery) if self.fit_discovery else resp(404, {})
        rel = re.sub(r"^/v[^/]+/", "", req.path)
        loc_match = _LOC_SEGMENT_RE.match(rel)
        if loc_match and loc_match.group(1).lower() in NON_REGIONAL_LOCATIONS:
            return _err(400, f"Non-regional location '{loc_match.group(1)}' is not supported.", "INVALID_ARGUMENT")
        if "/experimentTemplates" in rel:
            if req.method == "POST" and rel.endswith("/experimentTemplates"):
                tid = req.params.get("experimentTemplateId", "")
                if bad := (None if _TPL_RE.match(tid) else f"Invalid templateId '{tid}'") or _validate_fit_template(req.json):
                    return _err(400, bad)
                name = f"{rel}/{tid}"
                if name in self.fit_templates:
                    return _err(409, "Exists", "ALREADY_EXISTS")
                self.fit_templates[name] = {**(req.json or {}), "name": name}
                return resp(200, dict(self.fit_templates[name]))
            if req.method == "GET":
                return self._lookup(self.fit_templates, rel)
            if req.method == "PATCH":
                if rel not in self.fit_templates:
                    return resp(404, {})
                if bad := (None if req.params.get("updateMask") else "updateMask required") or _validate_fit_template(req.json):
                    return _err(400, bad)
                if not self.patch_ignores_update:
                    self.fit_templates[rel] = {**self.fit_templates[rel], **(req.json or {}), "name": rel}
                return resp(200, {}) if self.patch_returns_empty else resp(200, dict(self.fit_templates[rel]))
        if "/experiments" in rel:
            if req.method == "GET" and rel.endswith("/experiments"):
                exps = [e for e in self.fit_experiments.values() if 'state!="COMPLETED"' not in req.params.get("filter", "") or e.get("state") != "COMPLETED"]
                return self._paged(exps, "experiments", min(self.fit_page_size, int(req.params.get("pageSize", "1000"))), req.params.get("pageToken", ""), self.fit_unreachable)
            if req.method == "POST" and rel.endswith("/experiments"):
                eid, st = req.params.get("experimentId", ""), (req.json or {}).get("state", "PREPARED")
                if not _EXP_RE.match(eid) or st not in VALID_FIT_STATES:
                    return _err(400, f"Invalid experimentId '{eid}' or state '{st}'")
                name = f"{rel}/{eid}"
                if name in self.fit_experiments:
                    return _err(409, "Exists", "ALREADY_EXISTS")
                record: dict[str, Any] = {"name": name, "state": st, **(req.json or {})}
                tpl_name = str(record.get("experimentTemplate") or "")
                if "effectiveAction" not in record and tpl_name in self.fit_templates:
                    tpl_action = self.fit_templates[tpl_name].get("action")
                    if isinstance(tpl_action, dict):
                        record["effectiveAction"] = dict(tpl_action)
                self.fit_experiments[name] = record
                return resp(200, dict(self.fit_experiments[name]))
            name = rel[: -len(":stop")] if rel.endswith(":stop") else rel
            exp = self.fit_experiments.get(name)
            if not exp:
                return resp(404, {})
            if req.method == "POST" and rel.endswith(":stop"):
                if exp["state"] not in STOPPABLE_FIT_STATES:
                    return _err(400, f"Cannot stop in state {exp['state']}", "FAILED_PRECONDITION")
                exp["state"], self.fit_stop_countdown[name] = "REVERTING", self.fit_stop_polls_before_completed
                return resp(200, dict(exp))
            if req.method == "GET":
                if exp["state"] == "REVERTING" and name in self.fit_stop_countdown:
                    self.fit_stop_countdown[name] -= 1
                    if self.fit_stop_countdown[name] <= 0:
                        exp["state"] = "COMPLETED"
                return resp(200, dict(exp))
            if req.method == "DELETE":
                if exp["state"] != "COMPLETED" or req.params.get("force", "").lower() != "true":
                    return _err(400, "DELETE requires state=COMPLETED and force=true")
                self.fit_experiments.pop(name, None)
                return resp(200, {})
        return resp(404, {})

    def _apphub(self, req: RecordedRequest) -> HttpResponseSpec:
        rel = re.sub(r"^/v1/", "", req.path)
        proj = rel.split("/")[1] if rel.startswith("projects/") else ""
        if proj in self.apphub_disabled_projects:
            return resp(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "API disabled", "details": [{"reason": "SERVICE_DISABLED"}]}})
        if rel.endswith(":lookupServiceProjectAttachment"):
            host = self.apphub_attachments.get(proj)
            return resp(200, {"serviceProjectAttachment": {"name": f"projects/{host}/locations/global/serviceProjectAttachments/{proj}"}} if host else {})
        for key in ("applications", "services", "workloads"):
            if rel.endswith(f"/{key}"):
                src = self.apphub_rest_apps if key == "applications" else self.apphub_rest_children
                return self._paged(src.get(rel, []), key, self.apphub_page_size, req.params.get("pageToken", ""), self.apphub_unreachable)
        return resp(404, {})

    def _monitoring(self, req: RecordedRequest) -> HttpResponseSpec:
        if not req.path.endswith("/metricDescriptors"):
            return resp(404, {})
        expr = req.params.get("filter", "")
        if expr and re.search(r"\bOR\b", expr, re.IGNORECASE) and "metric.type" in expr:
            return _err(
                400,
                "Within the 'metric' prefix, OR can only be used to connect a list of 'labels' restrictions.",
                "INVALID_ARGUMENT",
            )
        sw = re.search(r'starts_with\("([^"]+)"\)', expr)
        hs = re.search(r'has_substring\("([^"]+)"\)', expr)
        matched = [
            d for d in self.metric_descriptors
            if not expr
            or (sw is not None and str(d.get("type", "")).startswith(sw.group(1)))
            or (hs is not None and hs.group(1) in str(d.get("type", "")))
        ]
        return self._paged(matched, "metricDescriptors", self.metric_page_size, req.params.get("pageToken", ""))

    def _workflows(self, req: RecordedRequest) -> HttpResponseSpec:
        rel = re.sub(r"^/v1/", "", req.path)
        loc_match = _LOC_SEGMENT_RE.match(rel)
        if loc_match and loc_match.group(1).lower() in NON_REGIONAL_LOCATIONS:
            return _err(400, f"Non-regional location '{loc_match.group(1)}' is not supported.", "INVALID_ARGUMENT")
        if "/operations/" in rel:
            return resp(200, dict(self.workflow_ops.get(rel, {"name": rel, "done": True})))
        if req.method == "GET" and "/workflows/" in rel:
            return self._lookup(self.workflows, rel)
        if req.method in ("POST", "PATCH"):
            name = f"{rel}/{req.params.get('workflowId', '')}" if req.method == "POST" else rel
            self.workflows[name] = {**(self.workflows.get(name) or {}), **(req.json or {}), "name": name, "state": "ACTIVE"}
            op = f"{name.split('/workflows/')[0]}/operations/op-{name.rsplit('/', 1)[-1]}"
            self.workflow_ops.setdefault(op, {"name": op, "done": True})
            return resp(200, {"name": op, "done": False})
        return resp(404, {})

    def _executions(self, req: RecordedRequest) -> HttpResponseSpec:
        if req.method != "POST" or not req.path.endswith("/executions"):
            return resp(404, {})
        arg = (req.json or {}).get("argument")
        if not isinstance(arg, str):
            return _err(400, "argument must be a JSON-encoded string")
        rec = {"name": f"{re.sub(r'^/v1/', '', req.path)}/exec-{len(self.workflow_executions) + 1}", "state": "ACTIVE", "argument": json.loads(arg)}
        self.workflow_executions.append(rec)
        return resp(200, rec)

    def _scheduler(self, req: RecordedRequest) -> HttpResponseSpec:
        rel = re.sub(r"^/v1/", "", req.path)
        if re.match(r"^projects/[^/]+/locations/[^/]+$", rel):
            loc = rel.rsplit("/", 1)[-1]
            return resp(200, {"locationId": loc}) if loc in self.scheduler_locations else _err(404, "Unsupported location")
        if req.method == "POST" and rel.endswith(":resume"):
            name = rel[: -len(":resume")]
            if name not in self.scheduler_jobs:
                return resp(404, {})
            self.scheduler_jobs[name]["state"] = "ENABLED"
            return resp(200, dict(self.scheduler_jobs[name]))
        if req.method == "GET" and "/jobs/" in rel:
            return self._lookup(self.scheduler_jobs, rel)
        if req.method == "POST" and rel.endswith("/jobs"):
            job = {**(req.json or {}), "state": "ENABLED"}
            self.scheduler_jobs[job["name"]] = job
            return resp(200, dict(job))
        if req.method == "PATCH" and rel in self.scheduler_jobs:
            prev = self.scheduler_jobs[rel].get("state", "ENABLED")
            self.scheduler_jobs[rel] = {**self.scheduler_jobs[rel], **(req.json or {}), "state": prev}
            return resp(200, dict(self.scheduler_jobs[rel]))
        return resp(404, {})


class FakeGcpServer:
    """Real localhost TCP HTTP server wrapping FakeGcpState."""

    def __init__(self) -> None:
        self.state = FakeGcpState()
        state = self.state

        class _Handler(BaseHTTPRequestHandler):
            def _dispatch(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or "0")).decode("utf-8")
                p = urlparse(self.path)
                host, api_path = (p.path.lstrip("/").split("/", 1) + [""])[:2]
                api_path = f"/{api_path}"
                try:
                    js = json.loads(raw) if raw else None
                except ValueError:
                    js = None
                rec = RecordedRequest(
                    self.command, host, api_path,
                    f"https://{host}{api_path}" + (f"?{p.query}" if p.query else ""),
                    {k: v[0] for k, v in parse_qs(p.query, keep_blank_values=True).items() if v},
                    raw, js, dict(self.headers.items()),
                )
                spec = state.handle(rec)
                data = (json.dumps(spec.json_body) if spec.json_body is not None else (spec.text_body or "")).encode("utf-8")
                self.send_response(spec.status_code)
                self.send_header("Content-Type", "application/json" if spec.json_body is not None else "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = _dispatch

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class FakeGcpTestCase(unittest.TestCase):
    """Base TestCase wiring ChaosAgent DI hooks to the local TCP FakeGcpServer."""

    _server: FakeGcpServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._server = FakeGcpServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._server.close()
        super().tearDownClass()

    def setUp(self) -> None:
        super().setUp()
        self.gcp = self._server.state
        self.gcp.reset()
        self._session = RedirectingSession(self._server.base_url)
        self._env_cm = env_vars(CHAOS_POLL_DELAY_SECONDS="0")
        self._env_cm.__enter__()
        self._di_cm = override_client_providers(session_provider=lambda: self._session, sdk_client_provider=self.gcp.build_sdk_client)
        self._di_cm.__enter__()

    def tearDown(self) -> None:
        self._di_cm.__exit__(None, None, None)
        self._env_cm.__exit__(None, None, None)
        self._session.close()
        super().tearDown()
