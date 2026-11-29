"""Personal credentials in the browser: add one, see the run dialog change its mind.

The backend has the boundary (`tests/test_user_credentials.py`); this file checks that the two
screens a person actually meets say the same thing:

* **My credentials** is reachable from the sidebar, adds a token without ever echoing it, and
  belongs to the person — a second account sees an empty page.
* **The Run dialog** names the missing personal credential *before* Start, refuses to start, and
  stops warning once the token exists. A dialog that only failed after the queue would send the
  reader looking at the pipeline instead of at their own account.
"""

import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import create_database  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover
    HAS_PLAYWRIGHT = False

WF = """\
name: personal-demo
description: uses the initiator's own token
user_credentials: [api]
stages:
  - name: call
    steps:
      - {name: echo, module: debug, args: {msg: "deployed"}}
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(
    HAS_PLAYWRIGHT, "playwright is required (pip install playwright, playwright install chromium)")
class TestPersonalCredentialsUI(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-257-")
        wf_dir = Path(cls.tmpdir) / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        (wf_dir / "personal-demo.yml").write_text(WF, encoding="utf-8")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux257"),
               "CLEARFLIGHT_DATA_DIR": str(Path(cls.tmpdir) / "data"),
               "CLEARFLIGHT_WORKFLOW_DIRS": str(wf_dir),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local",
               "CLEARFLIGHT_SECRET_KEY": "uiux-257-secret"}
        cls.logpath = Path(cls.tmpdir) / "server.log"
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        jar = http.cookiejar.CookieJar()
        cls.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        cls.jar = jar
        cls._post("/api/v1/auth/register",
                  {"username": "ux257-admin", "password": "S3cure-elsewhere-9",
                   "display_name": "admin"})
        cls.admin_session = next(c.value for c in jar if c.name == "clearflight_session")
        cls._post("/api/v1/users",
                  {"username": "ux257-dev", "password": "S3cure-elsewhere-8",
                   "display_name": "dev", "application_id": "default", "role": "developer"})
        cls.dev_session = cls._login("ux257-dev", "S3cure-elsewhere-8")

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.browser:
                cls.browser.close()
            if cls.pw:
                cls.pw.stop()
        finally:
            if getattr(cls, "log", None):
                cls.log.close()
            if cls.proc:
                cls.proc.terminate()
                try:
                    cls.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:      # pragma: no cover
                    cls.proc.kill()

    # ---------------------------------------------------------------- helpers

    @classmethod
    def _base(cls) -> str:
        return f"http://127.0.0.1:{cls.port}"

    @classmethod
    def _wait_ready(cls) -> None:
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:            # pragma: no cover
                out = Path(cls.logpath).read_text(encoding="utf-8", errors="replace")[-2000:]
                raise RuntimeError(f"server failed to start:\n{out}")
            try:
                with urllib.request.urlopen(cls._base() + "/api/v1/system/health", timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")   # pragma: no cover

    @classmethod
    def _csrf(cls) -> str:
        return next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")

    @classmethod
    def _post(cls, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            cls._base() + path, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-ClearFlight-CSRF": cls._csrf()})
        try:
            with cls.opener.open(req, timeout=60) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:            # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode(errors="replace")}

    @classmethod
    def _login(cls, username: str, password: str) -> str:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        req = urllib.request.Request(
            cls._base() + "/api/v1/auth/login", method="POST",
            data=json.dumps({"username": username, "password": password}).encode(),
            headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        return next(c.value for c in jar if c.name == "clearflight_session")

    def _page(self, path: str, session=None, width=1440, height=1000):
        ctx = self.browser.new_context(viewport={"width": width, "height": height},
                                       locale="zh-CN")
        ctx.add_cookies([{"name": "clearflight_session", "value": session or self.dev_session,
                          "domain": "127.0.0.1", "path": "/"}])
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(self._base() + "/#" + path, wait_until="domcontentloaded")
        return ctx, page, errors

    # ---------------------------------------------------------------- cases

    def test_1_my_credentials_is_visible_and_empty(self):
        ctx, page, errors = self._page("/my-credentials")
        try:
            page.wait_for_selector(".page-head__title", timeout=20000)
            page.wait_for_timeout(500)
            self.assertIn("我的凭据", page.inner_text(".page-head__title"))
            self.assertEqual(1, page.locator('[data-nav="my-credentials"]').count(),
                             "the sidebar has no entry for the page")
            self.assertIn("还没有个人凭据", page.inner_text("body"))
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_2_run_dialog_names_the_missing_token(self):
        ctx, page, errors = self._page("/workflows")
        try:
            page.wait_for_selector(".wf-card__head", timeout=20000)
            page.click(".wf-card__head button.btn--primary")
            page.wait_for_selector(".modal__title", timeout=8000)
            page.wait_for_timeout(700)          # the status request resolves after the modal opens
            body = page.inner_text(".modal")
            self.assertIn("未配置：api", body)
            page.click(".modal__foot button.btn--primary")   # Start
            page.wait_for_timeout(500)
            self.assertIn("未配置：api", page.inner_text(".modal"))
            self.assertNotIn("/runs/", page.evaluate("location.hash"),
                             "the run started although the personal credential is missing")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_3_add_a_token_then_start(self):
        ctx, page, errors = self._page("/my-credentials")
        try:
            page.wait_for_selector(".page-head__title", timeout=20000)
            page.click("button:has-text('新建凭据')")
            page.wait_for_selector(".modal__title", timeout=8000)
            form = page.locator(".modal .cred-form")
            # The name is the type: no typing, and the field is not editable.
            page.select_option(".modal .cred-form select.select", "api")
            name_box = form.locator("input.input").first
            self.assertEqual("api", name_box.input_value())
            self.assertIsNotNone(name_box.get_attribute("readonly"),
                                 "the name of a personal credential is still editable")
            form.locator('[data-field="api_url"]').fill("https://jira.example.com")
            form.locator('[data-field="api_token"]').fill("secret-personal-token")
            page.click(".modal__foot button.btn--primary")
            page.wait_for_selector(".cred-item", timeout=10000)
            self.assertIn("api", page.inner_text(".cred-item"))
            self.assertNotIn("secret-personal-token", page.inner_text("body"),
                             "the plaintext token was echoed back into the page")
            self.assertEqual([], errors)
        finally:
            ctx.close()

        ctx, page, errors = self._page("/workflows")
        try:
            page.wait_for_selector(".wf-card__head", timeout=20000)
            page.click(".wf-card__head button.btn--primary")
            page.wait_for_selector(".modal__title", timeout=8000)
            page.wait_for_timeout(700)
            self.assertNotIn("未配置：api", page.inner_text(".modal"))
            page.click(".modal__foot button.btn--primary")
            page.wait_for_timeout(800)
            self.assertIn("/runs/", page.evaluate("location.hash"),
                          "the run did not start after the token was added")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_4_another_account_sees_nothing(self):
        ctx, page, errors = self._page("/my-credentials", session=self.admin_session)
        try:
            page.wait_for_selector(".page-head__title", timeout=20000)
            page.wait_for_timeout(500)
            self.assertIn("还没有个人凭据", page.inner_text("body"))
            self.assertEqual(0, page.locator(".cred-item").count())
            self.assertEqual([], errors)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
