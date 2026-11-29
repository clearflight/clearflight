"""The run page stopped rebuilding itself under the reader.

The complaint was physical: "on the run detail page, a step I expand — or the log tab — jumps and
flashes". Three separate causes, all of them the same mistake — redrawing the whole page when only
a number had moved:

  1. every poll (four seconds) and every step event called paint(), which replaced the tab body.
     A stage or step only knew whether it was open inside the component instance, so the redraw
     put it back to its status default: the panel the reader had just opened snapped shut.
  2. the log console was constructed from scratch on each redraw — a new node, every line rendered
     again, scroll position lost. Worse, the incremental list had been defeated by the update
     callback rewriting the key it was matched by, so from the third repaint on *every* line was
     recreated, not just the new one.
  3. a run event carries the run row without its stages, and the handler assigned it to the
     snapshot: the page briefly rendered "no stages yet" on every status change.

These assert the behaviour a reader would describe, not the markup: what is still open, whether
the console is still the same node, where it is scrolled to.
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


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _lines(prefix: str, count: int, pause: float = 0.0) -> str:
    """A shell loop that writes `count` log lines (optionally with a pause between them)."""
    body = f'for i in $(seq 1 {count}); do echo "{prefix} line $i"; '
    body += f"sleep {pause}; " if pause else ""
    return body + "done"


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestRunPageStability(unittest.TestCase):
    """One server, one administrator, three runs: a finished one with a long log, a finished one
    with three stages, and one that is still writing while the page is being watched."""

    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""
    session = ""
    run_busy = ""
    run_three = ""
    run_live = ""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-252-")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux252"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        # 300 lines: enough that the console scrolls in an 800px window.
        chatty = _lines("chatty", 300)
        Path(wf_dir, "busy.yml").write_text(
            "name: busy\ntrigger: auto\nstages:\n  - name: build\n    display: Build\n    steps:\n"
            "      - name: chatty\n        module: shell\n        args:\n"
            f"          cmd: '{chatty}'\n",
            encoding="utf-8")
        # Three stages, so the overview has something to open and scroll.
        Path(wf_dir, "three.yml").write_text(
            "name: three\ntrigger: auto\nstages:\n" + "".join(
                f"  - name: s{i}\n    display: S{i}\n    steps:\n"
                f"      - name: echo\n        module: shell\n"
                f"        args:\n          cmd: '{_lines('s%d' % i, 3)}'\n"
                for i in range(3)),
            encoding="utf-8")
        # ~40 seconds of logging: still running while the reader is looking at it.
        Path(wf_dir, "live.yml").write_text(
            "name: live\ntrigger: auto\nstages:\n  - name: build\n    display: Build\n    steps:\n"
            f"      - name: long\n        module: shell\n        args:\n"
            f"          cmd: '{_lines('long', 400, 0.1)}'\n",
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
        body = json.dumps({"username": "ux252", "password": "S3cure-elsewhere-9",
                           "display_name": "stability admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar, cls.opener = jar, opener
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        cls.run_busy = cls._make_run("busy")
        cls.run_three = cls._make_run("three")
        cls.run_live = cls._make_run("live", terminal=False)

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
        raise RuntimeError("server did not become ready within 40 seconds")

    @classmethod
    def _post(cls, path: str, body: dict) -> dict:
        csrf = next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")
        req = urllib.request.Request(cls._base() + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-ClearFlight-CSRF": csrf})
        try:
            with cls.opener.open(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _make_run(cls, workflow: str, terminal: bool = True) -> str:
        made = cls._post("/api/v1/runs", {"workflow": workflow})
        run_id = made.get("id", "")
        if not run_id:                                   # pragma: no cover
            raise RuntimeError(f"could not start a run of {workflow}: {made}")
        if not terminal:
            return run_id
        deadline = time.time() + 90
        while time.time() < deadline:
            with cls.opener.open(cls._base() + f"/api/v1/runs/{run_id}", timeout=10) as r:
                run = json.loads(r.read().decode())
            if run.get("status") in ("success", "failed", "canceled", "timed_out"):
                return run_id
            time.sleep(0.3)
        raise RuntimeError(f"run {run_id} did not finish within 90s")   # pragma: no cover

    def _open(self, run_id: str, width: int = 1440, height: int = 800, locale: str = "en"):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, locale=locale)
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        ctx.add_init_script(
            "localStorage.setItem('clearflight.ui.prefs', "
            "JSON.stringify({locale: '%s', theme: 'light'}));" % locale)
        pg = ctx.new_page()
        pg.goto(f"{self._base()}/#/runs/{run_id}", wait_until="domcontentloaded")
        pg.wait_for_selector(".run-tabpanel", timeout=25000)
        pg.wait_for_timeout(900)
        return ctx, pg

    @staticmethod
    def _tab(pg, name: str):
        pg.evaluate("""(prefix) => {
          const b = [...document.querySelectorAll('.tab')]
            .find((x) => x.textContent.trim().startsWith(prefix));
          if (b) b.click();
        }""", name)

    @staticmethod
    def _log_count(pg) -> int:
        text = pg.evaluate("""() => {
          const t = [...document.querySelectorAll('.tab')]
            .find((x) => x.textContent.trim().startsWith('Logs'));
          return t ? t.textContent.trim() : '';
        }""")
        digits = "".join(ch for ch in text if ch.isdigit())
        return int(digits) if digits else 0

    # ---------------------------------------------------------------- cases

    def test_a_stage_and_a_step_the_reader_opened_stay_open(self):
        """Open a stage, open a step, leave the tab and come back: both are still open.

        The redraw that destroyed them is not a special case — switching tab is one, so is the
        four-second poll — they all went through the same paint()."""
        ctx, pg = self._open(self.run_three)
        try:
            # A finished run starts compact: stage headers only.
            self.assertEqual(pg.locator(".step").count(), 0)
            pg.locator(".stage__head").first.click()
            pg.wait_for_timeout(200)
            self.assertGreater(pg.locator(".step__toggle").count(), 0)

            toggle = pg.locator(".step__toggle").first
            toggle.click()
            pg.wait_for_timeout(200)
            self.assertEqual(toggle.get_attribute("aria-expanded"), "true")

            self._tab(pg, "Logs")
            pg.wait_for_timeout(500)
            self._tab(pg, "Overview")
            pg.wait_for_timeout(500)

            self.assertEqual(pg.locator(".stage__head").first.get_attribute("aria-expanded"), "true",
                             "the stage closed itself on the redraw")
            self.assertEqual(pg.locator(".step__toggle").first.get_attribute("aria-expanded"), "true",
                             "the step closed itself on the redraw")
        finally:
            ctx.close()

    def test_the_console_is_the_same_node_at_the_same_scroll_offset(self):
        """The log tab keeps its node and its scroll position when the page redraws.

        A rebuilt console is not just slow: the reader loses the line they were reading."""
        ctx, pg = self._open(self.run_busy)
        try:
            self._tab(pg, "Logs")
            pg.wait_for_timeout(900)
            self.assertGreater(pg.locator(".log-line").count(), 50)

            pg.evaluate("() => { window.__view = document.querySelector('.log-view'); }")
            pg.evaluate("() => { document.querySelector('.log-view').scrollTop = 400; }")
            pg.wait_for_timeout(250)
            before = pg.evaluate("() => Math.round(document.querySelector('.log-view').scrollTop)")
            self.assertGreater(before, 300, "the console should be scrollable for this test to mean anything")

            self._tab(pg, "Overview")
            pg.wait_for_timeout(500)
            self._tab(pg, "Logs")
            pg.wait_for_timeout(700)

            same = pg.evaluate("() => window.__view === document.querySelector('.log-view')")
            after = pg.evaluate("() => Math.round(document.querySelector('.log-view').scrollTop)")
            self.assertTrue(same, "the console was rebuilt instead of being moved back into place")
            self.assertLessEqual(abs(after - before), 4,
                                 f"scroll position jumped from {before} to {after}")
        finally:
            ctx.close()

    def test_a_running_page_is_not_redrawn_for_every_log_line(self):
        """While a step is writing, the page stays put and only the count moves.

        This is the reported symptom: a page that "flashes" for as long as the run talks."""
        ctx, pg = self._open(self.run_live)
        try:
            # Let the run settle into its long step, so the transitions are behind us.
            pg.wait_for_timeout(1500)
            pg.evaluate("() => { window.__panel = document.querySelector('.run-tabpanel'); }")
            first = self._log_count(pg)
            live_before = pg.locator(".step__live-line").count()

            pg.wait_for_timeout(3000)

            same = pg.evaluate("() => window.__panel === document.querySelector('.run-tabpanel')")
            second = self._log_count(pg)
            live_after = pg.locator(".step__live-line").count()
            self.assertTrue(same, "the page was rebuilt while the step was only writing log lines")
            self.assertGreater(second, first, "the log count in the tab strip stopped following the run")
            # ...and the step's own console still grows, patched line by line rather than redrawn
            self.assertGreater(live_after, live_before,
                               "the live output under the running step stopped growing")
        finally:
            ctx.close()


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
