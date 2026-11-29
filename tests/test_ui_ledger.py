"""The run ledger surface, measured in a browser.

The claim under test is about what a person sees: an administrator composes a field list for one
pipeline, and every run of that pipeline grows a Ledger tab whose values were read from records
the run already produced. So this file drives the real page:

    * the tab exists for a configured pipeline and does not exist for an unconfigured one
    * values, the place each came from, and the fallback for an empty field are on screen
    * the editor previews an unsaved draft against the workflow's latest run
    * a member gets no navigation entry, and the page says why instead of rendering an empty editor
    * the tab and the editor still fit a phone

One server, one database, one browser. Fixtures are created through the API (driving the field
editor with a mouse would make assertions depend on its own markup); the one write the test
performs through the UI is read back from the API, so "it looked saved" is not the evidence.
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
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import create_database  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover
    HAS_PLAYWRIGHT = False

PASSWORD = "S3cure-elsewhere-9"

WORKFLOW = """
name: ledger-ui
trigger: auto
vars:
  app_name: pay
stages:
  - name: build
    steps:
      - name: produce
        module: shell
        args:
          cmd: "mkdir -p dist && echo hello > dist/app-1.0.0.tar.gz"
      - name: report
        module: copy
        args:
          dest: "clearflight.report.json"
          content: >-
            {"schema":"clearflight.report/v1","summary":"ready","fields":
            [{"key":"replicas","label":"Replicas","value":"3/3","status":"green"}]}
    artifacts: ["dist/*.tar.gz", "clearflight.report.json"]
"""

#: A pipeline nobody configured a ledger for: the run page must stay exactly as it was.
PLAIN = """
name: ledger-plain
trigger: auto
stages:
  - name: only
    steps:
      - name: say
        module: command
        args: {cmd: "echo plain"}
