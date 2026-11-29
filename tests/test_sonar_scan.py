"""clearflight_sonar_scan module tests: pure functions / end to end (built-in executor) / quality
gate polling.

No real SonarQube needed: the scanner is replaced by a fake script and quality gate polling
uses a local http.server stub.
Matches test_modules.py: modules are discovered from a temp module_dir (the real module is
copied into it here).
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

# reuse the shared fixture: point CLEARFLIGHT_MODULE_DIRS etc. at a temp directory (same as the whole suite)
from _harness import MODULE_DIR, SETTINGS  # noqa: E402

MODULES_DIR = ROOT / "modules"
REAL_SONAR = MODULES_DIR / "clearflight_sonar_scan.py"


def _load_module():
    """Import modules/clearflight_sonar_scan.py as a plain module to unit test the pure functions."""
    spec = importlib.util.spec_from_file_location(
        "af_sonar_scan_under_test", str(REAL_SONAR))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SONAR = _load_module()


def _ctx(workspace: str, **kw):
    from clearflight.backend_local import ExecContext
    return ExecContext(run_id="test-sonar", workspace=workspace, timeout=60, **kw)


def _install_real_module() -> None:
    """Copy the real module into the temp module_dir and make the discovery service rescan."""
    shutil.copyfile(REAL_SONAR, MODULE_DIR / "clearflight_sonar_scan.py")
    from clearflight import modules
    modules.service(refresh=True)


def _write_fake_scanner(path: Path, task_id: str = "FAKE_TASK_1") -> None:
    """Write a fake sonar-scanner: it only prints the CE task id line and exits successfully."""
    script = (
        "#!/bin/sh\n"
        f"echo 'INFO: ANALYSIS SUCCESSFUL, you can browse http://h/dashboard?id=mykey'\n"
        f"echo 'INFO: More about the report processing at http://h/api/ce/task?id={task_id}'\n"
        "exit 0\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


class FakeSonarHandler(BaseHTTPRequestHandler):
    """Local stub: return CE task / quality gate JSON per path."""

    qg_status = "OK"  # class variable: tests change it to simulate WARN/ERROR

    def log_message(self, *a):  # keep quiet
        pass

    def do_GET(self):
        if self.path.startswith("/api/ce/task"):
            body = json.dumps({"task": {"status": "SUCCESS", "analysisId": "ANALYSIS_9"}})
        elif self.path.startswith("/api/qualitygates/project_status"):
            body = json.dumps({"projectStatus": {"status": self.qg_status}})
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_server() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeSonarHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class TestPureFunctions(unittest.TestCase):
    """No network: pure logic for command building / output parsing / gate decisions."""

    def test_build_args_contains_login(self):
        p = {
            "scanner_path": "sonar-scanner", "host_url": "https://h",
            "token": "SECRET", "project_key": "svc", "sources": "src",
            "organization": "org", "branch": "main",
            "properties": {"sonar.python.version": "3.11"}, "extra_args": ["--debug"],
        }
        args = SONAR._build_scanner_args(p)
        self.assertIn("sonar-scanner", args[0])
        self.assertIn("-Dsonar.login=SECRET", args)
        self.assertIn("-Dsonar.projectKey=svc", args)
        self.assertIn("-Dsonar.branch.name=main", args)
        self.assertIn("-Dsonar.python.version=3.11", args)
        self.assertIn("--debug", args)

    def test_log_args_masks_token(self):
        p = {"scanner_path": "sonar-scanner", "host_url": "https://h", "token": "SECRET",
             "project_key": "svc", "sources": ".", "organization": "", "branch": "",
             "properties": {}, "extra_args": []}
        logged = " ".join(SONAR._log_args(p))
        self.assertNotIn("SECRET", logged)
        self.assertIn("sonar.login=***", logged)

    def test_parse_ce_task_id(self):
        text = "INFO: More about the report processing at http://h/api/ce/task?id=ABC123_X\n"
        self.assertEqual(SONAR.parse_ce_task_id(text), "ABC123_X")
        self.assertEqual(SONAR.parse_ce_task_id("no task here"), "")

    def test_parse_dashboard_url(self):
        text = "you can browse http://h/dashboard?id=svc\n"
        self.assertIn("dashboard?id=svc", SONAR.parse_dashboard_url(text))

    def test_build_report_url(self):
        self.assertEqual(SONAR.build_report_url("https://h/", "svc"),
                         "https://h/dashboard?id=svc")
        self.assertEqual(SONAR.build_report_url("https://h", "svc", "main"),
                         "https://h/dashboard?id=svc&branch=main")

    def test_decide_failure_matrix(self):
        # ERROR threshold
        self.assertTrue(SONAR.decide_failure("ERROR", "ERROR"))
        self.assertFalse(SONAR.decide_failure("WARN", "ERROR"))
        self.assertFalse(SONAR.decide_failure("OK", "ERROR"))
        # WARN threshold
        self.assertTrue(SONAR.decide_failure("WARN", "WARN"))
        self.assertTrue(SONAR.decide_failure("ERROR", "WARN"))
        self.assertFalse(SONAR.decide_failure("OK", "WARN"))
        # NEVER
        self.assertFalse(SONAR.decide_failure("ERROR", "NEVER"))
        self.assertFalse(SONAR.decide_failure("WARN", "NEVER"))


class TestEndToEnd(unittest.TestCase):
    """Run the module file through the built-in executor: fake scanner + network only when wait."""

    def setUp(self) -> None:
        _install_real_module()
        self.ws = SETTINGS.data_dir.parent / "test_sonar_ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.scanner = self.ws / "fake-scanner.sh"
        _write_fake_scanner(self.scanner)

    def _base_args(self, **over):
        a = {
            "host_url": "https://h.example.com", "token": "T0KEN",
            "project_key": "svc", "scanner_path": str(self.scanner),
        }
        a.update(over)
        return a

    def test_wait_false_returns_task_id_no_poll(self):
        from clearflight import backend_local
        res = backend_local.execute("clearflight_sonar_scan",
                                    self._base_args(wait=False), _ctx(str(self.ws)))
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["ce_status"], "SUBMITTED")
        self.assertEqual(res.data["task_id"], "FAKE_TASK_1")
        self.assertEqual(res.data["quality_gate_status"], "NONE")
        # value-type artifact: report_url is directly usable
        self.assertEqual(res.data["report_url"],
                         "https://h.example.com/dashboard?id=svc")

    def test_token_never_leaks(self):
        from clearflight import backend_local
        res = backend_local.execute("clearflight_sonar_scan",
                                    self._base_args(wait=False), _ctx(str(self.ws)))
        self.assertNotIn("T0KEN", res.msg)
        self.assertNotIn("T0KEN", json.dumps(res.data, ensure_ascii=False))
        self.assertNotIn("token", res.data)

    def test_check_mode_no_scanner_run(self):
        from clearflight import backend_local
        res = backend_local.execute(
            "clearflight_sonar_scan",
            self._base_args(wait=True, _ansible_check_mode=True),
            _ctx(str(self.ws), variables={"ansible_check_mode": True}),
        )
        self.assertFalse(res.failed, res.msg)
        self.assertIn("[check]", res.msg)
        self.assertEqual(res.data["quality_gate_status"], "NONE")
        self.assertEqual(res.data["report_url"],
                         "https://h.example.com/dashboard?id=svc")

    def test_quality_gate_ok_polls_localhost(self):
        from clearflight import backend_local
        srv = _start_server()
        try:
            port = srv.server_address[1]
            FakeSonarHandler.qg_status = "OK"
            res = backend_local.execute(
                "clearflight_sonar_scan",
                self._base_args(wait=True, host_url=f"http://127.0.0.1:{port}"),
                _ctx(str(self.ws)),
            )
        finally:
            srv.shutdown()
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["ce_status"], "SUCCESS")
        self.assertEqual(res.data["quality_gate_status"], "OK")
        self.assertEqual(res.data["analysis_id"], "ANALYSIS_9")

    def test_quality_gate_error_fails(self):
        from clearflight import backend_local
        srv = _start_server()
        try:
            port = srv.server_address[1]
            FakeSonarHandler.qg_status = "ERROR"
            res = backend_local.execute(
                "clearflight_sonar_scan",
                self._base_args(wait=True, host_url=f"http://127.0.0.1:{port}"),
                _ctx(str(self.ws)),
            )
        finally:
            srv.shutdown()
        self.assertTrue(res.failed, res.msg)
        self.assertEqual(res.data["quality_gate_status"], "ERROR")
        self.assertIn("Quality gate failed", res.msg)

    def test_scanner_missing_fails(self):
        from clearflight import backend_local
        res = backend_local.execute(
            "clearflight_sonar_scan",
            self._base_args(wait=False, scanner_path="/no/such/scanner"),
            _ctx(str(self.ws)),
        )
        self.assertTrue(res.failed)
        self.assertEqual(res.data.get("scanner_rc"), 127)


if __name__ == "__main__":
    unittest.main()
