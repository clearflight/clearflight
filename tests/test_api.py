"""API tests: unified error envelope / pagination / lifecycle / ops endpoints / rate limiting and audit."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import (  # noqa: E402
    SETTINGS, repos, wait_until, write_component, write_workflow,
    )

from clearflight.api.app import create_app  # noqa: E402
from clearflight.migrations import LATEST_VERSION  # noqa: E402
from clearflight.repositories import bootstrap  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

SIMPLE = """
name: api-simple
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo hi"}}
      - {name: out,  module: copy, args: {dest: "dist/hello.txt", content: "hello"}}
    artifacts: ["dist/*.txt"]
  - name: test
    needs: [build]
    steps:
      - {name: check, module: command, args: {cmd: "cat dist/hello.txt"}}
"""

SLOW = """
name: api-slow
stages:
  - name: sleep
    steps:
      - {name: nap, module: shell, args: {cmd: "sleep 20"}}
"""

# The component registry is database driven (3.1.0+): these are seeded through
# the service, then read via the API
COMPONENT = """
name: api-comp
display: API component
default_version: "1.0.0"
pipelines:
  - name: api-simple
    env: staging
    params: {deploy_target: staging}
  - name: api-simple
    env: prod
    params: {deploy_target: prod}
"""

SLOW_COMPONENT = """
name: api-slow-comp
default_version: "0.1.0"
pipelines:
  - name: api-slow
    env: dev
