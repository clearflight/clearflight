"""A template with no fields previews as an empty form, not as a dead page.

DFX-006 (black-box report CF-TEST-20261114-02): create a component template, add nothing, press
"Preview" — the whole editor disappeared behind a "Spread syntax requires ...iterable" error and
the only way back was a reload. `SchemaForm`'s body returned a single node when a template had no
fields and an array otherwise, and the caller spread it unconditionally, so the empty case threw.

These cases drive the exact reported path (create through the dialog, then preview) and the
opposite one (a template that does have fields still draws its form), because "fixed" must not
mean "renders nothing".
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
    from playwright.sync_api import expect, sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover
    HAS_PLAYWRIGHT = False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(
    HAS_PLAYWRIGHT, "playwright is required (pip install playwright, playwright install chromium)")
class TestEmptyTemplatePreview(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    jar = None
    opener = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-255-")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux255"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "quick.yml").write_text(
            "name: quick\ntrigger: auto\nstages:\n  - name: run\n    display: Run\n    steps:\n"
            "      - name: echo\n        module: shell\n        args:\n          cmd: 'echo ok'\n",
            encoding="utf-8")
        env["CLEARFLIGHT_WORKFLOW_DIRS"] = wf_dir

        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        # The first account of a fresh database is the system administrator, and a template is an
        # administrator-only page
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "ux255", "password": "S3cure-elsewhere-9",
                           "display_name": "template admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar, cls.opener = jar, opener
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        filled = cls._post("/api/v1/component-templates", {
            "name": "filled-tpl", "display": "Filled template",
            "fields": [
                {"key": "runtime", "label": "Runtime", "type": "text"},
                {"key": "replicas", "label": "Replicas", "type": "number"},
            ],
        })
        if "_status" in filled:                     # pragma: no cover
            raise RuntimeError(f"could not create the filled template: {filled}")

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
        url = cls._base() + "/api/v1/system/health"
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:            # pragma: no cover
                out = Path(cls.logpath).read_text(encoding="utf-8", errors="replace")[-2000:]
                raise RuntimeError(f"server failed to start:\n{out}")
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")   # pragma: no cover

    @classmethod
    def _post(cls, path: str, body: dict) -> dict:
        csrf = next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")
        req = urllib.request.Request(cls._base() + path, data=json.dumps(body).encode(),
                                     method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-ClearFlight-CSRF": csrf})
        try:
            with cls.opener.open(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:            # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode(errors="replace")}

    @staticmethod
    def _settle(page):
        """Wait out the create dialog's fade-in before typing into it."""
        page.wait_for_function(
            "() => { const m = document.querySelector('.modal');"
            " return !!m && getComputedStyle(m).transform === 'none'; }", timeout=5000)

    def _page(self):
        """Open the template page and return (context, page, collected page errors)."""
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(self._base() + "/#/component-templates", wait_until="domcontentloaded")
        page.wait_for_selector(".tpl-list__item", timeout=20000)
        return ctx, page, errors

    # ---------------------------------------------------------------- cases

    def test_a_template_created_empty_previews_without_taking_the_page_down(self):
        """The reported path: new template, add nothing, press Preview."""
        ctx, page, errors = self._page()
        try:
            page.get_by_role("button", name="+ New template", exact=True).click()
            dialog = page.locator(".modal").last
            expect(dialog).to_be_visible()
            self._settle(page)
            dialog.locator("input").first.fill("qa-empty-template")
            dialog.get_by_role("button", name="Create", exact=True).click()

            editor = page.locator(".tpl-editor")
            expect(editor.locator(".tpl-editor__title")).to_have_text(
                "qa-empty-template", timeout=15000)
            page.get_by_role("button", name="Preview", exact=True).click()

            preview = page.locator(".tpl-preview")
            expect(preview).to_be_visible()
            expect(preview).to_contain_text("no fields yet")
            # The crash was thrown into the window, which is what put the error toast on screen
            page.wait_for_timeout(600)
            self.assertEqual(errors, [], "the preview threw")
            self.assertEqual(page.locator(".toast--error").count(), 0, "an error was reported")
            # And the editor is still usable: the reported symptom was that every button was dead
            self.assertEqual(page.get_by_role("button", name="Save", exact=True).count(), 1)
            page.get_by_role("button", name="Edit", exact=True).click()
            add = page.get_by_role("button", name="+ Add field", exact=True)
            expect(add).to_be_visible(timeout=5000)
        finally:
            ctx.close()

    def test_a_template_with_fields_still_draws_its_form(self):
        """The empty case must not have been 'fixed' by rendering nothing at all."""
        ctx, page, errors = self._page()
        try:
            page.locator(".tpl-list__item", has_text="filled-tpl").click()
            expect(page.locator(".tpl-editor__title")).to_have_text("Filled template")
            page.get_by_role("button", name="Preview", exact=True).click()

            preview = page.locator(".tpl-preview")
            expect(preview).to_be_visible()
            expect(preview).to_contain_text("Runtime")
            expect(preview).to_contain_text("Replicas")
            self.assertEqual(preview.locator("input").count(), 2,
                             "one control per field")
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
