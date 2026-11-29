"""Browser test for the component list view and bulk labels (2.17.0).

Why a browser test and not just API cases: everything here is wiring — a toggle, a checkbox,
a modal, a repaint. The backend can be perfect and the button can still do nothing (wrong
selector, wrong field name, event swallowed by the row's own click handler). This walks the
real flow once: switch to list → select two → label them → reload and still see the labels.

It runs against a **temporary data directory with its own database**, and creates its
components through the API -- the registry has no file entry point any more.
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
name: label-wf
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
class TestComponentListLabels(unittest.TestCase):
    proc = None
    port = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cf-labels-"))
        (cls.tmp / "wf").mkdir()
        (cls.tmp / "wf" / "label-wf.yml").write_text(WORKFLOW, encoding="utf-8")

        cls.port = _free_port()
        cls.log_path = cls.tmp / "server.log"
        cls.log = open(cls.log_path, "w", encoding="utf-8", errors="replace")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uilabels"),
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
        for name, display in (("label-alpha", "label A"), ("label-beta", "label B"),
                              ("label-gamma", "label C")):
            create_component(cls._base(), name, display=display, owner="platform",
                             workflows=["label-wf"])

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
    def _api(cls, method: str, path: str):
        req = urllib.request.Request(cls._base() + path, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover - surfaces in assertions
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
        pg = self.browser.new_page(viewport={"width": 1400, "height": 950}, locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}") if m.type == "error" else None)
        pg.goto(self._base() + "/#/", wait_until="domcontentloaded")
        pg.wait_for_selector(".comp-card", timeout=15000)
        return pg, errs

    # ------------------------------------------------------------------ cases

    def test_switch_to_list_select_and_label(self):
        pg, errs = self._page()
        try:
            pg.click("button.seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-table tbody tr", timeout=10000)
            self.assertEqual(pg.locator(".comp-table tbody tr").count(), 3)

            # Pick by name, not by position: rows are sorted by display name, and CJK collation
            # is not the order a human would guess.
            pg.check('tr[data-key="label-alpha"] .comp-check')
            pg.check('tr[data-key="label-beta"] .comp-check')
            self.assertIn("已选 2 个", pg.inner_text(".bulkbar"))
            self.assertTrue(pg.locator(".bulkbar").is_visible())

            pg.click(".bulkbar button:has-text('添加标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            pg.fill(".modal input.input", "prod, core")
            pg.click(".modal__foot button:has-text('添加标签')")

            # The row repaints from the API response, so the chip is the proof the round-trip worked
            # Target the labels column, not the compact copy that only exists for narrow screens
            pg.wait_for_selector(".comp-table td.comp-col-tags .chip:has-text('#prod')", timeout=10000)
            self.assertEqual(pg.locator(".comp-table td.comp-col-tags .chip:has-text('#core')").count(), 2,
                             "both selected components must carry the core tag")

            got = {c["name"]: c["tags"] for c in self._api("GET", "/api/v1/components")}
            self.assertEqual(sorted(got["label-alpha"]), sorted(["prod", "core"]))
            self.assertEqual(sorted(got["label-beta"]), sorted(["prod", "core"]))
            self.assertEqual(got["label-gamma"], [],
                             "an unselected component must not be tagged along the way")

            # Choice of layout survives a reload (localStorage), together with the labels
            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_selector(".comp-table tbody tr", timeout=15000)
            self.assertIn("#prod", pg.inner_text(".comp-table"))

            self.assertEqual(errs, [], "list view / bulk label raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_remove_labels_from_selection(self):
        """Removal: candidates are what the selection carries, not the whole registry.

        The API applies `remove` to every selected object and ignores the ones that never had
        the label, so the dialog has to show "3 of 6 have this label" *before* the click —
        otherwise a half-applied removal looks like a bug.
        """
        # A label only gamma carries: it must not show up in a candidate list built from alpha+beta
        self._post("/api/v1/components/tags", {"names": ["label-gamma"], "add": ["gamma-only"]})

        pg, errs = self._page()
        try:
            pg.click("button.seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-table tbody tr", timeout=10000)

            pg.check('tr[data-key="label-alpha"] .comp-check')
            pg.check('tr[data-key="label-beta"] .comp-check')
            pg.click(".bulkbar button:has-text('添加标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            pg.fill(".modal input.input", "doomed, keep")
            pg.click(".modal__foot button:has-text('添加标签')")
            pg.wait_for_timeout(1500)

            pg.check('tr[data-key="label-alpha"] .comp-check')
            pg.check('tr[data-key="label-beta"] .comp-check')
            pg.click(".bulkbar button:has-text('移除标签')")
            pg.wait_for_selector(".modal", timeout=8000)
            self.assertIn("从 2 个组件移除标签", pg.inner_text(".modal"))
            self.assertEqual(pg.locator(".modal .chip--pick:has-text('#doomed')").count(), 1)
            self.assertEqual(pg.locator(".modal .chip--pick:has-text('#keep')").count(), 1)
            self.assertEqual(pg.locator(".modal .chip--pick:has-text('#gamma-only')").count(), 0,
                             "a tag on an unselected component must not appear among the candidates")

            pg.click(".modal .chip--pick:has-text('#doomed')")
            self.assertIn("#doomed", pg.inner_text('.modal [data-role="label-preview"]'))
            # The clicked candidate has to look clicked, or people click it again and wonder
            self.assertEqual(
                pg.locator(".modal .chip--pick:has-text('#doomed')").get_attribute("aria-pressed"),
                "true")
            pg.click(".modal__foot button:has-text('移除标签')")
            pg.wait_for_timeout(1500)

            got = {c["name"]: c["tags"] for c in self._api("GET", "/api/v1/components")}
            self.assertEqual(sorted(got["label-alpha"]), ["keep"])
            self.assertEqual(sorted(got["label-beta"]), ["keep"])
            self.assertEqual(got["label-gamma"], ["gamma-only"],
                             "an unselected component must not be changed along the way")
            # Later cases assert an exact tag list: leave the registry the way we found it
            self.assertEqual(errs, [], "removing labels raised JS errors:\n" + "\n".join(errs))
        finally:
            # In `finally`: a failing assertion must not leak labels into the next case
            self._post("/api/v1/components/tags",
                       {"names": ["label-alpha", "label-beta"], "remove": ["doomed", "keep"]})
            self._post("/api/v1/components/tags",
                       {"names": ["label-gamma"], "remove": ["gamma-only"]})
            pg.close()

    def test_select_all_in_header_ticks_every_row(self):
        """Same regression as the release ledger: header checkbox must tick the row boxes."""
        pg, errs = self._page()
        try:
            pg.click("button.seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-table tbody tr", timeout=10000)

            master = pg.locator(".comp-table thead .comp-check")
            master.check()
            self.assertEqual(pg.locator(".comp-table tbody .comp-check:checked").count(), 3,
                             "after selecting all from the header every row checkbox must be ticked")
            self.assertIn("已选 3 个", pg.inner_text(".bulkbar"))
            self.assertFalse(master.evaluate("el => el.indeterminate"),
                             "select-all must not be left indeterminate")

            master.uncheck()
            self.assertEqual(pg.locator(".comp-table tbody .comp-check:checked").count(), 0)
            self.assertFalse(pg.locator(".bulkbar").is_visible())

            pg.check('tr[data-key="label-alpha"] .comp-check')
            self.assertTrue(master.evaluate("el => el.indeterminate"))
            self.assertEqual(errs, [], "header select-all raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_selection_is_dropped_when_switching_back_to_cards(self):
        """A selection you cannot see is a trap: no checkboxes in the card view."""
        pg, errs = self._page()
        try:
            pg.click("button.seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-table tbody tr", timeout=10000)
            pg.locator(".comp-table tbody .comp-check").nth(0).check()
            self.assertIn("已选 1 个", pg.inner_text(".bulkbar"))

            pg.click("button.seg__item:has-text('卡片')")
            pg.wait_for_selector(".comp-card", timeout=10000)
            # Back to list: the selection must be gone, not silently waiting for a bulk action
            pg.click("button.seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-table tbody tr", timeout=10000)
            self.assertFalse(pg.locator(".bulkbar").is_visible())
            self.assertEqual(pg.locator(".comp-table tbody .comp-check:checked").count(), 0)
            self.assertEqual(errs, [])
        finally:
            pg.close()


if __name__ == "__main__":
    unittest.main()
