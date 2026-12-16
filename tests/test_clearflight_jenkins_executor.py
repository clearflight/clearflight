"""clearflight_jenkins_executor module tests: queue/build semantics, timeouts, artifacts.

No real Jenkins needed: `/crumbIssuer`, `buildWithParameters`, `/queue/item/<id>`, the build
API and `consoleText` are served by a local http.server that records every request.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import MODULE_DIR, SETTINGS, repos, write_workflow  # noqa: E402

REAL = ROOT / "modules" / "clearflight_jenkins_executor.py"
JOB = "platform/payments/service"


def _load():
    spec = importlib.util.spec_from_file_location("af_jenkins_under_test", str(REAL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


JK = _load()

#: Mutable state of the stub; reset in setUp so cases cannot leak into each other.
S: dict = {}


def _reset() -> None:
    S.clear()
    S.update({
        "crumb": "abc123",
        "cookie": True,
        "queue": [{"why": "waiting for next available executor"},
                  {"executable": {"number": 42, "url": "BUILD"}}],
        "build": [{"building": True},
                  {"building": False, "result": "SUCCESS", "duration": 12345,
                   "timestamp": 1700000000000, "url": "BUILD"}],
        "console": "started\nlog line\nFinished: SUCCESS\n",
        "queue_id": 7,
        "location": True,
        "stop_called": False,
        "stop_result": "ABORTED",
        "requests": [],
        "console_status": 200,
        "queue_500": 0,
        "queue_404": False,
        "builds": [{"number": 42, "queueId": 7}],
        "artifacts": [],
        "artifact_files": {},
    })


def _ctx(workspace: str):
    from clearflight.backend_local import ExecContext
    return ExecContext(run_id="test-jenkins", workspace=workspace, timeout=120)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # -- helpers ----------------------------------------------------------
    def _json(self, body, status=200, headers=None):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _text(self, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self, body: bytes = b""):
        S["requests"].append({
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body.decode("utf-8", "replace"),
        })

    # -- routes -----------------------------------------------------------
    def do_GET(self):
        self._record()
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/crumbIssuer/api/json"):
            if not S["crumb"]:
                return self._json({"message": "no crumb"}, status=404)
            headers = {"Set-Cookie": "JSESSIONID=xyz; Path=/"} if S["cookie"] else {}
            return self._json({"crumb": S["crumb"], "crumbRequestField": "Jenkins-Crumb"},
                              headers=headers)
        if path.startswith("/queue/item/"):
            if S["queue_404"]:
                return self._json({"message": "no such item"}, status=404)
            if S["queue_500"] > 0:
                S["queue_500"] -= 1
                return self._json({"message": "oops"}, status=500)
            if path.strip("/").split("/")[2] == "0":
                return self._json({"message": "no such item"}, status=404)
            item = S["queue"].pop(0) if len(S["queue"]) > 1 else S["queue"][0]
            return self._json(item)
        if path.endswith("/api/json") and "builds" in urllib.parse.urlsplit(self.path).query:
            return self._json({"builds": S["builds"]})
        if path.endswith("/lastBuild/api/json"):
            return self._json({"number": 42, "timestamp": int(time.time() * 1000)})
        if path.endswith("/consoleText"):
            if S["console_status"] != 200:
                return self._text("gone", status=S["console_status"])
            return self._text(S["console"])
        if path.endswith("/api/json") and "artifacts" in urllib.parse.urlsplit(self.path).query:
            return self._json({"artifacts": S["artifacts"]})
        if "/artifact/" in path:
            rel = urllib.parse.unquote(path.split("/artifact/", 1)[1])
            data = S["artifact_files"].get(rel)
            if data is None:
                return self._json({"message": "no such artifact"}, status=404)
            if not isinstance(data, bytes):
                data = str(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if "/job/" in path and path.endswith("/api/json"):
            if S["stop_called"]:
                return self._json({"building": False, "result": S["stop_result"],
                                   "duration": 4000, "url": "BUILD"})
            info = S["build"].pop(0) if len(S["build"]) > 1 else S["build"][0]
            return self._json(info)
        return self._json({"message": "not found"}, status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._record(body)
        path = self.path
        if path.endswith("/stop"):
            S["stop_called"] = True
            return self._text("", status=200)
        if path.endswith("/buildWithParameters") or path.endswith("/build"):
            if "/missing" in path:
                return self._json({"message": "No such job"}, status=404)
            if S["crumb"] and self.headers.get("Jenkins-Crumb") != S["crumb"]:
                return self._json({"message": "No valid crumb"}, status=403)
            headers = {}
            if S["location"]:
                headers["Location"] = f"/queue/item/{S['queue_id']}/"
            return self._json({}, status=201, headers=headers)
        return self._json({"message": "not found"}, status=404)


def _serve() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _install() -> None:
    shutil.copyfile(REAL, MODULE_DIR / "clearflight_jenkins_executor.py")
    from clearflight import modules
    modules.service(refresh=True)


class TestPure(unittest.TestCase):
    def test_job_path_with_folders(self):
        self.assertEqual(JK.job_path_for("platform/payments/service"),
                         "/job/platform/job/payments/job/service")

    def test_job_path_tolerates_literal_job_segments(self):
        self.assertEqual(JK.job_path_for("platform/job/payments/"),
                         "/job/platform/job/payments")

    def test_job_path_quotes_spaces(self):
        self.assertIn("/job/my%20job", JK.job_path_for("my job"))

    def test_job_path_rejects_url_and_empty(self):
        for bad in ("https://jenkins/job/x", ""):
            with self.assertRaises(JK.JenkinsError):
                JK.job_path_for(bad)

    def test_parameters_from_kv_and_json(self):
        self.assertEqual(JK.as_parameters("A=1 B=two"), {"A": "1", "B": "two"})
        self.assertEqual(JK.as_parameters('{"A": 1}'), {"A": 1})
        self.assertEqual(JK.as_parameters({}), {})

    def test_bool_parameters_are_lowercase(self):
        self.assertEqual(JK.param_text(True), "true")
        self.assertEqual(JK.param_text(False), "false")
        self.assertEqual(JK.param_text(None), "")

    def test_mask_parameters_by_name(self):
        masked = JK.mask_parameters({"BRANCH": "main", "DEPLOY_TOKEN": "s3cr3t"})
        self.assertEqual(masked["BRANCH"], "main")
        self.assertEqual(masked["DEPLOY_TOKEN"], "********")

    def test_secret_values_longest_first(self):
        secrets = JK.secret_values({"TOKEN": "abcd", "SECRET_NOTE": "abcdef"}, api_token="tok-123")
        self.assertEqual(secrets[:2], ["tok-123", "abcdef"], "longest first, so it wins")
        self.assertIn("abcd", secrets, "a short secret is still masked where it stands alone")
        self.assertEqual(JK.scrub("x abcdef y tok-123", secrets), "x ******** y ********")

    def test_fail_on_normalization(self):
        self.assertEqual(JK.normalize_fail_on("failure, aborted"), ["FAILURE", "ABORTED"])
        self.assertEqual(JK.normalize_fail_on([]), [])
        self.assertTrue(JK.decide_failure("UNSTABLE", JK.DEFAULT_FAIL_ON))
        self.assertFalse(JK.decide_failure("", JK.DEFAULT_FAIL_ON))
        self.assertFalse(JK.decide_failure("SUCCESS", JK.DEFAULT_FAIL_ON))

    def test_tail_lines_caps_one_huge_line(self):
        text = "\n".join([f"line{i}" for i in range(50)]) + "\n" + "y" * 5000
        out = JK.tail_lines(text, 3)
        self.assertEqual(len(out.splitlines()), 3)
        self.assertLess(len(out), 2000, "a single 5 KB line must be cut")

    def test_truncate_log_keeps_the_tail(self):
        text = "a" * 100 + "\nTHE FAILURE\n"
        cut, truncated = JK.truncate_log(text, 40)
        self.assertTrue(truncated)
        self.assertIn("THE FAILURE", cut)
        self.assertNotIn("a" * 80, cut)
        same, flag = JK.truncate_log("short", 100)
        self.assertEqual(same, "short")
        self.assertFalse(flag)

    def test_queue_id_from_location(self):
        self.assertEqual(JK.queue_id_from_location("http://j/queue/item/12/"), 12)
        self.assertEqual(JK.queue_id_from_location(""), 0)
        self.assertEqual(JK.queue_id_from_location("/queue/item/notanumber/"), 0)

    def test_artifact_paths_reject_traversal(self):
        self.assertEqual(JK.artifact_rel_path("target/app.jar"), "target/app.jar")
        for bad in ("../secret", "/etc/passwd", "a/../../b", "", "a\\..\\b", "a\x00b"):
            with self.assertRaises(JK.JenkinsError, msg=bad):
                JK.artifact_rel_path(bad)

    def test_artifact_include_patterns(self):
        self.assertEqual(JK.artifact_include_patterns("*.jar, reports/**"),
                         ["*.jar", "reports/**"])
        self.assertEqual(JK.artifact_include_patterns(["*.jar", ""]), ["*.jar"])
        self.assertEqual(JK.artifact_include_patterns(""), [])
        self.assertTrue(JK.artifact_selected("target/app.jar", []))
        self.assertTrue(JK.artifact_selected("target/app.jar", ["*.jar"]))
        self.assertTrue(JK.artifact_selected("target/app.jar", ["target/*"]))
        self.assertFalse(JK.artifact_selected("target/app.jar", ["*.xml"]))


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
        self.ws = Path(tempfile.mkdtemp(prefix="jk-ws-"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def _run(self, **over):
        from clearflight import backend_local
        args = {"url": self.base, "job": JOB, "user": "ci", "api_token": "tok-123",
                "parameters": {"BRANCH": "main", "DRY_RUN": False, "DEPLOY_TOKEN": "tok-123"},
                "poll_interval": 1, "queue_timeout": 10, "build_timeout": 10}
        args.update(over)
        return backend_local.execute("clearflight_jenkins_executor", args, _ctx(str(self.ws)))

    # -- helpers ----------------------------------------------------------
    def _files(self):
        return sorted(p.name for p in (self.ws / "jenkins").glob("*"))

    def _report(self):
        path = next((self.ws / "jenkins").glob("*.json"))
        return json.loads(path.read_text(encoding="utf-8"))

    def _posts(self):
        return [r for r in S["requests"] if r["method"] == "POST"]

    # -- cases ------------------------------------------------------------
    def test_happy_path_triggers_waits_and_writes_artifacts(self):
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertTrue(res.changed, "a trigger is a change")
        self.assertEqual(res.data["queue_id"], 7)
        self.assertEqual(res.data["build_number"], 42)
        self.assertEqual(res.data["result"], "SUCCESS")
        self.assertEqual(res.data["phase"], "finished")
        self.assertTrue(res.data["passed"])
        self.assertEqual(res.data["console_log"], "jenkins/platform-payments-service-42.log")
        self.assertEqual(res.data["report"], "jenkins/platform-payments-service-42.json")

        trigger = [p for p in self._posts() if p["path"].endswith("buildWithParameters")]
        self.assertEqual(len(trigger), 1)
        self.assertEqual(trigger[0]["path"],
                         "/job/platform/job/payments/job/service/buildWithParameters")
        self.assertIn("BRANCH=main", trigger[0]["body"])
        self.assertIn("DRY_RUN=false", trigger[0]["body"])
        self.assertEqual(trigger[0]["headers"].get("jenkins-crumb"), "abc123")
        self.assertEqual(trigger[0]["headers"].get("cookie"), "JSESSIONID=xyz",
                         "the crumb must travel with the session cookie it was issued for")

        log = (self.ws / "jenkins" / "platform-payments-service-42.log").read_text(encoding="utf-8")
        self.assertIn("Finished: SUCCESS", log)
        self.assertNotIn("tok-123", log, "the token must be scrubbed from the console copy")
        self.assertIn("log line", res.data["log_tail"])

        report = self._report()
        self.assertEqual(report["queue_id"], 7)
        self.assertEqual(report["build_number"], 42)
        self.assertEqual(report["result"], "SUCCESS")
        self.assertEqual(report["parameters"]["DEPLOY_TOKEN"], "********")
        self.assertIn("console_log", report)

    def test_collect_artifacts_downloads_archived_files(self):
        S["artifacts"] = [
            {"relativePath": "target/app.jar", "fileName": "app.jar", "size": 5},
            {"relativePath": "reports/test.xml", "fileName": "test.xml", "size": 4},
        ]
        S["artifact_files"] = {"target/app.jar": b"JARBY", "reports/test.xml": b"<xml"}
        res = self._run(collect_artifacts=True)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["artifacts"], [
            "jenkins/artifacts/42/target/app.jar",
            "jenkins/artifacts/42/reports/test.xml",
        ])
        self.assertEqual((self.ws / "jenkins/artifacts/42/target/app.jar").read_bytes(),
                         b"JARBY")
        self.assertEqual((self.ws / "jenkins/artifacts/42/reports/test.xml").read_bytes(),
                         b"<xml")
        report = self._report()
        self.assertEqual([a["relative_path"] for a in report["artifacts"]],
                         ["target/app.jar", "reports/test.xml"])
        self.assertEqual(report["artifact_errors"], [])

    def test_collect_artifacts_is_off_by_default(self):
        S["artifacts"] = [{"relativePath": "target/app.jar", "fileName": "app.jar", "size": 5}]
        S["artifact_files"] = {"target/app.jar": b"JARBY"}
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["artifacts"], [])
        self.assertFalse((self.ws / "jenkins/artifacts").exists())
        self.assertFalse(any("/artifact/" in r["path"] for r in S["requests"]))

    def test_collect_artifacts_honours_include_and_size_cap(self):
        S["artifacts"] = [
            {"relativePath": "target/app.jar", "fileName": "app.jar", "size": 5},
            {"relativePath": "reports/test.xml", "fileName": "test.xml", "size": 4},
        ]
        S["artifact_files"] = {"target/app.jar": b"JARBY", "reports/test.xml": b"<xml"}
        res = self._run(collect_artifacts=True, artifact_include="*.jar")
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["artifacts"], ["jenkins/artifacts/42/target/app.jar"])
        self.assertFalse((self.ws / "jenkins/artifacts/42/reports/test.xml").exists())

        S["requests"].clear()
        res2 = self._run(collect_artifacts=True, artifact_max_bytes=3)
        self.assertFalse(res2.failed, res2.msg)
        self.assertEqual(res2.data["artifacts"], [])
        self.assertEqual(len(res2.data["artifact_errors"]), 2)
        self.assertIn("artifact_max_bytes", res2.msg)

    def test_unsafe_artifact_path_is_refused_without_failing_the_build(self):
        S["artifacts"] = [{"relativePath": "../escape.txt", "fileName": "escape.txt"}]
        S["artifact_files"] = {"../escape.txt": b"nope"}
        res = self._run(collect_artifacts=True)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["artifacts"], [])
        self.assertTrue(res.data["artifact_errors"])
        self.assertFalse((self.ws.parent / "escape.txt").exists())

    def test_failure_result_fails_the_step_but_keeps_the_log(self):
        S["build"] = [{"building": False, "result": "FAILURE", "duration": 2000,
                       "url": "BUILD"}]
        S["console"] = "started\nboom: assertion failed\nFinished: FAILURE\n"
        res = self._run()
        self.assertTrue(res.failed)
        self.assertEqual(res.data["result"], "FAILURE")
        self.assertFalse(res.data["passed"])
        self.assertIn("last log line", res.msg)
        self.assertIn("boom: assertion failed", res.msg)
        self.assertTrue((self.ws / "jenkins" / "platform-payments-service-42.log").exists())

    def test_fail_on_can_allow_unstable(self):
        S["build"] = [{"building": False, "result": "UNSTABLE", "duration": 1000}]
        res = self._run(fail_on=["FAILURE"])
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["result"], "UNSTABLE")
        self.assertFalse(res.data["passed"], "reported, but not blocked")

    def test_queue_timeout_fails_with_the_jenkins_reason(self):
        S["queue"] = [{"why": "waiting for next available executor"}]
        res = self._run(queue_timeout=2)
        self.assertTrue(res.failed)
        self.assertIn("still queued", res.msg)
        self.assertIn("waiting for next available executor", res.msg)
        self.assertEqual(res.data["phase"], "queued")
        self.assertEqual(res.data["queue_id"], 7)
        self.assertEqual(self._files(), ["platform-payments-service-queue-7.json"])

    def test_wait_false_returns_after_triggering(self):
        res = self._run(wait=False)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["queue_id"], 7)
        self.assertEqual(res.data["build_number"], 0)
        self.assertEqual(res.data["phase"], "queued")
        self.assertFalse(
            any("/job/" in r["path"] for r in S["requests"] if r["method"] == "GET"),
            "wait=false must not poll the build")
        self.assertIn("platform-payments-service-queue-7.json", self._files())

    def test_attach_to_queue_id_does_not_trigger(self):
        res = self._run(queue_id=7, parameters={})
        self.assertFalse(res.failed, res.msg)
        self.assertFalse(res.changed)
        self.assertEqual(res.data["build_number"], 42)
        self.assertEqual([p for p in self._posts() if "build" in p["path"]], [])

    def test_attach_queue_id_finds_the_build_by_queue_id(self):
        S["queue_404"] = True
        S["builds"] = [{"number": 41, "queueId": 99}, {"number": 42, "queueId": 7}]
        res = self._run(queue_id=7, parameters={})
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["build_number"], 42, "must not attach to lastBuild (#41)")
        self.assertFalse(res.changed)

    def test_attach_queue_id_without_matching_build_fails_instead_of_guessing(self):
        S["queue_404"] = True
        S["builds"] = [{"number": 41, "queueId": 99}]
        res = self._run(queue_id=7, parameters={})
        self.assertTrue(res.failed)
        self.assertIn("queue item 7 is gone", res.msg)
        self.assertIn("build_number", res.msg)

    def test_attach_to_build_number_reads_it_once(self):
        S["build"] = [{"building": False, "result": "SUCCESS", "duration": 500, "url": "B"}]
        res = self._run(build_number=1042, wait=False, parameters={})
        self.assertFalse(res.failed, res.msg)
        self.assertFalse(res.changed)
        self.assertEqual(res.data["build_number"], 1042)
        self.assertEqual(res.data["phase"], "finished")
        self.assertEqual(res.data["result"], "SUCCESS")
        self.assertTrue((self.ws / "jenkins" / "platform-payments-service-1042.json").exists())

    def test_build_timeout_stops_the_build(self):
        S["build"] = [{"building": True}]
        res = self._run(build_timeout=2)
        self.assertTrue(res.failed)
        self.assertIn("did not finish within", res.msg)
        self.assertIn("stop requested", res.msg)
        self.assertTrue(S["stop_called"])
        self.assertEqual(res.data["phase"], "timed_out")

    def test_missing_location_header_falls_back_to_last_build(self):
        S["location"] = False
        S["build"] = [{"building": False, "result": "SUCCESS", "duration": 100}]
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["queue_id"], 0)
        self.assertEqual(res.data["build_number"], 42)

    def test_check_mode_sends_no_requests(self):
        res = self._run(_ansible_check_mode=True)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["phase"], "planned")
        self.assertEqual(S["requests"], [], "check_mode must not touch Jenkins")

    def test_token_never_appears_in_the_result(self):
        res = self._run()
        blob = json.dumps(res.data, ensure_ascii=False)
        self.assertNotIn("tok-123", blob)
        self.assertNotIn("tok-123", json.dumps(self._report(), ensure_ascii=False))

    def test_csrf_disabled_jenkins_still_triggers(self):
        S["crumb"] = ""
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        post = [p for p in self._posts() if p["path"].endswith("buildWithParameters")][0]
        self.assertNotIn("jenkins-crumb", post["headers"])

    def test_transient_500_while_polling_is_tolerated(self):
        S["queue_500"] = 2
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["build_number"], 42)

    def test_missing_job_is_reported_with_the_path(self):
        res = self._run(job="platform/missing")
        self.assertTrue(res.failed)
        self.assertIn("404", res.msg)
        self.assertIn("platform/missing", res.msg)


class TestWorkflowArtifacts(unittest.TestCase):
    """The user-facing promise: `artifacts:` on the step collects the console + report."""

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
        from clearflight.engine import Engine
        self.engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.rids = []

    def tearDown(self):
        for rid in self.rids:
            try:
                self.engine.repos.runs.delete(rid)
            except Exception:  # noqa: BLE001
                pass
        self.engine.shutdown()

    def test_console_and_report_become_named_artifacts(self):
        from clearflight.schema import load_workflow_file

        text = f"""