"""

write_component(COMPONENT, name="api-comp")
write_component(SLOW_COMPONENT, name="api-slow-comp")


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(SIMPLE, name="api-simple")
        write_workflow(SLOW, name="api-slow")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()  # triggers lifespan (bootstrap / reconcile / cleanup thread)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            # lifespan calls reset_repositories(), rebuild the pool here for later tests
            bootstrap(SETTINGS)

    # ---------------------------------------------------------------- helpers

    def get(self, path, **kw):
        return self.client.get(path, **kw)

    def _start_run(self, workflow: str = "api-simple") -> str:
        r = self.client.post("/api/v1/runs", json={"workflow": workflow, "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    @staticmethod
    def terminal(run_id: str):
        def _check():
            run = repos().runs.get(run_id)
            return run["status"] if run and run["status"] not in ("pending", "running") else None
        return _check


class TestBasics(ApiTestCase):
    def test_ping_and_index(self):
        r = self.get("/api/v1/ping")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["pong"])

        r = self.get("/api")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["docs"].endswith("/api/docs"))

    def test_request_id_header(self):
        r = self.get("/api/v1/ping")
        self.assertTrue(r.headers.get("x-request-id"), "Every response should carry a request-id")

    def test_health_ready_info(self):
        h = self.get("/api/v1/system/health").json()
        self.assertEqual(h["status"], "ok")

        ready = self.get("/api/v1/system/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertTrue(ready.json()["ready"])

        info = self.get("/api/v1/system/info").json()
        self.assertEqual(info["backend"]["effective"], "local")
        self.assertEqual(info["database"]["schema_version"], LATEST_VERSION)
        # 3.3.0: /system/info is the boot handshake -- one shape for every caller, no inventory
        self.assertNotIn("retention_days", info["settings"])
        self.assertNotIn("pool", info["database"])
        # Where the token signing key comes from is how a replica mismatch is diagnosed; the key
        # itself must never appear.
        self.assertIn(info["settings"]["client_token_key_source"],
                      ("env", "file", "generated"))

        inv = self.get("/api/v1/system/inventory").json()   # anonymous on an empty DB is admin
        self.assertIn("retention_days", inv["settings"])
        self.assertIn("pool", inv["database"])

    def test_tools_probe_for_the_tools_block(self):
        body = self.get("/api/v1/system/tools").json()
        self.assertTrue(any(d["path"] == "/usr/bin" for d in body["directories"]))
        for item in body["tools"]:
            self.assertTrue(item["path"].startswith("/"), item)
            self.assertEqual(set(item), {"name", "path", "version", "runnable", "reason"})
            self.assertIsInstance(item["runnable"], bool)

    def test_not_found_envelope(self):
        r = self.get("/api/v1/runs/abcdefabcdef")
        self.assertEqual(r.status_code, 404)
        body = r.json()
        self.assertEqual(body["error"]["code"], "not_found")
        self.assertIn("message", body["error"])
        self.assertTrue(body["request_id"])

    def test_illegal_run_id_rejected(self):
        # An id that cannot exist is "not here", not "your request is broken": clients
        # branch on the class, and a mistyped link must not look like a client bug
        # (BB-215-03).
        r = self.get("/api/v1/runs/not_a_valid_id")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "not_found")
        self.assertIn("No such run", r.json()["error"]["message"])

    def test_validation_error_envelope(self):
        r = self.client.post("/api/v1/runs", json={"workflow": "x", "params": 123})
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertEqual(body["error"]["code"], "validation_error")
        self.assertTrue(body["error"]["details"]["errors"])

    def test_openapi_available(self):
        r = self.get("/api/openapi.json")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/api/v1/runs", r.json()["paths"])


class TestWorkflows(ApiTestCase):
    def test_list_contains_written_workflow(self):
        items = self.get("/api/v1/workflows").json()
        names = [w["name"] for w in items]
        self.assertIn("api-simple", names)

    def test_validate_ok(self):
        r = self.client.post("/api/v1/workflows/validate",
                             json={"content": "name: v\nstages:\n"
                                   "  - name: a\n    steps:\n"
                                   "      - {name: s, module: debug}\n"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["valid"], r.json().get("errors"))
        self.assertIn("stages", r.json()["workflow"])

    def test_validate_bad(self):
        r = self.client.post("/api/v1/workflows/validate",
                             json={"content": "name: v\nstages:\n"
                                   "  - name: a\n    steps:\n"
                                   "      - {name: s}\n"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["valid"])
        self.assertTrue(r.json()["errors"])

    def test_logs_download_full(self):
        """UI-P2-2: the log export endpoint is complete and is not truncated by the /logs limit."""
        r = self.client.post("/api/v1/runs", json={"workflow": "api-simple", "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        run_id = r.json()["id"]
        wait_until(self.terminal(run_id), timeout=30)

        full = self.get(f"/api/v1/runs/{run_id}/logs/download")
        self.assertEqual(full.status_code, 200)
        self.assertIn("attachment", full.headers.get("content-disposition", ""))
        self.assertIn(f"{run_id}.log", full.headers.get("content-disposition", ""))
        lines = [ln for ln in full.text.splitlines() if ln.strip()]
        self.assertTrue(lines, "Exported content should not be empty")
        # plain-text line format: timestamp [level] ...
        self.assertIn("[info]", lines[0])

        # use a tiny limit to prove the export does not reuse the truncated /logs result
        limited = self.get(f"/api/v1/runs/{run_id}/logs?limit=1").json()["items"]
        self.assertEqual(len(limited), 1)
        self.assertGreaterEqual(len(lines), len(limited))

        # jsonl mode: every line is valid JSON
        js = self.get(f"/api/v1/runs/{run_id}/logs/download?fmt=jsonl")
        self.assertEqual(js.status_code, 200)
        self.assertIn("ndjson", js.headers.get("content-type", ""))
        for ln in [x for x in js.text.splitlines() if x.strip()]:
            self.assertIn("message", json.loads(ln))

    def test_logs_download_bad_fmt(self):
        r = self.client.post("/api/v1/runs", json={"workflow": "api-simple", "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        run_id = r.json()["id"]
        wait_until(self.terminal(run_id), timeout=30)
        bad = self.get(f"/api/v1/runs/{run_id}/logs/download?fmt=xml")
        self.assertEqual(bad.status_code, 400)

    def test_workflow_not_found(self):
        r = self.get("/api/v1/workflows/nope-no-such")
        self.assertEqual(r.status_code, 404)


class TestRunLifecycle(ApiTestCase):
    def test_create_then_finish_then_delete(self):
        r = self.client.post("/api/v1/runs", json={"workflow": "api-simple", "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        run_id = r.json()["id"]

        status = wait_until(self.terminal(run_id), timeout=30)
        self.assertEqual(status, "success")

        detail = self.get(f"/api/v1/runs/{run_id}").json()
        self.assertEqual(detail["status"], "success")
        self.assertEqual([s["name"] for s in detail["stages"]], ["build", "test"])
        self.assertTrue(detail["artifacts"], "The build stage should collect dist/hello.txt")

        logs = self.get(f"/api/v1/runs/{run_id}/logs").json()
        self.assertTrue(logs["items"])

        arts = self.get(f"/api/v1/runs/{run_id}/artifacts").json()
        self.assertTrue(arts)
        prev = self.get(
            f"/api/v1/runs/{run_id}/artifacts/preview?path={arts[0]['rel_path']}").json()
        self.assertIn("content", prev)

        dl = self.get(f"/api/v1/runs/{run_id}/artifacts/download?path={arts[0]['rel_path']}")
        self.assertEqual(dl.status_code, 200)
        self.assertIn("hello", dl.text)

        # a finished run cannot be canceled
        cancel = self.client.post(f"/api/v1/runs/{run_id}/cancel")
        self.assertEqual(cancel.status_code, 409)
        self.assertEqual(cancel.json()["error"]["code"], "conflict")

        dele = self.client.delete(f"/api/v1/runs/{run_id}")
        self.assertEqual(dele.status_code, 200)
        self.assertTrue(dele.json()["deleted"])

        gone = self.get(f"/api/v1/runs/{run_id}")
        self.assertEqual(gone.status_code, 404)

    def test_cancel_running(self):
        r = self.client.post("/api/v1/runs", json={"workflow": "api-slow"})
        self.assertEqual(r.status_code, 201, r.text)
        run_id = r.json()["id"]

        wait_until(lambda: repos().runs.get(run_id)["status"] == "running"
                   if repos().runs.get(run_id) else None, timeout=20)

        cancel = self.client.post(f"/api/v1/runs/{run_id}/cancel")
        self.assertEqual(cancel.status_code, 200)

        status = wait_until(self.terminal(run_id), timeout=30)
        self.assertEqual(status, "canceled")
        detail = self.get(f"/api/v1/runs/{run_id}").json()
        self.assertIn("canceled", detail["message"] or "")

        # deletion is not allowed while running
        self.client.delete(f"/api/v1/runs/{run_id}")  # deletable once terminal
        self.assertEqual(self.get(f"/api/v1/runs/{run_id}").status_code, 404)

    def test_pagination(self):
        first = self.get("/api/v1/runs?limit=2").json()
        self.assertLessEqual(len(first["items"]), 2)
        if first["has_more"]:
            second = self.get(f"/api/v1/runs?limit=2&cursor={first['next_cursor']}").json()
            ids1 = {i["id"] for i in first["items"]}
            ids2 = {i["id"] for i in second["items"]}
            self.assertFalse(ids1 & ids2, "Cursor pagination must not duplicate rows")

    def test_stats(self):
        stats = self.get("/api/v1/runs/stats").json()
        self.assertIn("counts", stats)
        self.assertIn("success_rate", stats)

    def test_stats_count_the_asked_application_only(self):
        """The cards above the list must count what the list shows.

        `status_counts()` has a repository-level default of `default`, and `RunService.stats()`
        called it with no argument: a tenant's page said "total 0" above five of its own runs —
        the same shape as the credentials page's "plaintext -1" (UI-06, 2.5.0).
        """
        r = self.client.post("/api/v1/applications", json={"id": "790000000000900",
                                                           "name": "stats-tenant"})
        self.assertIn(r.status_code, (200, 201), r.text)
        other = {"X-Application-Id": "790000000000900"}

        run_id = self._start_run("api-simple")
        wait_until(self.terminal(run_id), timeout=30)

        mine = self.get("/api/v1/runs/stats").json()
        self.assertGreaterEqual(mine["total"], 1, "the default tenant lost its own runs")
        listed = self.get("/api/v1/runs?limit=100").json()["items"]
        if mine["total"] <= 100:          # the class shares one database, others add runs too
            self.assertEqual(mine["total"], len(listed),
                             "the run counter and the run list disagree")

        empty = self.get("/api/v1/runs/stats", headers=other).json()
        self.assertEqual(empty["total"], 0,
                         f"a fresh tenant sees someone else's run count: {empty}")
        self.assertEqual(empty["counts"], {}, f"counts are not scoped: {empty['counts']}")
        self.assertEqual(self.get("/api/v1/runs", headers=other).json()["items"], [],
                         "another tenant's run leaked into the list")


class TestOps(ApiTestCase):
    def test_metrics_json_and_prometheus(self):
        run_id = self._start_run("api-simple")
        wait_until(self.terminal(run_id), timeout=30)

        js = self.get("/api/v1/system/metrics").json()
        self.assertIn("counters", js)
        self.assertTrue(any(k.startswith("runs_submitted") for k in js["counters"]),
                        list(js["counters"])[:5])
        self.assertTrue(any(k.startswith("steps_executed") for k in js["counters"]))

        txt = self.get("/api/v1/system/metrics?format=prometheus").text
        self.assertIn("clearflight_runs_submitted", txt)
        self.assertIn("clearflight_http_requests", txt)

    def test_cleanup_status_and_dry_run(self):
        st = self.get("/api/v1/system/cleanup/status").json()
        self.assertIn("plan", st)

        dry = self.client.post("/api/v1/system/cleanup?dry_run=true").json()
        self.assertTrue(dry["dry_run"])

    def test_audit_records(self):
        run_id = self._start_run("api-simple")
        wait_until(self.terminal(run_id), timeout=30)
        audit = self.get("/api/v1/system/audit").json()
        self.assertTrue(audit["items"])
        actions = {a["action"] for a in audit["items"]}
        self.assertIn("run.create", actions)
        self.assertIn("POST /api/v1/runs", actions)
        filtered = self.get(f"/api/v1/system/audit?target_id={run_id}").json()
        self.assertTrue(all(i["target_id"] == run_id for i in filtered["items"]))

    def test_db_maintain(self):
        r = self.client.post("/api/v1/system/db/maintain")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    def test_events_stats(self):
        r = self.get("/api/v1/system/events/stats")
        self.assertEqual(r.status_code, 200)
        self.assertIn("runs", r.json())


class TestComponentsApi(ApiTestCase):
    def test_list_includes_component(self):
        items = self.get("/api/v1/components").json()
        comp = next((c for c in items if c["name"] == "api-comp"), None)
        self.assertIsNotNone(comp, f"component not found: {[c['name'] for c in items]}")
        self.assertEqual(comp["display"], "API component")
        self.assertEqual(comp["default_version"], "1.0.0")
        self.assertEqual(len(comp["pipelines"]), 2)
        self.assertIn("last_version", comp)
        self.assertIn("next_version", comp)

    def test_component_not_found(self):
        r = self.get("/api/v1/components/no-such-component")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "not_found")

    def test_next_version_endpoint(self):
        r = self.get("/api/v1/components/api-comp/next-version?env=prod")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["component"], "api-comp")
        self.assertEqual(body["env"], "prod")
        self.assertTrue(body["next"])
        self.assertEqual(body["default_version"], "1.0.0")
        self.assertEqual(len(body["pipelines"]), 2)

    def test_file_version_endpoint(self):
        r = self.get("/api/v1/components/api-comp/file-version?branch=main")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["component"], "api-comp")
        self.assertFalse(body["ok"], body)
        self.assertIn(body["error"], ("no_repo", "no_file"))


class TestReleasesApi(ApiTestCase):
    def _create(self, **payload):
        body = {"component": "api-comp", "env": "staging"}
        body.update(payload)
        return self.client.post("/api/v1/releases", json=body)

    def test_stats_endpoint(self):
        stats = self.get("/api/v1/releases/stats").json()
        for key in ("counts", "active", "total", "success_rate", "components"):
            self.assertIn(key, stats)

    def test_create_then_list_then_delete(self):
        r = self._create(version="1.0.0")
        self.assertEqual(r.status_code, 201, r.text)
        rel = r.json()
        self.assertEqual(rel["component"], "api-comp")
        self.assertEqual(rel["version"], "1.0.0")
        self.assertEqual(rel["env"], "staging")
        self.assertTrue(rel["run_id"])

        # ledger fields are injected with the highest priority, params cannot override them
        self.assertEqual(rel["params"]["version"], "1.0.0")
        self.assertEqual(rel["params"]["component"], "api-comp")
        self.assertEqual(rel["params"]["env"], "staging")
        self.assertEqual(rel["params"]["deploy_target"], "staging")

        status = wait_until(self.terminal(rel["run_id"]), timeout=30)
        self.assertEqual(status, "success")

        detail = self.get(f"/api/v1/releases/{rel['id']}").json()
        self.assertEqual(detail["status"], "success")
        self.assertTrue(detail["stages"])
        self.assertIsNotNone(detail["run"])

        listed = self.get("/api/v1/releases?component=api-comp").json()
        self.assertTrue(any(i["id"] == rel["id"] for i in listed["items"]))

        logs = self.get(f"/api/v1/releases/{rel['id']}/logs").json()
        self.assertTrue(logs["items"])

        # The release ledger is an audit record: there is no delete endpoint, only cancel.
        dele = self.client.delete(f"/api/v1/releases/{rel['id']}")
        self.assertEqual(dele.status_code, 405, dele.text)
        self.assertEqual(self.get(f"/api/v1/releases/{rel['id']}").status_code, 200)

    def test_version_defaults_and_conflict(self):
        first = self._create()
        self.assertEqual(first.status_code, 201, first.text)
        self.assertTrue(first.json()["version"])
        wait_until(self.terminal(first.json()["run_id"]), timeout=30)

        dup = self._create(version=first.json()["version"])
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(dup.json()["error"]["code"], "conflict")

        # No cleanup: the release ledger has no delete endpoint (kept so this case also
        # exercises paths other than 405)

    def test_unknown_component(self):
        r = self.client.post("/api/v1/releases", json={"component": "nope", "version": "1.0.0"})
        self.assertEqual(r.status_code, 404)

    def test_unknown_env(self):
        r = self._create(env="no-such-env")
        self.assertEqual(r.status_code, 400)

    def test_extra_field_rejected(self):
        r = self._create(bogus=1)
        self.assertEqual(r.status_code, 422)

    def test_illegal_release_id(self):
        # Same 404 for a well-formed but unknown id and for a value that cannot be an id;
        # the message names a release, not a run_id (BB-215-03).
        r = self.get("/api/v1/releases/not_a_valid_id")
        self.assertEqual(r.status_code, 404)
        self.assertIn("No such release", r.json()["error"]["message"])
        self.assertEqual(self.get("/api/v1/releases/abcdefabcdef").status_code, 404)

    def test_cancel_running_release(self):
        r = self.client.post("/api/v1/releases",
                             json={"component": "api-slow-comp", "env": "dev"})
        self.assertEqual(r.status_code, 201, r.text)
        rel = r.json()
        try:
            wait_until(lambda: repos().runs.get(rel["run_id"])["status"] == "running",
                       timeout=20, interval=0.1)
            cancel = self.client.post(f"/api/v1/releases/{rel['id']}/cancel")
            self.assertEqual(cancel.status_code, 200)
            self.assertEqual(
                wait_until(self.terminal(rel["run_id"]), timeout=30), "canceled")
        finally:
            pass


class TestAuth(unittest.TestCase):
    """With a token configured the Bearer header must be checked, without one access is open."""

    def test_token_required(self):
        from clearflight.core.config import Settings
        from clearflight.api.app import create_app
        from fastapi.testclient import TestClient

        settings = Settings(auth_token="s3cret", data_dir=SETTINGS.data_dir,
                            workflow_dirs=SETTINGS.workflow_dirs,
                            log_dir=SETTINGS.logs_dir, cleanup_enabled=False)
        app = create_app(settings)
        with TestClient(app) as c:
            denied = c.get("/api/v1/runs")
            self.assertEqual(denied.status_code, 401)
            self.assertEqual(denied.json()["error"]["code"], "unauthorized")

            wrong = c.get("/api/v1/runs", headers={"Authorization": "Bearer nope"})
            self.assertEqual(wrong.status_code, 401)

            ok = c.get("/api/v1/runs", headers={"Authorization": "Bearer s3cret"})
            self.assertEqual(ok.status_code, 200)

            # the probe skips auth so container health checks work
            self.assertEqual(c.get("/api/v1/system/health").status_code, 200)
        bootstrap(SETTINGS)


def _function_body(src: str, name: str) -> str:
    """Extract the body of `function <name>(...) { ... }` by matching braces.

    There is no reliable way to split this string in JS: `split` depends on the separator
    appearing exactly where expected and often drags in hundreds of unrelated lines.
    """
    start = src.index(f"function {name}(")
    brace = src.index("{", start)
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"unbalanced braces in {name}")


class TestFrontendShell(unittest.TestCase):
    """Front-end shell conventions (no build step, no front-end test runner, so static
    assertions guard against regressions here).

    Background: buildShell() in app.js rebuilds the shell with mount(document.body, ...),
    and mount clears before inserting, which wipes the toast / modal hosts that initToasts()
    attached to body earlier — the toast then hangs on a detached node and neither errors
    nor shows up (the symptom is "saving failed with no message at all").
    """

    JS = Path(__file__).resolve().parent.parent / "web" / "js" / "components.js"

    def test_floating_hosts_survive_body_remount(self):
        src = self.JS.read_text(encoding="utf-8")
        self.assertIn("function ensureHost", src)
        # a detached host must be rebuilt, not "reused because we still hold a reference"
        self.assertIn("current.isConnected", src)
        self.assertIn("!toastHost.isConnected", src)
        self.assertIn("!modalHost.isConnected", src)

    def test_app_switch_does_not_hard_reload(self):
        """UI-P2-8: switching application only swaps X-Application-ID and refetches data, no full
        page reload.

        Keeping location.reload as a fallback for "the callback was not injected" is fine,
        but the main path must be reloadApp (otherwise users see a blank page again).
        """
        js_dir = Path(__file__).resolve().parent.parent / "web" / "js"
        app_src = (js_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn("export async function reloadApp", app_src)
        self.assertIn("resetAppScopedState", app_src)
        self.assertIn("setAppSwitcher(reloadApp)", app_src)
        # The switcher itself must not hard-reload.
        # Take the body by brace matching — an earlier version split on "function paint",
        # but that function sits hundreds of lines later, so the slice covered the whole
        # file (the test fooled itself).
        switcher = _function_body(app_src, "appSwitcher")
        self.assertNotIn("location.reload", switcher)
        self.assertIn("reloadApp", switcher)

        apps_src = (js_dir / "pages" / "applications.js").read_text(encoding="utf-8")
        self.assertIn("requestReload({", apps_src)
        # switchTo's fallback branch must check the callback exists before reloading
        # (openMembers also uses requestReload, but it switches the application before
        # routing, so no reload is needed)
        switch_src = apps_src.split("function switchTo(a) {")[1].split("function openRegister")[0]
        self.assertIn("if (requestReload) {", switch_src)
        self.assertIn("location.reload", switch_src)


# ---------------------------------------------------------------- component <-> pipeline binding

PIPE_WF_A = """
name: pipe-wf-a
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo a"}}
"""

PIPE_WF_B = """
name: pipe-wf-b
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo b"}}
"""

# Deliberately has comments, flow-style tags and a quoted default_version: write-back must not lose them
PIPE_COMPONENT = """# file header comment
name: pipe-comp    # component name
display: binding test
tags: [x, y]
default_version: "1.2.3"

