"""clearflight_jenkins_log_extract module tests: matching rules, sources, failure modes.

No real Jenkins needed: a local http.server serves `consoleText` and records requests.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import MODULE_DIR  # noqa: E402

REAL = ROOT / "modules" / "clearflight_jenkins_log_extract.py"
JOB = "platform/payments/service"


def _load():
    spec = importlib.util.spec_from_file_location("af_log_extract_under_test", str(REAL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LE = _load()

S: dict = {}


def _reset() -> None:
    S.clear()
    S.update({
        "console": "building\npurl=pkg:maven/com.example/demo@1.2.3\nFinished: SUCCESS\n",
        "status": 200,
        "requests": [],
    })


def _ctx(workspace: str):
    from clearflight.backend_local import ExecContext
    return ExecContext(run_id="test-log-extract", workspace=workspace, timeout=120)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        S["requests"].append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        if self.path.endswith("/consoleText"):
            if S["status"] != 200:
                body = json.dumps({"message": "nope"}).encode("utf-8")
                self.send_response(S["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = S["console"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'{"message":"not found"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _install() -> None:
    shutil.copyfile(REAL, MODULE_DIR / "clearflight_jenkins_log_extract.py")
    from clearflight import modules
    modules.service(refresh=True)


class TestPure(unittest.TestCase):
    def test_auto_matches_separators_json_and_case(self):
        log = "\n".join([
            "\x1b[32m[INFO]\x1b[0m starting",
            "purl=pkg:maven/com.example/demo@1.2.3",
            '"purl": "pkg:npm/@scope/pkg@2.0.0"',
            "PURL: pkg:generic/other@9.9.9",
            "version = 1.4.0, extra",
        ])
        specs = LE.normalize_keywords(["purl", "version"])
        stats, count = LE.extract_from_lines(log.splitlines(), specs)
        shaped = LE.build_results(specs, stats)
        self.assertEqual(count, 5)
        self.assertEqual(shaped["counts"]["purl"], 3)
        self.assertEqual(shaped["values"]["purl"], "pkg:generic/other@9.9.9")
        self.assertEqual(shaped["lines"]["purl"], 4)
        self.assertEqual(shaped["values"]["version"], "1.4.0")
        self.assertEqual(shaped["missing"], [])

    def test_ansi_and_case_sensitive(self):
        line = "\x1b[31mpurl=pkg:npm/foo@1.0.0\x1b[0m"
        specs = LE.normalize_keywords({"purl": r"purl=(\S+)"}, case_sensitive=True)
        stats, _ = LE.extract_from_lines([line], specs)
        shaped = LE.build_results(specs, stats)
        self.assertEqual(shaped["values"]["purl"], "pkg:npm/foo@1.0.0")
        specs = LE.normalize_keywords(["purl"], case_sensitive=True)
        stats, _ = LE.extract_from_lines(["PURL=should-not-match"], specs)
        self.assertEqual(LE.build_results(specs, stats)["missing"], ["purl"])

    def test_prefer_first_and_matches_cap(self):
        lines = [f"purl=pkg:npm/foo@{i}.0.0" for i in range(1, 5)]
        specs = LE.normalize_keywords(["purl"])
        stats, _ = LE.extract_from_lines(lines, specs, prefer="first", max_matches=2)
        shaped = LE.build_results(specs, stats, prefer="first")
        self.assertEqual(shaped["values"]["purl"], "pkg:npm/foo@1.0.0")
        self.assertEqual(shaped["lines"]["purl"], 1)
        self.assertEqual(shaped["counts"]["purl"], 4)
        self.assertEqual(shaped["matches"]["purl"], ["pkg:npm/foo@3.0.0", "pkg:npm/foo@4.0.0"])

    def test_custom_regex_mapping_and_named_group(self):
        specs = LE.normalize_keywords({
            "purl": {"pattern": r"PURL\s*[:=]\s*(\S+)"},
            "digest": {"pattern": r"digest: (?P<value>sha256:[0-9a-f]+)"},
            "plain": {"pattern": r"whole-\w+"},
        })
        lines = ["PURL = pkg:maven/a/b@1", "digest: sha256:abcdef0123", "has whole-word here"]
        stats, _ = LE.extract_from_lines(lines, specs)
        shaped = LE.build_results(specs, stats)
        self.assertEqual(shaped["values"]["purl"], "pkg:maven/a/b@1")
        self.assertEqual(shaped["values"]["digest"], "sha256:abcdef0123")
        self.assertEqual(shaped["values"]["plain"], "whole-word")

    def test_list_of_mapping_items_and_defaults(self):
        specs = LE.normalize_keywords([
            {"name": "purl", "pattern": r"purl=(\S+)"},
            {"name": "image", "pattern": r"digest: (\S+)", "required": False, "default": "none"},
        ])
        stats, _ = LE.extract_from_lines(["purl=pkg:npm/x@1.0"], specs)
        shaped = LE.build_results(specs, stats)
        self.assertEqual(shaped["values"]["image"], "none")
        self.assertEqual(shaped["missing"], [])

    def test_optional_missing_is_reported_but_not_failing(self):
        specs = LE.normalize_keywords({"purl": {"required": False}})
        stats, _ = LE.extract_from_lines(["nothing here"], specs)
        shaped = LE.build_results(specs, stats)
        self.assertEqual(shaped["values"]["purl"], "")
        self.assertIn("purl", shaped["missing"])
        self.assertEqual(shaped["failing"], [])

    def test_normalize_rejects_bad_input(self):
        for raw in (None, "", [], {}, "purl,purl"):
            with self.assertRaises(LE.ExtractError, msg=raw):
                LE.normalize_keywords(raw)
        with self.assertRaises(LE.ExtractError):
            LE.normalize_keywords({"purl": {"pattern": "("}})
        with self.assertRaises(LE.ExtractError):
            LE.normalize_keywords({"purl": {"pattern": "(a)", "group": 5}})

    def test_job_path_for_folders_and_rejects_url(self):
        self.assertEqual(LE.job_path_for("platform/payments/service"),
                         "/job/platform/job/payments/job/service")
        self.assertEqual(LE.job_path_for("platform/job/payments/"),
                         "/job/platform/job/payments")
        with self.assertRaises(LE.ExtractError):
            LE.job_path_for("https://jenkins/job/x")


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install()
        cls.srv = _serve()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        _reset()
        self.ws = Path(tempfile.mkdtemp(prefix="le-ws-"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def _run(self, **args):
        from clearflight import backend_local
        return backend_local.execute("clearflight_jenkins_log_extract", args,
                                     _ctx(str(self.ws)))

    def test_extracts_from_workspace_log_file(self):
        (self.ws / "jenkins").mkdir()
        (self.ws / "jenkins" / "build-42.log").write_text(
            "[INFO] build start\n"
            "\x1b[32mpurl=pkg:maven/com.example/demo@1.2.3\x1b[0m\n"
            "PURL: pkg:generic/other@9.9.9\n"
            "version=1.4.0\n", encoding="utf-8")
        res = self._run(log_file="jenkins/build-42.log", keywords=["purl", "version"])
        self.assertFalse(res.failed, res.msg)
        self.assertFalse(res.changed)
        self.assertEqual(res.data["purl"], "pkg:generic/other@9.9.9")
        self.assertEqual(res.data["version"], "1.4.0")
        self.assertEqual(res.data["values"], {"purl": "pkg:generic/other@9.9.9",
                                              "version": "1.4.0"})
        self.assertEqual(res.data["counts"]["purl"], 2)
        self.assertEqual(res.data["matches"]["purl"],
                         ["pkg:maven/com.example/demo@1.2.3", "pkg:generic/other@9.9.9"])
        self.assertEqual(res.data["source"], "file:jenkins/build-42.log")
        self.assertEqual(res.data["log_lines"], 4)

    def test_inline_log_text_and_missing_fails_by_default(self):
        res = self._run(log_text="purl=pkg:npm/foo@1.0.0\n", keywords=["purl", "version"])
        self.assertTrue(res.failed)
        self.assertIn("version", res.msg)
        self.assertIn("not found", res.msg)
        self.assertEqual(res.data["missing"], ["version"])
        self.assertEqual(res.data["purl"], "pkg:npm/foo@1.0.0")

    def test_fail_on_missing_false_reports_empty(self):
        res = self._run(log_text="purl=pkg:npm/foo@1.0.0\n", keywords=["purl", "version"],
                        fail_on_missing=False)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["missing"], ["version"])
        self.assertEqual(res.data["values"]["version"], "")
        self.assertIn("missing: version", res.msg)

    def test_custom_pattern_multiline_value_and_reserved_name(self):
        res = self._run(
            log_text='message: hello world\npurl=PURL1\n',
            keywords={
                "message": {"pattern": r"message:\s*(.+)$"},
                "msg": {"pattern": r"purl=(\S+)"},
            })
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["message"], "hello world")
        # `msg` is a fixed result key, so the keyword is exposed only under values
        self.assertEqual(res.data["values"]["msg"], "PURL1")
        self.assertNotEqual(res.msg, "PURL1")

    def test_log_file_must_stay_inside_workspace(self):
        outside = Path(tempfile.mkdtemp(prefix="le-out-")) / "secret.log"
        outside.write_text("purl=leak\n", encoding="utf-8")
        try:
            for bad in ("../etc/passwd", str(outside)):
                res = self._run(log_file=bad, keywords=["purl"])
                self.assertTrue(res.failed)
                self.assertIn("inside the workspace", res.msg)
        finally:
            shutil.rmtree(outside.parent, ignore_errors=True)

    def test_missing_log_file_and_size_cap(self):
        res = self._run(log_file="no/such.log", keywords=["purl"])
        self.assertTrue(res.failed)
        self.assertIn("log_file not found", res.msg)
        big = self.ws / "big.log"
        big.write_text("purl=x\n" + "y" * 5000, encoding="utf-8")
        res = self._run(log_file="big.log", keywords=["purl"], max_log_bytes=100)
        self.assertTrue(res.failed)
        self.assertIn("max_log_bytes", res.msg)

    def test_fetch_from_jenkins_with_basic_auth(self):
        res = self._run(url=self.base, job=JOB, build_number=42,
                        user="ci", api_token="tok-123", keywords=["purl"])
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["purl"], "pkg:maven/com.example/demo@1.2.3")
        self.assertEqual(res.data["source"], f"jenkins:{JOB}#42")
        self.assertEqual(len(S["requests"]), 1)
        req = S["requests"][0]
        self.assertEqual(req["path"], "/job/platform/job/payments/job/service/42/consoleText")
        expected = "Basic " + base64.b64encode(b"ci:tok-123").decode("ascii")
        self.assertEqual(req["headers"].get("authorization"), expected)
        blob = json.dumps(res.data) + res.msg
        self.assertNotIn("tok-123", blob)

    def test_jenkins_http_error_is_explained_without_token(self):
        S["status"] = 404
        res = self._run(url=self.base, job=JOB, build_number=42,
                        user="ci", api_token="tok-secret-999", keywords=["purl"])
        self.assertTrue(res.failed)
        self.assertIn("404", res.msg)
        self.assertNotIn("tok-secret-999", res.msg)
        S["status"] = 200
        res = self._run(url=self.base, job=JOB, build_number=42, keywords=["purl"],
                        max_log_bytes=5)
        self.assertTrue(res.failed)
        self.assertIn("max_log_bytes", res.msg)

    def test_check_mode_does_not_fetch(self):
        res = self._run(url=self.base, job=JOB, build_number=42, keywords=["purl"],
                        _ansible_check_mode=True)
        self.assertFalse(res.failed, res.msg)
        self.assertIn("[check]", res.msg)
        self.assertEqual(S["requests"], [])

    def test_no_source_and_partial_jenkins_args_fail_cleanly(self):
        res = self._run(keywords=["purl"])
        self.assertTrue(res.failed)
        self.assertIn("no log source", res.msg)
        res = self._run(url=self.base, job=JOB, keywords=["purl"])
        self.assertTrue(res.failed)
        self.assertIn("build_number", res.msg)


if __name__ == "__main__":
    unittest.main()
