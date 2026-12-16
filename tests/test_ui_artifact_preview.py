"""Previewing a text artifact with a very long line keeps the dialog on screen.

The preview dialog lives in `.modal-backdrop` (CSS grid with `place-items: center`). With an
implicit `auto` track, a 200 KB single-line `<pre>` made the grid track ~1.4M pixels wide, so the
880px dialog was centred hundreds of thousands of pixels off-screen: the reader saw only the grey
backdrop while the preview API had answered 200 with content. The track is now capped at the
viewport (`minmax(0, 1fr)`) and the dialog stays where it belongs.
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

WORKFLOW = """\
name: preview-long-line
trigger: auto
stages:
  - name: build
    steps:
      - name: produce
        module: shell
        args:
          cmd: >-
            python3 -c "open('long.txt','w').write('A'*200000)"
    artifacts: ["long.txt"]
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(
    HAS_PLAYWRIGHT, "playwright is required (pip install playwright, playwright install chromium)")
class TestArtifactPreviewStaysOnScreen(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    session = ""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-ui-artifact-preview-")
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "preview-long-line.yml").write_text(WORKFLOW, encoding="utf-8")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_ui_art_preview"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_WORKFLOW_DIRS": wf_dir,
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        jar = http.cookiejar.CookieJar()
        cls.jar = jar
        cls.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "prevadmin", "password": "S3cure-elsewhere-9",
                           "display_name": "Preview admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST", headers={"Content-Type": "application/json"})
        with cls.opener.open(req, timeout=20):
            pass
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        made = cls._post("/api/v1/runs", {"workflow": "preview-long-line", "params": {}})
        cls.run_id = made.get("id", "")
        if not cls.run_id:                     # pragma: no cover
            raise RuntimeError(f"could not start the workflow: {made}")
        deadline = time.time() + 60
        while time.time() < deadline:
            run = json.loads(cls._get(f"/api/v1/runs/{cls.run_id}"))
            if run.get("status") in ("success", "failed", "canceled"):
                if run["status"] != "success":  # pragma: no cover
                    raise RuntimeError(f"workflow failed: {run.get('message')}")
                break
            time.sleep(0.2)
        else:                                  # pragma: no cover
            raise RuntimeError("workflow did not finish in 60s")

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
                except subprocess.TimeoutExpired:   # pragma: no cover
                    cls.proc.kill()

    @classmethod
    def _base(cls) -> str:
        return f"http://127.0.0.1:{cls.port}"

    @classmethod
    def _wait_ready(cls) -> None:
        url = cls._base() + "/api/v1/system/health"
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:     # pragma: no cover
                out = Path(cls.logpath).read_text(encoding="utf-8", errors="replace")[-2000:]
                raise RuntimeError(f"server failed to start:\n{out}")
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")  # pragma: no cover

    @classmethod
    def _get(cls, path: str) -> str:
        with cls.opener.open(cls._base() + path, timeout=20) as r:
            return r.read().decode()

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
        except Exception as e:                 # pragma: no cover
            return {"_error": str(e)}

    def test_long_single_line_preview_keeps_the_modal_inside_the_viewport(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        ctx.add_init_script(
            "localStorage.setItem('clearflight.ui.prefs',"
            " JSON.stringify({locale: 'zh-CN', theme: 'light'}));")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            page.goto(f"{self._base()}/#/runs/{self.run_id}", wait_until="domcontentloaded")
            page.wait_for_selector(".tabs", timeout=20000)
            page.click(".tab:has-text('产物')")
            page.wait_for_selector(".art-item", timeout=10000)
            page.locator(".art-item button.btn").first.click()
            page.wait_for_selector(".modal .code", timeout=10000)

            box = page.locator(".modal").bounding_box()
            self.assertIsNotNone(box)
            self.assertGreaterEqual(box["x"], 0, f"dialog starts off-screen: {box}")
            self.assertLessEqual(box["x"] + box["width"], 1280,
                                 f"dialog ends off-screen: {box}")
            self.assertIn("AAAA", page.locator(".modal .code").inner_text()[:100])
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