# bindings section
pipelines:
  - name: pipe-wf-a
    env: staging    # staging
    display: staging release
    params: {deploy_target: staging}
"""


class TestComponentPipelines(ApiTestCase):
    """Maintaining component bindings online: PUT /components/{name}/pipelines.

    Bindings are rows, so every case reads the component back through the API; nothing is
    written to, or read from, a yml file any more.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        write_workflow(PIPE_WF_A, name="pipe-wf-a")
        write_workflow(PIPE_WF_B, name="pipe-wf-b")

    def setUp(self):
        # The same starting point for every case: one binding (pipe-wf-a / staging).
        write_component(PIPE_COMPONENT, name="pipe-comp")

    def put(self, pipelines, **kw):
        body = {"pipelines": pipelines}
        body.update(kw)
        return self.client.put("/api/v1/components/pipe-comp/pipelines", json=body)

    def detail(self):
        return self.get("/api/v1/components/pipe-comp").json()

    def binds(self):
        return [p["name"] for p in self.detail()["pipelines"]]

    # ---------------------------------------------------------------- cases

    def test_bind_success(self):
        r = self.put([
            {"name": "pipe-wf-b", "env": "staging", "display": "staging (edited)",
             "params": {"deploy_target": "staging2"}},
            {"name": "pipe-wf-a", "env": "prod"},
        ])
        self.assertEqual(r.status_code, 200, r.text)
        js = r.json()
        self.assertEqual(js["name"], "pipe-comp")
        self.assertTrue(js["mtime_ns"])

        detail = self.detail()
        self.assertEqual([p["env"] for p in detail["pipelines"]], ["staging", "prod"])
        self.assertEqual(detail["pipelines"][0]["name"], "pipe-wf-b")
        self.assertEqual(detail["pipelines"][0]["params"], {"deploy_target": "staging2"})

    def test_returns_mtime_for_optimistic_lock(self):
        before = self.detail()
        self.assertTrue(before["mtime_ns"])

    def test_workflow_must_exist(self):
        r = self.put([{"name": "no-such-workflow", "env": "staging"}])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("Workflow not found", r.json()["error"]["message"])
        self.assertEqual(self.binds(), ["pipe-wf-a"])  # nothing may be written

    def test_env_duplicate_allowed(self):
        """Two different workflows without a label both land on default, which is legal.

        This used to raise "duplicate environment" because env was treated as the unique key
        of a binding. The identity is now the id and env is only a label.
        """
        r = self.put([
            {"name": "pipe-wf-a", "env": "prod"},
            {"name": "pipe-wf-b", "env": "prod"},
            {"name": "pipe-wf-a"},          # no label -> default
        ])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual([p["env"] for p in body["pipelines"]], ["prod", "prod", "default"])
        ids = [p["id"] for p in body["pipelines"]]
        self.assertEqual(ids, ["p1", "p2", "p3"])
        self.assertEqual(len(set(ids)), 3)
        # ids are fixed once persisted, a re-read returns the same set
        self.assertEqual([p["id"] for p in self.detail()["pipelines"]], ["p1", "p2", "p3"])

    def test_duplicate_id_rejected(self):
        r = self.put([
            {"id": "same", "name": "pipe-wf-a"},
            {"id": "same", "name": "pipe-wf-b"},
        ])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("must be unique", r.json()["error"]["message"])
        self.assertEqual(self.binds(), ["pipe-wf-a"])

    # ---------------------------------------------------------------- default pipeline

    def test_default_flag_roundtrip(self):
        """default: true must be persisted and read back."""
        r = self.put([
            {"name": "pipe-wf-a", "env": "staging"},
            {"name": "pipe-wf-b", "env": "prod", "default": True},
        ])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual([p["env"] for p in body["pipelines"]], ["staging", "prod"])
        self.assertFalse(body["pipelines"][0]["default"])
        self.assertTrue(body["pipelines"][1]["default"])

        stored = self.detail()["pipelines"]
        self.assertTrue(stored[1]["default"])
        self.assertEqual(len([p for p in stored if p["default"]]), 1)

    def test_two_defaults_rejected(self):
        r = self.put([
            {"name": "pipe-wf-a", "env": "staging", "default": True},
            {"name": "pipe-wf-b", "env": "prod", "default": True},
        ])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("marked default", r.json()["error"]["message"])
        self.assertEqual(self.binds(), ["pipe-wf-a"])  # nothing written

    def test_put_default_pipeline(self):
        """The separate "set default" endpoint only flips the flag, it does not touch params / display."""
        self.put([
            {"name": "pipe-wf-a", "env": "staging", "display": "staging release",
             "params": {"deploy_target": "staging"}},
            {"name": "pipe-wf-b", "env": "prod"},
        ])
        r = self.client.put("/api/v1/components/pipe-comp/default-pipeline",
                            json={"pipeline": "pipe-wf-b", "env": "prod"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["changed"])
        self.assertTrue([p for p in body["pipelines"] if p["env"] == "prod"][0]["default"])
        # other fields are kept as they are
        staging = [p for p in body["pipelines"] if p["env"] == "staging"][0]
        self.assertEqual(staging["display"], "staging release")
        self.assertEqual(staging["params"], {"deploy_target": "staging"})
        self.assertFalse(staging["default"])

        self.assertEqual([p["env"] for p in self.detail()["pipelines"] if p["default"]], ["prod"])

    def test_put_default_pipeline_is_idempotent(self):
        """Already default means no write.

        mtime stays the same, so the optimistic lock the UI holds is not invalidated.
        """
        self.put([{"name": "pipe-wf-a", "env": "staging", "default": True}])
        before = self.detail()
        r = self.client.put("/api/v1/components/pipe-comp/default-pipeline",
                            json={"env": "staging"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["changed"])
        self.assertEqual(r.json()["mtime_ns"], before["mtime_ns"])

    def test_put_default_pipeline_unknown(self):
        r = self.client.put("/api/v1/components/pipe-comp/default-pipeline",
                            json={"env": "no-such-env"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("no matching workflow binding", r.json()["error"]["message"])

    def test_cannot_delete_last_binding(self):
        """A component with no binding cannot answer "what does releasing it run"."""
        r = self.put([])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("keep at least one", r.json()["error"]["message"])

    def test_name_or_path_required(self):
        """A body problem is a 422 naming the field, not a 400 from the service layer."""
        r = self.put([{"env": "prod"}])
        self.assertEqual(r.status_code, 422, r.text)
        body = r.json()
        self.assertEqual(body["error"]["code"], "validation_error")
        self.assertIn("name or path", str(body["error"]["details"]))

    def test_env_too_long(self):
        r = self.put([{"name": "pipe-wf-a", "env": "e" * 33}])
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("env must be at most 32 characters", r.json()["error"]["message"])

    def test_unknown_field_rejected(self):
        r = self.put([{"name": "pipe-wf-a", "env": "prod", "oops": 1}])
        self.assertEqual(r.status_code, 422, r.text)

    def test_mtime_conflict(self):
        r = self.put([{"name": "pipe-wf-a", "env": "prod"}], expected_mtime_ns="1")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("changed elsewhere", r.json()["error"]["message"])
        self.assertEqual(self.binds(), ["pipe-wf-a"])

    def test_mtime_match_passes(self):
        mtime = self.detail()["mtime_ns"]
        r = self.put([{"name": "pipe-wf-a", "env": "prod"}], expected_mtime_ns=mtime)
        self.assertEqual(r.status_code, 200, r.text)

    def test_mtime_is_string_not_number(self):
        """Nanoseconds are a 19-digit integer, beyond the JS safe integer range — sending a number
        gets truncated by JSON to ...xx00 and the optimistic lock never matches. It must
        round-trip as a string."""
        mtime = self.detail()["mtime_ns"]
        self.assertIsInstance(mtime, str)
        self.assertEqual(mtime, str(int(mtime)))  # restores to the same integer
        self.assertGreater(int(mtime), 10 ** 15)  # indeed beyond the 2^53 safe range

    def test_other_application_is_isolated(self):
        """A non-default application must not see, or edit, the default application's component."""
        app_id = "555555555555501"  # an application id must be 15 digits
        reg = self.client.post("/api/v1/applications", json={"id": app_id, "name": "pipeline application"})
        self.assertIn(reg.status_code, (200, 201, 409), reg.text)
        r = self.client.put("/api/v1/components/pipe-comp/pipelines",
                            json={"pipelines": [{"name": "pipe-wf-a", "env": "prod"}]},
                            headers={"X-Application-ID": app_id})
        self.assertEqual(r.status_code, 404, r.text)  # this application has no such component
        self.assertEqual(self.binds(), ["pipe-wf-a"])  # the default application is untouched

    def test_audit_recorded(self):
        self.put([{"name": "pipe-wf-a", "env": "prod"}])
        items = self.get("/api/v1/system/audit?target_id=pipe-comp").json()["items"]
        actions = [i["action"] for i in items]
        self.assertIn("component.pipelines.update", actions)

    def test_static_contract(self):
        """Write routes carry rate limiting and an actor, and the service has no file write path."""
        root = Path(__file__).resolve().parent.parent
        router = (root / "clearflight" / "api" / "routers" / "components.py").read_text(encoding="utf-8")
        chunk = router.split('@router.put("/{name}/pipelines"')[1].split("@router.get")[0]
        self.assertIn("rate_limit_write", chunk)
        self.assertIn("require_actor", chunk)

        svc = (root / "clearflight" / "services" / "components.py").read_text(encoding="utf-8")
        self.assertNotIn("os.replace", svc, "the registry no longer writes yml files")
        self.assertNotIn("_mirror", svc)
        self.assertNotIn("_maybe_import", svc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