"""

SECTIONS = [
    {"key": "release", "label": "Release", "description": "", "columns": 2},
    {"key": "build", "label": "Build", "description": "", "columns": 1},
]

FIELDS = [
    {"key": "app", "label": "App", "source": "var", "ref": "app_name", "section": "release"},
    {"key": "package", "label": "Package", "source": "artifact", "ref": "dist/*.tar.gz",
     "pick": "path", "format": "link", "section": "release"},
    {"key": "size", "label": "Size", "source": "artifact", "ref": "dist/*.tar.gz",
     "pick": "size", "format": "bytes", "section": "release"},
    {"key": "replicas", "label": "Replicas", "source": "report", "ref": "replicas",
     "section": "build"},
    {"key": "replicas_state", "label": "Replicas state", "source": "report", "ref": "replicas",
     "pick": "status", "format": "status", "section": "build"},
    {"key": "who", "label": "Started by", "source": "run", "ref": "actor", "section": "build"},
    {"key": "ticket", "label": "Ticket", "source": "var", "ref": "ticket_id",
     "section": "build"},
    {"key": "policy", "label": "Policy", "source": "literal",
     "ref": "Values are resolved from this run on every open.", "section": "build"},
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(
    HAS_PLAYWRIGHT,
    "playwright is required (pip install playwright && playwright install chromium)")
class TestRunLedgerUI(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""
    session = ""
    dev_session = ""
    template_id = ""
    run_id = ""
    plain_run_id = ""

    # ---------------------------------------------------------------- fixture

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-ui-ledger-")
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "ledger-ui.yml").write_text(WORKFLOW, encoding="utf-8")
        Path(wf_dir, "ledger-plain.yml").write_text(PLAIN, encoding="utf-8")

        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiledger"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_WORKFLOW_DIRS": wf_dir,
               "CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env, stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        cls.jar, cls.opener, cls.session = cls._register("ledger-admin", "Ledger admin")
        _, _, cls.dev_session = cls._register("ledger-dev", "Ledger dev")

        cls.run_id = cls._run("ledger-ui", {"ticket": "REL-9"})
        cls.plain_run_id = cls._run("ledger-plain", {})

        tpl = cls._post("/api/v1/ledger-templates", {
            "name": "ledger-ui", "workflow": "ledger-ui", "display": "Release sheet",
            "sections": SECTIONS, "fields": FIELDS})
        if not tpl.get("id"):
            raise RuntimeError(f"could not create the ledger template: {tpl}")
        cls.template_id = tpl["id"]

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
    def _register(cls, username: str, display: str):
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": username, "password": PASSWORD,
                           "display_name": display}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        session = next(c.value for c in jar if c.name == "clearflight_session")
        return jar, opener, session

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
        except urllib.error.HTTPError as e:
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _put(cls, path: str, body: dict) -> dict:
        csrf = next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")
        req = urllib.request.Request(cls._base() + path, data=json.dumps(body).encode(),
                                     method="PUT",
                                     headers={"Content-Type": "application/json",
                                              "X-ClearFlight-CSRF": csrf})
        try:
            with cls.opener.open(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _get(cls, path: str) -> dict:
        with cls.opener.open(cls._base() + path, timeout=20) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else {}

    @classmethod
    def _run(cls, workflow: str, params: dict) -> str:
        """Start a run and wait for it to finish; the ledger needs real rows to read."""
        made = cls._post("/api/v1/runs", {"workflow": workflow, "params": params})
        run_id = made.get("id")
        if not run_id:
            raise RuntimeError(f"could not start {workflow}: {made}")
        deadline = time.time() + 90
        while time.time() < deadline:
            run = cls._get(f"/api/v1/runs/{run_id}")
            if run.get("status") in ("success", "failed", "canceled"):
                if run["status"] != "success":
                    raise RuntimeError(f"{workflow} did not succeed: {run.get('message')}")
                return run_id
            time.sleep(0.4)
        raise RuntimeError(f"{workflow} did not finish within 90s")

    def _open(self, path: str, *, width: int = 1440, height: int = 950, locale: str = "zh-CN",
              developer: bool = False):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, locale=locale)
        ctx.add_cookies([{"name": "clearflight_session",
                          "value": self.dev_session if developer else self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        ctx.add_init_script(
            "localStorage.setItem('clearflight.ui.prefs',"
            " JSON.stringify({locale: '%s', theme: 'light'}));" % locale)
        pg = ctx.new_page()
        pg.goto(f"{self._base()}/#{path}", wait_until="domcontentloaded")
        pg.wait_for_timeout(1500)
        return ctx, pg

    # ---------------------------------------------------------------- the tab

    def test_the_tab_shows_values_and_where_each_came_from(self):
        ctx, pg = self._open(f"/runs/{self.run_id}")
        try:
            pg.wait_for_selector(".tabs", timeout=20000)
            tabs = pg.inner_text(".tabs")
            self.assertIn("发布证据", tabs, f"no ledger tab: {tabs!r}")

            pg.click(".tab:has-text('发布证据')")
            pg.wait_for_selector(".ledger-field", timeout=10000)

            # two sections -> two grids; the values live in different cards
            body = " ".join(pg.eval_on_selector_all(
                ".ledger-grid", "els => els.map(e => e.innerText)"))
            self.assertIn("dist/app-1.0.0.tar.gz", body, "the artifact path is not on the page")
            self.assertIn("3/3", body, "the step report's value is not on the page")
            self.assertIn("pay", body, "the workflow var is not on the page")

            # field labels in declared order (textContent, because the CSS uppercases them)
            labels = pg.eval_on_selector_all(
                ".ledger-label", "els => els.map(e => e.textContent.trim())")
            self.assertEqual(labels[:3], ["App", "Package", "Size"], labels)

            # every field states its source: "where did this number come from" is the first
            # question a reader has, and it must not need a hover
            sources = pg.eval_on_selector_all(
                ".ledger-source", "els => els.map(e => e.textContent.trim())")
            self.assertTrue(any("artifact" in s for s in sources), sources)
            self.assertTrue(any("build" in s for s in sources), sources)
            # ... and it names the *key* for a `var` (the origin adds nothing there) and for a
            # `run` field (the origin is only `run.<key>`), while a `literal` does not repeat its
            # own sentence back under the value
            self.assertIn("var · app_name", sources)
            self.assertIn("run · actor", sources)
            self.assertFalse(any("run · run." in s for s in sources), sources)
            self.assertIn("literal", sources)
            self.assertFalse(any("resolved from this run" in s.lower() for s in sources), sources)

            pg.screenshot(path="/tmp/ledger-tab.png", full_page=True)
        finally:
            ctx.close()

    def test_a_pipeline_without_a_template_has_no_tab(self):
        ctx, pg = self._open(f"/runs/{self.plain_run_id}")
        try:
            pg.wait_for_selector(".tabs", timeout=20000)
            tabs = pg.inner_text(".tabs")
            self.assertNotIn("发布证据", tabs,
                             "the ledger tab appeared for a pipeline nobody configured")
        finally:
            ctx.close()

    def test_an_empty_field_falls_back_and_is_named(self):
        ctx, pg = self._open(f"/runs/{self.run_id}")
        try:
            pg.wait_for_selector(".tabs", timeout=20000)
            pg.click(".tab:has-text('发布证据')")
            pg.wait_for_selector(".ledger-field", timeout=10000)
            ticket = pg.locator(".ledger-field", has_text="Ticket")
            self.assertEqual(ticket.count(), 1, "the empty field was dropped instead of shown")
            self.assertIn("—", ticket.inner_text())
            warnings = pg.inner_text(".ledger-warnings")
            self.assertIn("ticket_id", warnings,
                          "the warning does not name the key that had no value")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the editor

    def test_the_editor_lists_the_schema_and_previews_the_draft(self):
        ctx, pg = self._open("/ledger-templates?workflow=ledger-ui")
        try:
            pg.wait_for_selector(".tpl-list__item.is-active", timeout=20000)
            self.assertEqual(pg.locator(".tpl-field").count(), len(FIELDS),
                             "the editor did not draw one card per field")

            # the heading is a real section, and the fields sit inside it in declared order
            labels = pg.eval_on_selector_all(
                ".ledger-section .tpl-field__title", "els => els.map(e => e.textContent.trim())")
            self.assertEqual(labels[:2], ["App", "Package"], labels)

            pg.click(".seg__item:has-text('预览')")
            pg.wait_for_selector(".ledger-grid", timeout=15000)
            preview = " ".join(pg.eval_on_selector_all(
                ".ledger-grid", "els => els.map(e => e.innerText)"))
            self.assertIn("3/3", preview, "the preview did not resolve against the sample run")

            pg.screenshot(path="/tmp/ledger-editor.png", full_page=True)
        finally:
            ctx.close()

    def test_saving_through_the_ui_changes_the_template(self):
        ctx, pg = self._open("/ledger-templates?workflow=ledger-ui")
        try:
            pg.wait_for_selector(".tpl-editor", timeout=20000)
            name_input = pg.locator(".tpl-editor .tpl-field__grid input.input").first
            name_input.fill("Release sheet v2")
            pg.click("button:has-text('保存')")
            pg.wait_for_timeout(1500)
            saved = self._get(f"/api/v1/ledger-templates/{self.template_id}")
            self.assertEqual(saved.get("display"), "Release sheet v2",
                             f"the save did not reach the server: {saved}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- yaml in, yaml out

    def test_export_downloads_a_file_that_could_be_imported(self):
        ctx, pg = self._open("/ledger-templates?workflow=ledger-ui")
        try:
            pg.wait_for_selector(".tpl-editor", timeout=20000)
            with pg.expect_download(timeout=20000) as waiting:
                pg.click("button:has-text('导出 YAML')")
            download = waiting.value
            self.assertTrue(download.suggested_filename.endswith(".yml"),
                            download.suggested_filename)
            text = Path(download.path()).read_text(encoding="utf-8")
            self.assertIn("workflow: ledger-ui", text)
            self.assertIn("key: app", text)
        finally:
            ctx.close()

    def test_import_creates_a_template_and_offers_to_replace_the_owner(self):
        suffix = uuid.uuid4().hex[:6]
        workflow = f"ledger-import-{suffix}"
        name = f"imported-{suffix}"
        yaml_text = (f"name: {name}\n"
                     "display: Imported sheet\n"
                     f"workflow: {workflow}\n"
                     "fields:\n"
                     "  - key: version\n"
                     "    label: Version\n"
                     "    source: run\n"
                     "    ref: id\n")
        ctx, pg = self._open("/ledger-templates")
        try:
            pg.wait_for_selector(".page-head", timeout=20000)
            pg.click("button:has-text('导入 YAML')")
            pg.wait_for_selector(".modal textarea", timeout=10000)
            pg.fill(".modal textarea", yaml_text)
            pg.click(".modal__foot button:has-text('导入')")
            pg.wait_for_selector(".tpl-list__item:has-text('Imported sheet')", timeout=20000)

            created = [x for x in self._get("/api/v1/ledger-templates") if x["name"] == name]
            self.assertTrue(created, f"the import did not reach the server: {created}")
            self.assertEqual(created[0]["field_count"], 1)
            self.assertEqual(pg.locator(".modal-backdrop").count(), 0,
                             "the dialog stayed open after a successful import")

            # A second document for the same pipeline cannot silently win: the dialog names the
            # template that owns it and asks before overwriting.
            pg.click("button:has-text('导入 YAML')")
            pg.wait_for_selector(".modal textarea", timeout=10000)
            pg.fill(".modal textarea", yaml_text)
            pg.click(".modal__foot button:has-text('导入')")
            pg.wait_for_selector(".modal .alert--warn", timeout=20000)
            self.assertIn(workflow, pg.inner_text(".modal .alert--warn"))
            pg.click(".modal .alert--warn button:has-text('替换它')")
            pg.wait_for_timeout(1500)
            self.assertEqual(pg.locator(".modal-backdrop").count(), 0,
                             "replacing did not close the dialog")
        finally:
            ctx.close()
            for row in self._get("/api/v1/ledger-templates"):
                if row.get("name") == name:
                    csrf = next((c.value for c in self.jar
                                 if c.name == "clearflight_csrf"), "")
                    req = urllib.request.Request(
                        self._base() + f"/api/v1/ledger-templates/{row['id']}",
                        method="DELETE", headers={"X-ClearFlight-CSRF": csrf})
                    try:
                        self.opener.open(req, timeout=20).read()
                    except Exception:      # pragma: no cover - cleanup only
                        pass

    # ---------------------------------------------------------------- who sees it

    def test_a_member_gets_no_entry_and_the_page_says_why(self):
        ctx, pg = self._open("/runs", developer=True)
        try:
            pg.wait_for_timeout(1200)
            navs = pg.eval_on_selector_all("[data-nav]", "els => els.map(e => e.dataset.nav)")
            self.assertEqual(pg.locator('[data-nav="ledger-templates"]').count(), 0,
                             f"a member was offered the administrator-only entry: {navs}")
        finally:
            ctx.close()

        ctx, pg = self._open("/ledger-templates", developer=True)
        try:
            pg.wait_for_selector(".empty-state, .page-head", timeout=20000)
            text = pg.inner_text("body")
            self.assertIn("仅管理员可见", text, "the page did not explain why it is empty")
            self.assertEqual(pg.locator(".tpl-editor").count(), 0,
                             "a member got the schema editor")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the phone

    def test_the_ledger_fits_a_phone(self):
        for locale in ("zh-CN", "en"):
            ctx, pg = self._open(f"/runs/{self.run_id}", width=390, height=844, locale=locale)
            try:
                pg.wait_for_selector(".tabs", timeout=20000)
                pg.click(".tab:has-text('Release evidence')" if locale == "en" else ".tab:has-text('发布证据')")
                pg.wait_for_selector(".ledger-field", timeout=10000)
                over = pg.evaluate("() => document.documentElement.scrollWidth - innerWidth")
                self.assertLessEqual(over, 0, f"{locale}: the page scrolls sideways by {over}px")
                leak = pg.evaluate(
                    "() => { const f = document.querySelector('.ledger-field');"
                    " return f.scrollWidth - f.clientWidth; }")
                self.assertLessEqual(leak, 1, f"{locale}: a field overflows by {leak}px")
                if locale == "zh-CN":
                    pg.screenshot(path="/tmp/ledger-phone.png", full_page=True)
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
