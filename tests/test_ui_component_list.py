"""Browser test for the component list's width tier and its column picker (3.2.3).

Two behaviours that only exist in the browser: the page widens itself when the table is on screen
(a class the router cannot decide, because it depends on the view, not the route), and the reader
can turn columns off. Neither is observable from the API, and both fail silently when they fail --
a page that stays narrow or a checkbox that does nothing looks like a design choice.

Its own database and data directory, components created over HTTP: the registry has no file entry
point.
"""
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
from _ui_components import create as create_component  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover - browser layer only
    HAS_PLAYWRIGHT = False

WORKFLOW = """
name: list-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestComponentListColumns(unittest.TestCase):
    proc = None
    port = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cf-complist-"))
        (cls.tmp / "wf").mkdir()
        (cls.tmp / "wf" / "list-wf.yml").write_text(WORKFLOW, encoding="utf-8")
        cls.port = _free_port()
        cls.log_path = cls.tmp / "server.log"
        cls.log = open(cls.log_path, "w", encoding="utf-8", errors="replace")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_complist"),
               "CLEARFLIGHT_DATA_DIR": str(cls.tmp / "data"),
               "CLEARFLIGHT_WORKFLOW_DIRS": str(cls.tmp / "wf"),
               "CLEARFLIGHT_LOG_DIR": str(cls.tmp / "logs"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()
        for name, display, owner in (("col-alpha", "Col A", "platform"),
                                     ("col-beta", "Col B", "platform"),
                                     ("col-gamma", "Col C", "search")):
            create_component(cls._base(), name, display=display, owner=owner,
                             workflows=["list-wf"])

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
            if cls.proc:
                cls.proc.terminate()
                try:
                    cls.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:      # pragma: no cover
                    cls.proc.kill()
            cls.log.close()

    # ------------------------------------------------------------------ helpers

    @classmethod
    def _base(cls) -> str:
        return f"http://127.0.0.1:{cls.port}"

    @classmethod
    def _wait_ready(cls) -> None:
        url = cls._base() + "/api/v1/system/health"
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:
                raise RuntimeError("server exited:\n" + cls.log_path.read_text(encoding="utf-8")[-2000:])
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")

    def _page(self, width: int = 1920):
        pg = self.browser.new_page(viewport={"width": width, "height": 1000}, locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}") if m.type == "error" else None)
        pg.goto(self._base() + "/#/", wait_until="domcontentloaded")
        pg.wait_for_selector(".comp-card", timeout=15000)
        return pg, errs

    @staticmethod
    def _content(pg):
        return pg.evaluate("""() => {
          const c = document.querySelector('.app__content');
          return { w: Math.round(c.getBoundingClientRect().width),
                   wide: c.classList.contains('app__content--wide') };
        }""")

    def _to_list(self, pg):
        pg.click("button.seg__item:has-text('列表')")
        pg.wait_for_selector(".comp-table tbody tr", timeout=10000)

    # ------------------------------------------------------------------ cases

    def test_both_views_take_the_wide_tier(self):
        """The component page follows the release ledger at 1920: the grid spends extra width on
        more columns and the table on its six columns, in both views."""
        pg, errs = self._page()
        try:
            cards = self._content(pg)
            self.assertTrue(cards["wide"], "the card grid did not take the wide tier")
            self.assertGreaterEqual(cards["w"], 1600,
                                    f"the card grid stayed at {cards['w']}px at 1920")

            self._to_list(pg)
            pg.wait_for_timeout(400)
            table = self._content(pg)
            self.assertTrue(table["wide"], "the table view did not take the wide tier")
            self.assertGreaterEqual(table["w"], 1600,
                                    f"the table view stayed at {table['w']}px at 1920")

            pg.click("button.seg__item:has-text('卡片')")
            pg.wait_for_selector(".comp-card", timeout=10000)
            pg.wait_for_timeout(300)
            back = self._content(pg)
            self.assertTrue(back["wide"], "the grid lost the wide tier after leaving the table")
            self.assertGreaterEqual(back["w"], 1600,
                                    f"the card grid shrank to {back['w']}px at 1920")
            self.assertEqual(errs, [], f"the page logged errors: {errs}")
        finally:
            pg.close()

    def test_a_column_turned_off_stays_off_after_a_reload(self):
        pg, errs = self._page()
        try:
            self._to_list(pg)
            pg.click("button:has-text('显示列')")
            pg.wait_for_selector(".col-pick__row", timeout=8000)
            # click(), not uncheck(): the row list is rebuilt on change, and uncheck() re-reads
            # the state of an element that no longer exists
            pg.locator(".col-pick__row", has_text="负责人").locator("input").click()
            pg.locator(".modal button", has_text="应用").first.click()
            pg.wait_for_timeout(600)

            # Visibility, not header text: all_inner_texts() still returns text for a
            # display:none cell, and "the column is gone" means the reader cannot see it.
            self.assertFalse(pg.locator(".comp-table thead th.comp-col-owner").is_visible(),
                             "the column was still drawn after being turned off")
            self.assertTrue(pg.locator(".comp-table tbody td.comp-col-acts").first.is_visible(),
                            "the release button must never disappear")

            # Both choices live in localStorage: a reload has to come back to the same table
            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_selector(".comp-table tbody tr", timeout=15000)
            self.assertFalse(pg.locator(".comp-table thead th.comp-col-owner").is_visible(),
                             "the column came back after a reload")
            self.assertEqual(errs, [], f"the page logged errors: {errs}")
        finally:
            pg.close()

    def test_export_all_components_from_toolbar(self):
        """The Export button downloads every component; choosing CSV gives the CSV file."""
        pg, errs = self._page()
        try:
            pg.click("button[data-role='export-components']")
            pg.wait_for_selector(".modal", timeout=8000)
            pg.locator(".modal label", has_text="CSV").locator("input").check()
            with pg.expect_download(timeout=15000) as dl:
                pg.locator(".modal button", has_text="导出").last.click()
            download = dl.value
            self.assertTrue(download.suggested_filename.endswith(".csv"),
                            f"unexpected file name: {download.suggested_filename}")
            body = Path(download.path()).read_text(encoding="utf-8-sig")
            self.assertIn("name,display,description", body.splitlines()[0])
            self.assertIn("col-alpha", body)
            self.assertIn("col-beta", body)
            self.assertEqual(errs, [], f"the page logged errors: {errs}")
        finally:
            pg.close()

    def test_the_last_column_cannot_be_turned_off(self):
        """A table with no columns is not a preference: the picker disables the last one."""
        pg, _ = self._page()
        try:
            self._to_list(pg)
            pg.click("button:has-text('显示列')")
            pg.wait_for_selector(".col-pick__row", timeout=8000)
            for label in ("标签", "版本号", "最近发布"):
                pg.locator(".col-pick__row", has_text=label).locator("input").click()
                pg.wait_for_timeout(120)
            owner = pg.locator(".col-pick__row", has_text="负责人").locator("input")
            self.assertTrue(owner.is_disabled(), "the last visible column could still be turned off")
        finally:
            pg.close()


if __name__ == "__main__":
    unittest.main()