name: jenkins-artifacts
stages:
  - name: ci
    steps:
      - name: remote
        module: clearflight_jenkins_executor
        args:
          url: "{self.base}"
          job: {JOB}
          parameters: {{BRANCH: main}}
          poll_interval: 1
        artifacts:
          - {{name: console, path: "jenkins/*.log"}}
          - {{name: status,  path: "jenkins/*.json"}}
      - name: downstream
        needs: [remote]
        module: assert
        args:
          that: "artifacts.ci.console | length == 1"
          fail_msg: "{{{{ artifacts.ci }}}}"
"""
        wf = load_workflow_file(write_workflow(text, name="jenkins-arts"))
        run = self.engine.run_sync(wf)
        self.rids.append(run["id"])
        self.assertEqual(run["status"], "success", run.get("message"))

        rows = repos().artifacts.list_by_run(run["id"])
        labels = {r["label"] for r in rows}
        self.assertEqual(labels, {"console", "status"}, rows)
        names = sorted(r["name"] for r in rows)
        self.assertTrue(any(n.endswith(".log") for n in names), names)
        self.assertTrue(any(n.endswith(".json") for n in names), names)
        view = repos().contexts.artifact_view(run["id"])["ci"]
        self.assertEqual(len(view["console"]), 1, view)
        self.assertEqual(len(view["status"]), 1, view)

    def test_archived_job_artifacts_can_be_collected_by_the_step(self):
        from clearflight.schema import load_workflow_file
        S["artifacts"] = [{"relativePath": "target/app.jar", "fileName": "app.jar", "size": 5}]
        S["artifact_files"] = {"target/app.jar": b"JARBY"}
        text = f"""
name: jenkins-job-artifacts
stages:
  - name: ci
    steps:
      - name: remote
        module: clearflight_jenkins_executor
        args:
          url: "{self.base}"
          job: {JOB}
          poll_interval: 1
          collect_artifacts: true
        artifacts:
          - {{name: build, path: "jenkins/artifacts/42/target/*.jar"}}
      - name: downstream
        needs: [remote]
        module: assert
        args:
          that: "artifacts.ci.build | length == 1"
          fail_msg: "{{{{ artifacts.ci }}}}"
"""
        wf = load_workflow_file(write_workflow(text, name="jenkins-job-arts"))
        run = self.engine.run_sync(wf)
        self.rids.append(run["id"])
        self.assertEqual(run["status"], "success", run.get("message"))
        rows = repos().artifacts.list_by_run(run["id"])
        self.assertEqual({r["label"] for r in rows}, {"build"})
        self.assertTrue(rows[0]["name"].endswith("target/app.jar"), rows)


if __name__ == "__main__":
    unittest.main()
