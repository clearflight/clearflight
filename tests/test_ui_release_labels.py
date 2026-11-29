"""Browser test for labels on the release page (2.18.0).

Why a browser test: the ledger is a wide table with three sticky columns and a header built
from server-side configuration. A checkbox column can line up in the API and still shift every
value one cell to the left on screen (that happened while building this), and the bulk bar can
talk to a route that was never declared before `/{release_id}`. So this walks the real flow:
tick two rows → label them → the chips appear → search by label narrows the ledger.

Everything runs against a throwaway instance with two components and a one-step workflow: the
test *writes* labels, and it must not touch `examples/`.
"""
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
from _ui_components import create as create_component  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover - browser layer only
    HAS_PLAYWRIGHT = False

WORKFLOW = """
name: ui-label-wf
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
class TestReleaseLabels(unittest.TestCase):
    proc = None
    port = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cf-rellabels-"))
        (cls.tmp / "wf").mkdir()
        (cls.tmp / "wf" / "ui-label-wf.yml").write_text(WORKFLOW, encoding="utf-8")

        cls.port = _free_port()
        cls.log_path = cls.tmp / "server.log"
        cls.log = open(cls.log_path, "w", encoding="utf-8", errors="replace")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uirellabels"),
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
        for name, display in (("rel-alpha", "release A"), ("rel-beta", "release B")):
            create_component(cls._base(), name, display=display, workflows=["ui-label-wf"])
        # Two ledger rows, created through the API so the page has something to list
        for comp, version in (("rel-alpha", "1.0.0"), ("rel-beta", "2.0.0")):
            made = cls._post("/api/v1/releases", {"component": comp, "version": version})
            assert made.get("id"), f"could not create a release: {made}"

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

    @classmethod
    def _get(cls, path: str):
        try:
            with urllib.request.urlopen(cls._base() + path, timeout=15) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _post(cls, path: str, payload: dict):
        req = urllib.request.Request(
            cls._base() + path, method="POST",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    def _page(self):
        pg = self.browser.new_page(viewport={"width": 1440, "height": 950}, locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}") if m.type == "error" else None)
        pg.goto(self._base() + "/#/releases", wait_until="domcontentloaded")
        pg.wait_for_selector(".release-table tbody tr", timeout=15000)
        return pg, errs

    # ------------------------------------------------------------------ cases

    def test_tick_two_releases_and_label_them(self):
        pg, errs = self._page()
        try:
            self.assertEqual(pg.locator(".release-table tbody tr").count(), 2)

            # Header and body must have the same number of cells, or every value sits under the
            # wrong heading (this is the regression that motivated the case).
            heads = pg.locator(".release-table thead th").count()
            cells = pg.locator(".release-table tbody tr").first.locator("td").count()
            self.assertEqual(heads, cells)

            pg.check('tr[data-key] >> nth=0 >> .rel-col-check .comp-check')
            pg.check('tr[data-key] >> nth=1 >> .rel-col-check .comp-check')
            self.assertIn("已选 2 个", pg.inner_text(".bulkbar"))

            pg.click(".bulkbar button:has-text('添加标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            pg.fill(".modal input.input", "hotfix, night")
            pg.click(".modal__foot button:has-text('添加标签')")

            pg.wait_for_selector(".rel-row__tags .chip:has-text('#hotfix')", timeout=10000)
            self.assertEqual(pg.locator(".rel-row__tags .chip:has-text('#night')").count(), 2,
                             "both selected releases must carry the night tag")

            ledger = self._get("/api/v1/releases?limit=10")
            got = {r["component"]: sorted(r["tags"]) for r in ledger["items"]}
            self.assertEqual(got["rel-alpha"], ["hotfix", "night"])
            self.assertEqual(got["rel-beta"], ["hotfix", "night"])

            # Search by one label, then by two (AND), then by something that is not there
            box = pg.locator("input[list=release-tag-options]")
            box.fill("hotfix")
            pg.wait_for_timeout(900)
            self.assertEqual(pg.locator(".release-table tbody tr").count(), 2)

            box.fill("hotfix night")
            pg.wait_for_timeout(900)
            self.assertEqual(pg.locator(".release-table tbody tr").count(), 2)

            box.fill("nope")
            pg.wait_for_timeout(900)
            self.assertEqual(pg.locator(".release-table tbody tr").count(), 0)
            self.assertIn("没有符合条件的发布", pg.inner_text("body"))

            self.assertEqual(errs, [], "release labels raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_remove_labels_from_selection(self):
        """Removal direction on the ledger: chips are what the selected releases carry."""
        ids = [r["id"] for r in self._get("/api/v1/releases?limit=10")["items"]]
        self._post("/api/v1/releases/tags", {"ids": ids, "add": ["doomed", "keep"]})

        pg, errs = self._page()
        try:
            pg.check('tr[data-key] >> nth=0 >> .rel-col-check .comp-check')
            pg.check('tr[data-key] >> nth=1 >> .rel-col-check .comp-check')
            pg.click(".bulkbar button:has-text('移除标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            self.assertIn("从 2 条发布移除标签", pg.inner_text(".modal"))
            self.assertEqual(pg.locator(".modal .chip--pick:has-text('#doomed')").count(), 1,
                             "a tag carried by a selected release must be offered as a candidate")
            self.assertEqual(pg.locator(".modal .chip--pick:has-text('#reload-check')").count(), 0)

            pg.click(".modal .chip--pick:has-text('#doomed')")
            self.assertIn("#doomed", pg.inner_text('.modal [data-role="label-preview"]'))
            pg.click(".modal__foot button:has-text('移除标签')")
            pg.wait_for_timeout(1500)

            ledger = self._get("/api/v1/releases?limit=10")["items"]
            for rel in ledger:
                self.assertNotIn("doomed", rel["tags"], "doomed must be removed from every release")
                self.assertIn("keep", rel["tags"], "a tag nobody named must not be removed along the way")
            self.assertNotIn("#doomed", pg.inner_text(".release-table"))
            self.assertEqual(errs, [], "removing labels raised JS errors:\n" + "\n".join(errs))
        finally:
            # In `finally`: a failing assertion must not leave extra chips on both rows, or the
            # next case (which expects exactly hotfix + night, and only 3 chips per row) goes red
            self._post("/api/v1/releases/tags", {"ids": ids, "remove": ["doomed", "keep"]})
            pg.close()

    def test_select_all_in_header_ticks_every_row(self):
        """The header checkbox has to paint the rows, not just fill the Set.

        Shipped 2.18.0 with `syncSelection()` only toggling a class: ticking "all" showed
        the bar read "已选 6 个" while every row checkbox stayed unticked, so the page looked
        broken and the selection looked lost.
        """
        pg, errs = self._page()
        try:
            master = pg.locator(".release-table thead .comp-check")
            master.check()
            self.assertEqual(pg.locator(".release-table tbody .comp-check:checked").count(), 2,
                             "after selecting all from the header every row checkbox must be ticked")
            self.assertIn("已选 2 个", pg.inner_text(".bulkbar"))
            self.assertFalse(master.evaluate("el => el.indeterminate"),
                             "select-all must not be left indeterminate")

            master.uncheck()
            self.assertEqual(pg.locator(".release-table tbody .comp-check:checked").count(), 0)
            self.assertFalse(pg.locator(".bulkbar").is_visible())

            # One row of two: header is half-checked, never blank
            pg.check('tr[data-key] >> nth=0 >> .rel-col-check .comp-check')
            self.assertTrue(master.evaluate("el => el.indeterminate"))
            self.assertIn("已选 1 个", pg.inner_text(".bulkbar"))
            self.assertEqual(errs, [], "header select-all raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_labels_survive_a_reload(self):
        pg, errs = self._page()
        try:
            first = pg.locator(".release-table tbody tr").first
            component = first.locator(".rel-row__title").inner_text()
            pg.check('tr[data-key] >> nth=0 >> .rel-col-check .comp-check')
            pg.click(".bulkbar button:has-text('添加标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            pg.fill(".modal input.input", "reload-check")
            pg.click(".modal__foot button:has-text('添加标签')")
            pg.wait_for_timeout(1200)

            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_selector(".release-table tbody tr", timeout=15000)
            self.assertIn("#reload-check", pg.inner_text(".release-table"))
            self.assertEqual(errs, [])

            # Clean up so the other case (which asserts an exact two-tag list) is not affected.
            # Locate the row by component name, not by position: the ledger is newest-first and
            # "the first row" is a different row on every run.
            rid = next(r["id"] for r in self._get("/api/v1/releases?limit=10")["items"]
                       if r["component"] == component)
            self._post("/api/v1/releases/tags", {"ids": [rid], "remove": ["reload-check"]})
        finally:
            pg.close()


if __name__ == "__main__":
    unittest.main()
