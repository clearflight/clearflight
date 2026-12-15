"""Four things a reader should not have to guess at.

Reported together, and all four are the same kind of problem: the page offered something that
was not true about the reader's rights, or left a hole where an answer belonged.

1. A developer (member, not administrator) opened Applications and saw "Workflow source",
   "Sync repository", "Rotate secret" — every one of them answered 403. A menu whose items all
   fail reads as a broken page, not as a permission. They can switch, and nothing else.
2. The release ledger's pager sat centred under a left-aligned table, and offered 20/50/100 rows.
   Ten is the size a reviewer wants while comparing two releases.
3. The modules page printed the scanned directories and a Rescan button. Modules are
   system-level code; the listing already re-scans when a file changes, so the button was a chore
   with nothing behind it, and the path is deployment detail.
4. Seven of fourteen nav entries had no icon: navIcon() falls back to an empty <span>, which keeps
   the labels aligned but leaves a hole in the column.

Each case asserts the visible outcome, not the implementation: a menu that does not exist, a right
edge that lines up, a button that is gone, an svg in every row.
"""

import http.cookiejar
import json
import os
import shutil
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
class TestReaderFacingShell(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="cf-uiux-256-")
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux256"),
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

        # First account of a fresh database: system administrator, therefore also admin here
        jar = http.cookiejar.CookieJar()
        cls.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        cls.jar = jar
        cls._post("/api/v1/auth/register", {"username": "ux256", "password": "S3cure-elsewhere-9",
                                            "display_name": "shell admin"})
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        # One release is enough: the pager draws as soon as the ledger has a row.
        # `examples/` is reference material and nothing installs it, so the workflow this test
        # needs is copied in by hand -- exactly what a user does.
        shutil.copy2(os.path.join(str(ROOT), "examples", "ci.release-pipeline.yml"),
                     os.path.join(wf_dir, "ci.release-pipeline.yml"))
        comps = cls._get("/api/v1/components")
        bound = next((c for c in comps if c.get("pipelines")), None)
        if not bound:
            cls._post("/api/v1/components", {
                "name": "ux256-component", "display": "UX 256 component",
                "pipelines": [{"name": "release-pipeline", "env": "staging"}]})
            bound = next((c for c in cls._get("/api/v1/components") if c.get("pipelines")), None)
        if not bound:                                  # pragma: no cover
            raise RuntimeError("no component with a pipeline could be prepared")
        cls._post("/api/v1/releases", {
            "component": bound["name"], "version": "9.9.9",
            "pipeline": bound["pipelines"][0]["name"]})

        # A plain member: created by the administrator, role "developer"
        cls._post("/api/v1/users", {
            "username": "ux256-dev", "password": "S3cure-elsewhere-8",
            "display_name": "shell dev", "application_id": "default", "role": "developer"})
        cls.dev_session = cls._login("ux256-dev", "S3cure-elsewhere-8")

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
    def _csrf(cls) -> str:
        return next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")

    @classmethod
    def _post(cls, path: str, body: dict) -> dict:
        req = urllib.request.Request(cls._base() + path, data=json.dumps(body).encode(),
                                     method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-ClearFlight-CSRF": cls._csrf()})
        try:
            with cls.opener.open(req, timeout=60) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:            # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode(errors="replace")}

    @classmethod
    def _get(cls, path: str):
        req = urllib.request.Request(cls._base() + path, method="GET")
        with cls.opener.open(req, timeout=30) as r:
            return json.loads(r.read().decode() or "null")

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

    def _page(self, path: str, session=None, width=1440, height=1000, record=None):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        ctx.add_cookies([{"name": "clearflight_session", "value": session or self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        if record is not None:      # requests the page made, for "does it even ask?" assertions
            page.on("request", lambda r: record.append(r.url))
        page.goto(self._base() + "/#" + path, wait_until="domcontentloaded")
        return ctx, page, errors

    # ---------------------------------------------------------------- 4. icons

    def test_every_nav_entry_has_a_drawing(self):
        """Fourteen entries, fourteen drawings: no row with a hole where the icon should be."""
        ctx, page, errors = self._page("/applications")
        try:
            page.wait_for_selector(".nav__item", timeout=20000)
            page.wait_for_timeout(400)
            items = page.eval_on_selector_all(".nav__item", """els => els.map(e => ({
                label: e.textContent.trim().replace(/\\s+/g, ' '),
                icon: !!e.querySelector('svg.icon path')
            }))""")
            self.assertGreaterEqual(len(items), 14, f"nav lost entries: {items}")
            missing = [i["label"] for i in items if not i["icon"]]
            self.assertEqual([], missing, f"nav entries without an icon: {missing}")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- 1. rights

    def test_a_developer_gets_no_application_menu(self):
        """No ⋯ at all: everything behind it is administrator work (members, repository, secret)."""
        ctx, page, errors = self._page("/applications", session=self.dev_session)
        try:
            page.wait_for_selector(".card", timeout=20000)
            page.wait_for_timeout(500)
            self.assertEqual(0, page.locator(".card .menu-wrap").count(),
                             "a developer still has an actions menu on an application card")
            actions = page.eval_on_selector_all(
                ".app-card__actions", "els => els.map(e => e.textContent.trim())")
            self.assertTrue(actions, "the application card lost its actions row")
            for text in actions:
                self.assertNotIn("Workflow source", text)
                self.assertNotIn("Sync repository", text)
                self.assertNotIn("Rotate secret", text)
                self.assertNotIn("Members", text)
            # What is left is switching — this application is the current one, so it says so
            self.assertIn("Current application", " ".join(actions))
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_an_admin_still_gets_the_application_menu(self):
        """The other direction, so "fixed" cannot mean "removed for everyone"."""
        ctx, page, errors = self._page("/applications")
        try:
            page.wait_for_selector(".card .menu-wrap", timeout=20000)
            page.click(".card .menu-wrap button")
            page.wait_for_timeout(300)
            labels = page.eval_on_selector_all(
                ".menu__item", "els => els.map(e => e.textContent.trim())")
            for wanted in ("Members", "Workflow source", "Local secret",
                           "Integration credentials", "Rotate secret"):
                self.assertIn(wanted, labels)
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_a_developer_gets_no_module_inventory(self):
        """Modules are the deployment's own code: no nav entry, and the page asks for nothing.

        A workflow author calls `module: <name>` and never opens this page; the entry existed for
        whoever drops files into `modules/`, which is one person per deployment. Opening the URL
        directly must land on the lock, not on a failed request drawn by ErrorAlert.
        """
        ctx, page, errors = self._page("/applications", session=self.dev_session)
        try:
            page.wait_for_selector(".nav__item", timeout=20000)
            page.wait_for_timeout(400)
            self.assertEqual(0, page.locator('[data-nav="modules"]').count(),
                             "a developer still sees the Modules entry")
            self.assertEqual([], errors)
        finally:
            ctx.close()

        ctx, page, errors = self._page("/modules", session=self.dev_session)
        try:
            page.wait_for_selector(".empty", timeout=20000)
            text = page.inner_text(".empty")
            self.assertIn("System administrator required", text)
            self.assertNotIn("Custom modules", text)
            fetched = page.evaluate(
                "() => performance.getEntriesByType('resource').map(e => e.name)")
            self.assertFalse([u for u in fetched if "/api/v1/modules" in u],
                             "the page still asked the API for the inventory")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_an_administrator_still_gets_the_module_inventory(self):
        """The other direction: the reader who maintains the deployment keeps both the entry and the page."""
        ctx, page, errors = self._page("/modules")
        try:
            page.wait_for_selector('[data-nav="modules"]', timeout=20000)
            page.wait_for_selector(".card, .empty", timeout=20000)
            page.wait_for_timeout(300)
            self.assertNotIn("System administrator required", page.inner_text("body"))
            self.assertEqual([], errors)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- 2. pager

    def test_the_pager_is_flush_right_and_offers_ten_rows(self):
        """The strip's right edge is the table's right edge (within a pixel), and 10 is a choice."""
        ctx, page, errors = self._page("/releases")
        try:
            page.wait_for_selector(".pager", timeout=30000)
            page.wait_for_timeout(800)
            geo = page.evaluate("""() => {
                const pager = document.querySelector('.pager');
                const table = document.querySelector('.table');
                const pr = pager.getBoundingClientRect();
                const tr = table ? table.getBoundingClientRect() : null;
                return {
                    pagerRight: pr.right, tableRight: tr ? tr.right : null,
                    align: getComputedStyle(pager).justifyContent,
                    sizes: [...pager.querySelectorAll('select option')].map(o => o.value),
                    size: pager.querySelector('select').value
                };
            }""")
            self.assertIsNotNone(geo["tableRight"], "the release ledger has no table to align with")
            self.assertAlmostEqual(geo["tableRight"], geo["pagerRight"], delta=2.0,
                                   msg=f"pager is not flush right: {geo}")
            # The keyword is what the CSS says; the computed-value serialization
            # is Chromium's business and changed across versions (flex-end ->
            # flow-end in newer builds). The geometry check above is the real
            # assertion; this one just pins that no other alignment sneaks in.
            self.assertIn(geo["align"], ("flex-end", "flow-end"))
            self.assertEqual(["10", "20", "50", "100"], geo["sizes"])
            self.assertEqual("20", geo["size"], "the default page size changed")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_ten_rows_is_what_the_ledger_then_shows(self):
        """Choosing 10 actually asks for ten — the option is not decoration."""
        ctx, page, errors = self._page("/releases")
        try:
            page.wait_for_selector(".pager select", timeout=30000)
            page.wait_for_timeout(600)
            with page.expect_request(
                    lambda r: "/api/v1/releases" in r.url and "limit=10" in r.url,
                    timeout=15000) as caught:
                page.select_option(".pager select", "10")
            self.assertIn("limit=10", caught.value.url)
            self.assertIn("size=10", page.url)
            self.assertEqual([], errors)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- 3. modules

    def test_the_modules_page_has_no_rescan_and_no_directory_line(self):
        """System-level code: no button to press, no path to read."""
        ctx, page, errors = self._page("/modules")
        try:
            page.wait_for_selector(".card, .empty", timeout=30000)
            page.wait_for_timeout(500)
            self.assertEqual(0, page.get_by_role("button", name="Rescan", exact=True).count())
            body = page.inner_text("main")
            self.assertNotIn("scanned directories", body.lower())
            self.assertNotIn("Rescan", body)
            toolbar = page.inner_text(".toolbar")
            self.assertRegex(toolbar, r"\d+ modules")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    # ---------------------------------------------------------------- 5. ops page

    def test_the_operations_page_shows_a_developer_only_the_audit_log(self):
        """DEF-009: the diagnostic cards are platform state; the audit log is app-scoped.

        The backend answers 403 for the three operations endpoints, so drawing those cards for
        a developer would leave a page of failures -- and a background refresh every ten
        seconds retrying them. The page must not even *ask*: `/system/inventory` is the
        administrator's endpoint, and the audit log is fetched by everyone.
        """
        asked = []
        ctx, page, errors = self._page("/ops", session=self.dev_session, record=asked,
                                       width=1920, height=1000)
        try:
            page.wait_for_selector(".card", timeout=30000)
            page.wait_for_timeout(800)
            cards = page.eval_on_selector_all(
                ".card__title", "els => els.map(e => e.textContent.trim())")
            self.assertIn("Audit log", cards, f"the audit log must stay readable: {cards}")
            layout = page.evaluate("""() => {
              const wrap = document.querySelector('.audit-wrap');
              const r = wrap.getBoundingClientRect();
              const detail = document.querySelector('.audit-details');
              return { sized: wrap.style.maxHeight,
                       bottom: Math.round(r.bottom), viewport: innerHeight,
                       detailWidth: detail ? Math.round(detail.getBoundingClientRect().width) : 0 };
            }""")
            self.assertTrue(layout["sized"], "the audit table was not sized to the window")
            self.assertLessEqual(layout["bottom"], layout["viewport"] + 1,
                                 f"the audit table ends {layout['bottom'] - layout['viewport']}px below the window")
            if layout["detailWidth"]:
                self.assertGreater(layout["detailWidth"], 280,
                                   f"the audit details stayed at {layout['detailWidth']}px on a 1920 window")
            for gone in ("Service", "Database", "Execution backend", "Run metrics", "Live events"):
                self.assertNotIn(gone, cards, f"a developer was shown the {gone} card: {cards}")
            body = page.inner_text("main")
            self.assertNotIn("VACUUM ANALYZE", body)
            self.assertTrue(any("/api/v1/system/audit" in u for u in asked), asked)
            for closed in ("/api/v1/system/inventory", "/api/v1/system/metrics",
                           "/api/v1/system/cleanup", "/api/v1/system/events/stats"):
                self.assertFalse([u for u in asked if closed in u],
                                 f"a developer's page called {closed}: {asked}")
            self.assertEqual([], errors)
        finally:
            ctx.close()

    def test_an_administrator_still_gets_the_whole_operations_page(self):
        """The other direction: 'fixed' must not mean 'removed for everyone'."""
        asked = []
        ctx, page, errors = self._page("/ops", record=asked)
        try:
            page.wait_for_selector(".card", timeout=30000)
            page.wait_for_timeout(800)
            cards = page.eval_on_selector_all(
                ".card__title", "els => els.map(e => e.textContent.trim())")
            for wanted in ("Service", "Database", "Run metrics", "Audit log"):
                self.assertIn(wanted, cards, f"missing {wanted}: {cards}")
            self.assertTrue(any("/api/v1/system/inventory" in u for u in asked),
                            f"the inventory card did not come from /system/inventory: {asked}")
            self.assertEqual([], errors)
        finally:
            ctx.close()


if __name__ == "__main__":                 # pragma: no cover
    unittest.main()
