"""The list pager can go back, and it says where it is.

Report CF-TEST-20261114-01 (DEF-001 … DEF-005) was a black-box pass over the three list pages.
Two of the five findings were real bugs, not polish:

  * "Previous" from page 3 landed on page 1. The pages kept one cursor — the one that opens the
    *next* page — and implemented "Previous" by clearing it, and an empty cursor means page 1.
    Page 2 was unreachable from page 3, and the ledger looked like it had reset itself.
  * Two quick clicks on "Next" advanced one page, not two: the handler read the cursor that only
    moves after the first response, so both clicks sent the same cursor.

The rest were "where am I" gaps: no page number, no rows-per-page choice, and nothing in the URL,
so a refresh or a shared link always started over at page 1.

These cases drive the credentials list (41 rows, four pages of ten) and the runs list, which has
its own load path — the pager is one module, but the two pages wire it up separately.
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


@unittest.skipUnless(
    HAS_PLAYWRIGHT, "playwright is required (pip install playwright, playwright install chromium)")
class TestListPager(unittest.TestCase):
    """41 credentials (three pages at the 20-row default) and 25 runs (two).

    Runs stop at 25 because starting one is rate limited to 30 per minute per client; the
    three-page walk back — where the defect was — is covered on the credentials list, which
    shares the same pager module."""

    proc = None
    port = 0
    browser = None
    pw = None
    jar = None
    opener = None
    session = ""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-253-")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux253"),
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

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "ux253", "password": "S3cure-elsewhere-9",
                           "display_name": "pager admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar, cls.opener = jar, opener
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        # Names sort ascending, so what lands on each page is knowable without reading them back:
        # page 1 = pg01…pg20, page 2 = pg21…pg40, page 3 = pg41.
        for i in range(1, 42):
            made = cls._post("/api/v1/credentials", {
                "name": f"pg{i:02d}", "type": "api",
                "inputs": {"api_url": "https://example.test", "api_token": f"tok-{i}"},
            })
            if "_status" in made:                       # pragma: no cover
                raise RuntimeError(f"could not create credential pg{i:02d}: {made}")
        # Sequential: the engine accepts eight concurrent runs, and this class only needs rows
        # in the list, not parallelism.
        for _ in range(25):
            cls._finished_run()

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
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _finished_run(cls) -> None:
        made = cls._post("/api/v1/runs", {"workflow": "quick"})
        run_id = made.get("id")
        if not run_id:                                   # pragma: no cover
            raise RuntimeError(f"could not start a run: {made}")
        deadline = time.time() + 60
        while time.time() < deadline:
            with cls.opener.open(cls._base() + f"/api/v1/runs/{run_id}", timeout=10) as r:
                run = json.loads(r.read().decode())
            if run.get("status") in ("success", "failed", "canceled", "timed_out"):
                return
            time.sleep(0.2)
        raise RuntimeError(f"run {run_id} did not finish within 60s")   # pragma: no cover

    def _open(self, path: str, width: int = 1440, height: int = 900, locale: str = "en"):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, locale=locale)
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        prefs = ("localStorage.setItem('clearflight.ui.prefs', "
                 "JSON.stringify({locale: '%s', theme: 'light'}));" % locale)
        ctx.add_init_script(prefs)
        pg = ctx.new_page()
        pg.goto(f"{self._base()}/#{path}", wait_until="domcontentloaded")
        pg.wait_for_selector(".pager", timeout=25000)
        pg.wait_for_timeout(500)
        return ctx, pg

    @staticmethod
    def _first_cred(pg) -> str:
        return pg.eval_on_selector(".cred-item .cred-item__title span",
                                   "e => e.textContent.trim()")

    @staticmethod
    def _pager_text(pg) -> str:
        return pg.eval_on_selector(".pager__info", "e => e.textContent.trim()")

    @staticmethod
    def _page_number(pg) -> int:
        text = pg.eval_on_selector(".pager__info", "e => e.textContent.trim()")
        digits = "".join(ch for ch in text.split("·")[0] if ch.isdigit())
        return int(digits) if digits else 0

    def _click(self, pg, label: str):
        """Click a pager button, then wait for the pager to report a different page.

        This waited a fixed 700ms, which is what made the file flaky in a full run:
        under load the request outlived the sleep, so the next line read the previous
        page's rows and every page looked like page 1. Waiting on the text the pager
        renders (page number plus row range) is the same signal a reader uses.
        """
        before = self._pager_text(pg)
        pg.eval_on_selector_all(".pager button", """(els, want) => {
          const b = els.find((x) => x.textContent.trim() === want);
          if (b) b.click();
        }""", label)
        pg.wait_for_function(
            """(was) => {
                 const el = document.querySelector('.pager__info');
                 return !!el && el.textContent.trim() !== was;
               }""", arg=before, timeout=20000)
        pg.wait_for_timeout(150)

    # ---------------------------------------------------------------- DEF-001

    def test_previous_returns_to_the_previous_page_not_the_first(self):
        """Page 3 → Previous → page 2, with page 2's rows on screen."""
        ctx, pg = self._open("/credentials")
        try:
            first_1 = self._first_cred(pg)
            self._click(pg, "Next")
            first_2 = self._first_cred(pg)
            self._click(pg, "Next")
            first_3 = self._first_cred(pg)
            self.assertEqual(len({first_1, first_2, first_3}), 3, "the pages are not distinct")

            self._click(pg, "Previous")
            self.assertEqual(self._first_cred(pg), first_2,
                             "Previous from page 3 went somewhere other than page 2")
            self.assertEqual(self._page_number(pg), 2)
        finally:
            ctx.close()

    def test_the_runs_list_pages_back_the_same_way(self):
        """The runs page wires the pager up itself: next, then back, with the right cursor.

        Two pages are enough here — the cursor that opens page 2 is the one Previous has to use,
        and clearing it instead sent the reader to page 1 only because page 1 *is* the empty
        cursor; on a two-page list this case still catches a pager that forgets the stack when
        it comes back forward."""
        ctx, pg = self._open("/runs")
        try:
            first_1 = pg.eval_on_selector(".run-item", "e => e.dataset.key")
            self._click(pg, "Next")
            first_2 = pg.eval_on_selector(".run-item", "e => e.dataset.key")
            self.assertNotEqual(first_1, first_2, "Next did not turn the page")
            self.assertEqual(self._page_number(pg), 2)

            self._click(pg, "Previous")
            self.assertEqual(pg.eval_on_selector(".run-item", "e => e.dataset.key"), first_1)
            self.assertEqual(self._page_number(pg), 1)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- DEF-002

    def test_two_quick_clicks_on_next_advance_one_page(self):
        """A slow answer and a second click: the pager is busy, so the click is not sent.

        Two cursors used to be read from the same state, so both requests asked for the page
        after page 1 and the list advanced once — the report's DEF-002."""
        ctx, pg = self._open("/credentials")
        try:
            seen = []

            def note(request):
                if "/api/v1/credentials?" in request.url:
                    seen.append(request.url)

            pg.on("request", note)

            def slow(route):
                time.sleep(0.45)
                route.continue_()

            pg.route("**/api/v1/credentials?*", slow)
            pg.eval_on_selector_all(".pager button", """(els) => {
              const b = els.find((x) => x.textContent.trim() === 'Next');
              if (b) { b.click(); setTimeout(() => b.click(), 70); }
            }""")
            pg.wait_for_timeout(1800)

            cursored = [u for u in seen if "cursor=" in u and "cursor=&" not in u]
            self.assertEqual(len(cursored), 1,
                             f"the second click sent another request: {cursored}")
            self.assertEqual(self._page_number(pg), 2)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- DEF-003

    def test_the_pager_says_which_page_and_which_rows(self):
        ctx, pg = self._open("/credentials")
        try:
            first = self._pager_text(pg)
            self.assertIn("Page 1", first)
            self.assertIn("1–20", first)
            self._click(pg, "Next")
            self.assertEqual(self._pager_text(pg).split("·")[0].strip(), "Page 2")
            self.assertIn("21–40", self._pager_text(pg))
        finally:
            ctx.close()

    def test_the_pager_speaks_chinese_on_a_chinese_ui(self):
        ctx, pg = self._open("/credentials", locale="zh-CN")
        try:
            pg.wait_for_timeout(300)
            text = self._pager_text(pg)
            self.assertIn("第 1 页", text)
            self.assertNotIn("Page", text)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- DEF-004

    def test_the_page_number_survives_a_refresh_and_can_be_shared(self):
        ctx, pg = self._open("/credentials")
        try:
            self._click(pg, "Next")
            self._click(pg, "Next")
            self.assertIn("page=3", pg.url)
            wanted = self._first_cred(pg)

            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_selector(".pager", timeout=25000)
            pg.wait_for_timeout(1200)
            self.assertEqual(self._page_number(pg), 3,
                             "a refresh dropped the reader back to page 1")
            self.assertEqual(self._first_cred(pg), wanted)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- DEF-005

    def test_rows_per_page_is_a_choice(self):
        """41 rows at 50 per page is one page; the URL records the size."""
        ctx, pg = self._open("/credentials")
        try:
            pg.select_option(".pager__size select", "50")
            pg.wait_for_timeout(900)
            self.assertIn("size=50", pg.url)
            self.assertEqual(self._page_number(pg), 1)
            self.assertIn("1–41", self._pager_text(pg))
            self.assertTrue(pg.eval_on_selector(
                ".pager button[disabled]", "e => e.textContent.trim() === 'Previous'"))
        finally:
            ctx.close()

    # ---------------------------------------------------------------- U14 / U13

    def test_the_ends_are_disabled(self):
        ctx, pg = self._open("/credentials")
        try:
            self.assertTrue(pg.eval_on_selector(
                ".pager button[disabled]", "e => e.textContent.trim() === 'Previous'"),
                "Previous is live on page 1")
            for _ in range(2):
                self._click(pg, "Next")
            self.assertEqual(self._page_number(pg), 3)
            disabled = pg.eval_on_selector_all(
                ".pager button[disabled]", "els => els.map((e) => e.textContent.trim())")
            self.assertIn("Next", disabled, "Next is live on the last page")
        finally:
            ctx.close()

    def test_a_filter_and_a_page_number_travel_together(self):
        ctx, pg = self._open("/credentials")
        try:
            pg.fill(".toolbar input.input", "pg")
            pg.press(".toolbar input.input", "Enter")
            pg.wait_for_timeout(900)
            self._click(pg, "Next")
            self.assertIn("q=pg", pg.url)
            self.assertIn("page=2", pg.url)
            self.assertEqual(pg.input_value(".toolbar input.input"), "pg",
                             "the filter box lost its value while paging")
            self.assertIn("21–40", self._pager_text(pg))
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
