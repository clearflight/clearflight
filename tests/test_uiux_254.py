"""Field explanations are an icon beside the name, not a paragraph under every control.

A release dialog stacked six grey lines under six controls; the form read as documentation and
the fields stopped standing out. The explanation now lives behind a "?" next to the label:
hover, keyboard focus or a tap opens a bubble, and the bubble is positioned from the icon's
rect so it can escape the dialog body's scroll container.

These cases drive the release dialog, the densest form in the product (pipeline + version + a
variable form + back-end + approval), and check the three things a reader would notice:
the paragraph is gone from the resting form, the bubble is readable and inside the viewport,
and a tap on a phone pins it rather than flickering.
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
class TestFieldHelp(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    jar = None
    opener = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-254-")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux254"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "quick.yml").write_text(
            "name: quick\ntrigger: auto\nvars:\n  greeting: hello\n  retries: 2\n"
            "stages:\n  - name: run\n    display: Run\n    steps:\n"
            "      - name: echo\n        module: shell\n        args:\n          cmd: 'echo ok'\n",
            encoding="utf-8")
        env["CLEARFLIGHT_WORKFLOW_DIRS"] = wf_dir

        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "ux254", "password": "S3cure-elsewhere-9",
                           "display_name": "form admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar, cls.opener = jar, opener
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        made = cls._post("/api/v1/components", {
            "name": "form-demo", "display": "Form demo",
            "pipelines": [{"name": "quick"}],
        })
        if "_status" in made:                       # pragma: no cover
            raise RuntimeError(f"could not create the demo component: {made}")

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

    def _page(self, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        page = ctx.new_page()
        page.goto(self._base() + "/#/", wait_until="domcontentloaded")
        page.wait_for_selector(".comp-card", timeout=20000)
        return ctx, page

    @staticmethod
    def _settle(page):
        """Wait out the dialog's fade-in.

        `.modal` arrives with `translateY(8px) scale(.99)` and takes ~180ms to settle. A click
        measured while it is still travelling can land beside a 15px "?" rather than on it, which
        looks exactly like "the tap did nothing" and made the phone case flaky on a slow machine.
        """
        page.wait_for_function(
            "() => { const m = document.querySelector('.modal');"
            " return !!m && getComputedStyle(m).transform === 'none'; }", timeout=5000)

    def _release_dialog(self, page):
        page.locator(".comp-card").first.click()
        dialog = page.locator(".modal")
        expect(dialog).to_be_visible()
        self._settle(page)
        expect(dialog.locator(".fhint").first).to_be_visible()
        return dialog

    # ---------------------------------------------------------------- cases

    def test_explanation_is_no_longer_a_line_under_the_field(self):
        """The old paragraph is in the DOM but not on screen until the "?" is asked."""
        ctx, page = self._page()
        try:
            dialog = self._release_dialog(page)
            hints = dialog.locator(".fhint")
            self.assertGreaterEqual(hints.count(), 4,
                                    "pipeline, version, params and the approval box each carry a ?")
            # These three used to sit under their controls, visible to everyone
            for sentence in ("Click a tag above to fill it in",
                             "the release runs only the selected one",
                             "Unchecked: manual steps without inputs pass automatically"):
                hidden = dialog.get_by_text(sentence, exact=False).first
                expect(hidden).to_be_hidden()
        finally:
            ctx.close()

    def test_hover_opens_a_bubble_that_stays_inside_the_viewport(self):
        ctx, page = self._page()
        try:
            dialog = self._release_dialog(page)
            icon = dialog.locator(".fhint").first
            icon.hover()
            tip = dialog.locator(".fhint__tip.is-open").first
            expect(tip).to_be_visible()
            self.assertTrue(tip.inner_text().strip(), "the bubble says nothing")
            box = tip.bounding_box()
            self.assertIsNotNone(box)
            view = page.viewport_size
            self.assertGreaterEqual(box["x"], 0, "bubble runs off the left edge")
            self.assertLessEqual(box["x"] + box["width"], view["width"] + 0.5,
                                 "bubble runs off the right edge")
            self.assertGreaterEqual(box["y"], 0, "bubble runs off the top")
            self.assertLessEqual(box["y"] + box["height"], view["height"] + 0.5,
                                 "bubble runs off the bottom")
            # Moving away puts it back: it is a hint, not a panel
            page.mouse.move(4, 4)
            expect(tip).to_be_hidden()
        finally:
            ctx.close()

    def test_a_tap_pins_the_bubble_on_a_phone(self):
        ctx, page = self._page(width=390, height=844)
        try:
            dialog = self._release_dialog(page)
            icon = dialog.locator(".fhint").first
            icon.click()
            tip = dialog.locator(".fhint__tip.is-open").first
            expect(tip).to_be_visible()
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0,
                "the bubble made the page scroll sideways")
            box = tip.bounding_box()
            self.assertLessEqual(box["x"] + box["width"], 390 + 0.5)
            # Tapping elsewhere dismisses it without closing the dialog
            page.locator(".modal__title").click()
            expect(tip).to_be_hidden()
            expect(dialog).to_be_visible()
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
