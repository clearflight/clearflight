"""P1-2: failure notification sinks (webhook / email) tests.

Covers:
- schema validation (channel, events, required fields)
- payload construction and redaction
- webhook delivery success / success after retry / total failure does not affect the run result
- event filtering (on: failure / success)
- global fallback config is unioned with the workflow config
"""
from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import repos  # noqa: E402

from clearflight import redact  # noqa: E402
from clearflight.core.config import get_settings  # noqa: E402
from clearflight.schema import load_workflow_dict  # noqa: E402
from clearflight.services import notify as notify_svc  # noqa: E402

RECEIVED = []
FAIL_FIRST = {"n": 0}


def _s():
    """Current global Settings.

    Do not use _harness.SETTINGS — reload_settings() in another test module replaces the global
    singleton, after which _harness.SETTINGS points at a detached object and mutating it has no
    effect on the notify service.
    """
    return get_settings()


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8")
        RECEIVED.append({"path": self.path, "body": json.loads(body or "{}"),
                         "headers": dict(self.headers)})
        # /flaky returns 500 for the first two calls and succeeds on the third — tests retry
        if self.path == "/flaky":
            FAIL_FIRST["n"] += 1
            if FAIL_FIRST["n"] < 3:
                self.send_response(500)
                self.end_headers()
                return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):  # silence
        pass


class NotifyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        notify_svc.reset_pool()

    def setUp(self):
        RECEIVED.clear()
        FAIL_FIRST["n"] = 0
        self._orig = {
            "notify_webhook": _s().notify_webhook,
            "notify_on": _s().notify_on,
            "notify_smtp_host": _s().notify_smtp_host,
            "notify_email_to": _s().notify_email_to,
            "notify_allow_private": _s().notify_allow_private,
        }
        # Clear the global fallback by default so cases do not interfere
        _s().notify_webhook = ""
        _s().notify_smtp_host = ""
        _s().notify_email_to = ""
        _s().notify_on = "failure"
        # These tests deliver to a loopback HTTPServer; private egress is the point under
        # test in test_notify_ssrf.py, here it would only break the fixture.
        _s().notify_allow_private = True

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(_s(), k, v)

    def _url(self, path="/hook"):
        return f"http://127.0.0.1:{self.port}{path}"

    # ------------------------------------------------------------ schema

    def test_schema_accepts_valid_notify(self):
        wf = load_workflow_dict({
            "name": "n", "notify": [
                {"channel": "webhook", "url": "http://x", "on": ["failure", "success"]},
                {"channel": "email", "to": ["a@x.com"], "on": ["failure"]},
            ],
            "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}]})
        self.assertEqual(len(wf.notify), 2)

    def test_schema_rejects_bad_channel_and_missing_fields(self):
        base = {"name": "n", "stages": [{"name": "s", "steps": [
            {"name": "a", "module": "command", "args": {"cmd": "true"}}]}]}
        for bad in (
            [{"channel": "sms", "url": "http://x"}],
            [{"channel": "webhook"}],                    # missing url
            [{"channel": "email", "to": []}],            # missing to
            [{"channel": "webhook", "url": "http://x", "on": ["boom"]}],
            [{"channel": "webhook", "url": "http://x", "bogus": 1}],
        ):
            with self.assertRaises(Exception):
                load_workflow_dict({**base, "notify": bad})

    # ------------------------------------------------------------ payload

    def test_payload_includes_failed_step_and_masks_secrets(self):
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}]})
        run = {"id": "abcdef123456", "workflow": "wf", "status": "failed",
               "application_id": "default", "message": "boom",
               "duration_ms": 1200, "started_at": "t0", "finished_at": "t1"}
        step = {"stage": "s", "name": "a", "module": "shell", "rc": 1,
                "message": "rc != 0", "stderr": "token " + ("x" * 10)}
        # Register a secret to redact and check the outgoing payload carries no plaintext
        redact.register("abcdef123456", ["SUPER-SECRET-VALUE"])
        step["stderr"] = "leaked: SUPER-SECRET-VALUE"
        payload = notify_svc.build_payload(run, wf, "failure", step)
        self.assertEqual(payload["event"], "failure")
        self.assertNotIn("SUPER-SECRET-VALUE", json.dumps(payload))
        self.assertIn(redact.MASK, payload["failed_step"]["stderr_tail"])
        self.assertEqual(payload["failed_step"]["rc"], 1)

    # ------------------------------------------------------------ webhook

    def test_webhook_delivered(self):
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}],
            "notify": [{"channel": "webhook", "url": self._url("/hook"),
                        "on": ["failure"], "headers": {"X-Test": "yes"}}]})
        run = {"id": "r1", "workflow": "wf", "status": "failed"}
        results = notify_svc.notify_run_sync(run, wf, "failure", repos=repos())
        self.assertEqual(results, [True])
        self.assertEqual(len(RECEIVED), 1)
        self.assertEqual(RECEIVED[0]["body"]["run_id"], "r1")
        self.assertEqual(RECEIVED[0]["headers"].get("X-Test"), "yes")

    def test_webhook_retries_then_succeeds(self):
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}],
            "notify": [{"channel": "webhook", "url": self._url("/flaky"),
                        "on": ["failure"]}]})
        with mock.patch.object(notify_svc, "_BACKOFF_BASE", 0.01):
            results = notify_svc.notify_run_sync({"id": "r2", "status": "failed"},
                                                 wf, "failure", repos=repos())
        self.assertEqual(results, [True])
        self.assertEqual(len(RECEIVED), 3)   # two 500s plus one success

    def test_webhook_event_filtering(self):
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}],
            "notify": [{"channel": "webhook", "url": self._url("/hook"),
                        "on": ["failure"]}]})
        # the success event is not in the on list -> do not send
        n = notify_svc.notify_run({"id": "r3", "status": "success"}, wf, "success",
                                  repos=repos())
        self.assertEqual(n, 0)
        self.assertEqual(RECEIVED, [])

    def test_unreachable_webhook_does_not_raise(self):
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}],
            "notify": [{"channel": "webhook", "url": "http://127.0.0.1:1/nope",
                        "on": ["failure"]}]})
        with mock.patch.object(notify_svc, "_BACKOFF_BASE", 0.01):
            results = notify_svc.notify_run_sync({"id": "r4", "status": "failed"},
                                                 wf, "failure", repos=repos())
        self.assertEqual(results, [False])   # fails but does not raise

    # ------------------------------------------------------------ global fallback

    def test_global_targets_union_with_workflow(self):
        _s().notify_webhook = self._url("/global")
        _s().notify_on = "failure"
        wf = load_workflow_dict({
            "name": "wf", "stages": [{"name": "s", "steps": [
                {"name": "a", "module": "command", "args": {"cmd": "true"}}]}],
            "notify": [{"channel": "webhook", "url": self._url("/wf"),
                        "on": ["failure"]}]})
        targets = notify_svc.collect_targets(wf, "failure", _s())
        urls = sorted(t.url for t in targets)
        self.assertEqual(len(urls), 2)
        self.assertTrue(any(u.endswith("/global") for u in urls))
        self.assertTrue(any(u.endswith("/wf") for u in urls))
        results = notify_svc.notify_run_sync({"id": "r5", "status": "failed"},
                                             wf, "failure", repos=repos())
        self.assertEqual(results, [True, True])
        self.assertEqual(len(RECEIVED), 2)

    # ------------------------------------------------------------ end to end

    def test_engine_dispatches_notify_on_failure(self):
        """Run a workflow that is bound to fail and check the engine really dispatches."""
        from clearflight.engine import Engine

        _s().notify_webhook = self._url("/e2e")
        _s().notify_on = "failure"
        wf = load_workflow_dict({
            "name": "wf-notify-e2e",
            "stages": [{"name": "s", "steps": [
                {"name": "boom", "module": "command", "args": {"cmd": "exit 3"}}]}]})
        eng = Engine(settings=_s())
        run = eng.run_sync(wf)
        self.assertEqual(run["status"], "failed")
        notify_svc.reset_pool()   # wait for the async dispatch to finish
        import time
        deadline = time.time() + 10
        while time.time() < deadline and not RECEIVED:
            time.sleep(0.1)
        self.assertTrue(RECEIVED, "the engine did not dispatch the failure notification")
        self.assertEqual(RECEIVED[0]["body"]["event"], "failure")
        self.assertEqual(RECEIVED[0]["body"]["status"], "failed")
        _s().notify_webhook = ""


if __name__ == "__main__":
    unittest.main(verbosity=2)
