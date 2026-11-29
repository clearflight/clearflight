"""clearflight_sonar_gate module tests: pure functions + a real HTTP stub + failure/wait semantics.

No real SonarQube needed: `/api/qualitygates/project_status` is served by a local http.server.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import MODULE_DIR, SETTINGS  # noqa: E402

REAL = ROOT / "modules" / "clearflight_sonar_gate.py"


def _load():
    spec = importlib.util.spec_from_file_location("af_sonar_gate_under_test", str(REAL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GATE = _load()


def _ctx(workspace: str):
    from clearflight.backend_local import ExecContext
    return ExecContext(run_id="test-gate", workspace=workspace, timeout=60)


def _install():
    shutil.copyfile(REAL, MODULE_DIR / "clearflight_sonar_gate.py")
    from clearflight import modules
    modules.service(refresh=True)


class Handler(BaseHTTPRequestHandler):
    """Return project_status per path; `sequence` simulates the NONE -> OK delay."""

    status = "OK"
    sequence: list = []
    conditions = [
        {"metricKey": "new_coverage", "comparator": "LT",
         "errorThreshold": "80", "actualValue": "72.5", "status": "ERROR"},
        {"metricKey": "new_bugs", "comparator": "GT",
         "errorThreshold": "0", "actualValue": "0", "status": "OK"},
    ]
    seen_paths: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Handler.seen_paths.append(self.path)
        if not self.path.startswith("/api/qualitygates/project_status"):
            self.send_response(404)
            self.end_headers()
            return
        status = Handler.sequence.pop(0) if Handler.sequence else Handler.status
        body = {"projectStatus": {
            "status": status,
            "analysisId": "AN-1",
            "conditions": Handler.conditions if status != "NONE" else [],
        }}
        data = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _serve() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class TestPure(unittest.TestCase):
    def test_decide_failure(self):
        self.assertTrue(GATE.decide_failure("ERROR", "ERROR"))
        self.assertFalse(GATE.decide_failure("WARN", "ERROR"))
        self.assertTrue(GATE.decide_failure("WARN", "WARN"))
        self.assertFalse(GATE.decide_failure("ERROR", "NEVER"))
        self.assertFalse(GATE.decide_failure("NONE", "ERROR"))

    def test_gate_path_prefers_analysis(self):
        self.assertEqual(GATE.build_gate_path("svc", "main", "", "AN-1"),
                         "/api/qualitygates/project_status?analysisId=AN-1")
        p = GATE.build_gate_path("my svc", "feature/x", "", "")
        self.assertIn("projectKey=my%20svc", p)
        self.assertIn("branch=feature%2Fx", p)

    def test_gate_path_with_pull_request(self):
        p = GATE.build_gate_path("svc", "", "42", "")
        self.assertIn("pullRequest=42", p)

    def test_normalize_condition_types(self):
        c = GATE.normalize_condition({
            "metricKey": "new_coverage", "comparator": "LT",
            "errorThreshold": "80", "actualValue": "72.5", "status": "error"})
        self.assertEqual(c["metric"], "new_coverage")
        self.assertEqual(c["status"], "ERROR")
        self.assertEqual(c["actual"], 72.5)
        self.assertEqual(c["threshold"], 80)

    def test_summary_lists_failed_metrics(self):
        conds = GATE.collect_conditions({"conditions": Handler.conditions})
        text = GATE.summarize(conds)
        self.assertIn("new_coverage", text)
        self.assertIn("72.5", text)
        self.assertIn("80", text)

    def test_report_url_with_branch(self):
        self.assertEqual(
            GATE.build_report_url("https://h/", "svc", "main"),
            "https://h/dashboard?id=svc&branch=main")


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install()
        cls.srv = _serve()
        cls.host = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.ws = SETTINGS.data_dir.parent / "test_gate_ws"
        cls.ws.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Handler.status = "OK"
        Handler.sequence = []
        Handler.seen_paths = []

    def _run(self, **over):
        from clearflight import backend_local
        args = {"host_url": self.host, "token": "T0KEN", "project_key": "svc",
                "poll_interval": 1, "poll_timeout": 8}
        args.update(over)
        return backend_local.execute("clearflight_sonar_gate", args, _ctx(str(self.ws)))

    def test_ok_passes(self):
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertTrue(res.data["passed"])
        self.assertEqual(res.data["quality_gate_status"], "OK")

    def test_error_fails_with_condition_detail(self):
        Handler.status = "ERROR"
        res = self._run()
        self.assertTrue(res.failed)
        self.assertEqual(res.data["quality_gate_status"], "ERROR")
        self.assertEqual(len(res.data["failed_conditions"]), 1)
        self.assertEqual(res.data["failed_conditions"][0]["metric"], "new_coverage")
        self.assertIn("72.5", res.msg)
        self.assertIn("80", res.msg)

    def test_fail_on_never_does_not_fail(self):
        Handler.status = "ERROR"
        res = self._run(fail_on="NEVER")
        self.assertFalse(res.failed)
        self.assertFalse(res.data["passed"], "the gate itself is ERROR, passed should be false")
        self.assertFalse(res.data["blocked"], "the NEVER level must not block")

    def test_wait_false_returns_immediately_on_none(self):
        Handler.status = "NONE"
        res = self._run(wait=False)
        self.assertFalse(res.failed)
        self.assertEqual(res.data["quality_gate_status"], "NONE")
        self.assertEqual(res.data["conditions"], [])

    def test_polls_until_result_appears(self):
        Handler.sequence = ["NONE", "NONE", "OK"]
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["quality_gate_status"], "OK")
        self.assertGreaterEqual(len(Handler.seen_paths), 3)

    def test_token_never_leaks(self):
        res = self._run()
        self.assertNotIn("T0KEN", res.msg)
        self.assertNotIn("T0KEN", json.dumps(res.data, ensure_ascii=False))

    def test_check_mode_does_not_call_api(self):
        res = self._run(_ansible_check_mode=True)
        self.assertFalse(res.failed)
        self.assertEqual(Handler.seen_paths, [], "check_mode must not send requests")

    def test_missing_project_and_analysis_fails(self):
        res = self._run(project_key="", analysis_id="")
        self.assertTrue(res.failed)
        self.assertIn("project_key", res.msg)


if __name__ == "__main__":
    unittest.main()
