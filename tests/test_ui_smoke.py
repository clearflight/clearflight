"""Browser smoke tests: every page and every tab is really rendered once, JS runtime errors
are captured.

Why this layer exists
---------------------
Static checks (`test_frontend_static.py`) only catch **pattern** problems such as
"a name is shadowed"; they cannot tell whether a tab explodes when opened. And these bugs
share a signature:

    - they only trigger after clicking a tab / opening a modal
    - the API returns 200, the page just fails to render a region
    - backend tests are all green, front-end tests only cover dictionary coverage

Before 2026-10 the front-end "tests" were nothing but i18n key checks, i.e. **zero
execution-level coverage**. The first real click on "credentials -> credential types" blew
up with `t is not a function`, while all 665 cases were green.

This layer does something plain: start a real server, open each route with Chromium in turn,
collect `pageerror` and console errors, and allow none of them.
It does not verify business correctness (that is the backend tests' job), only that "the
page opens, is clickable, and does not error".

Skip condition: auto-skipped when playwright / chromium is unavailable, without affecting
other tests.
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

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover
    HAS_PLAYWRIGHT = False

# Every page in the navigation. Ordered like the sidebar so failures are easy to match.
PAGES = [
    ("/", "Components"),
    ("/applications", "Applications"),
    ("/releases", "Release ledger"),
    ("/runs", "Run history"),
    ("/workflows", "Workflows"),
    ("/modules", "Modules"),
    ("/credentials", "Credentials"),
    ("/schedules", "Schedules"),
    ("/ops", "Operations"),
    ("/users", "Members"),
    ("/accounts", "Accounts"),
    ("/control", "Release policy"),
]

# Noise that may appear in the console without being a failure
IGNORE_CONSOLE = ("favicon", "/api/v1/system/health")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestUISmoke(unittest.TestCase):
    """Every page renders and the console stays clean."""

    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="af-uismoke-")
        cls._log_path = os.path.join(cls.tmpdir, "server.log")
        cls._log = open(cls._log_path, "w", encoding="utf-8", errors="replace")
        # Point at the shipped examples explicitly, do not inherit: when the whole suite runs,
        # tests/_harness has already exported CLEARFLIGHT_WORKFLOW_DIRS pointing at its scratch
        # dir. Inheriting it means the browser layer sees whatever other modules happened to
        # write there, i.e. "run this file alone" and "run everything" would test different data.
        # Its own database: "run this file alone" and "run the whole suite" must test the same
        # thing, and inheriting CLEARFLIGHT_DB_URL from tests/_harness made them differ.
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uismoke"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_WORKFLOW_DIRS": str(ROOT / "examples"),
               "CLEARFLIGHT_LOG_DIR": os.path.join(cls.tmpdir, "logs"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight",
             "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env,
            # A file, not subprocess.PIPE: nothing drains the pipe while the tests run, so the
            # server blocks on `write` once the 64 KiB buffer fills (measured: it stops answering
            # after ~900 requests). Every later page.goto then just burns its 30s timeout while
            # the process sits alive and silent -- which reads as a UI regression, not as a
            # harness bug. A file never blocks.
            stdout=cls._log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()
        # The registry has no file entry point: the component the pages exercise is created
        # through the API, exactly as an operator would.
        cls._api("POST", "/api/v1/components", {
            "name": "sample-app",
            "display": "Sample application",
            "description": "The standard release flow",
            "owner": "platform",
            "pipelines": [
                {"name": "release-pipeline", "env": "staging", "display": "Staging release",
                 "params": {"deploy_target": "staging"}},
                {"name": "release-pipeline", "env": "prod", "display": "Production release",
                 "params": {"deploy_target": "prod"}},
            ]})

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

        # Create a custom credential type: built-in types are read-only and have no
        # "edit / delete" buttons, which is exactly where the t shadowing blows up -- without
        # this fixture the bug cannot be hit.
        cls._api("POST", "/api/v1/credential-types", {
            "name": "smoke-type", "kind": "custom", "display": "smoke type",
            "description": "for the smoke test",
            "inputs": {"fields": [{"id": "token", "label": "Token", "secret": True},
                                  {"id": "addr", "label": "Address"}]},
            "injectors": {"env": {"TOKEN": "token", "ADDR": "addr"}},
        })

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
            log = getattr(cls, "_log", None)
            if log is not None:
                log.close()

    # ------------------------------------------------------------------ helpers

    @classmethod
    def _base(cls) -> str:
        return f"http://127.0.0.1:{cls.port}"

    @classmethod
    def _wait_ready(cls) -> None:
        url = cls._base() + "/api/v1/system/health"
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:            # the process exited, stop waiting
                try:
                    with open(cls._log_path, encoding="utf-8", errors="replace") as fh:
                        out = fh.read()[-2000:]
                except OSError:
                    out = ""
                raise RuntimeError(f"server failed to start:\n{out}")
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")

    @classmethod
    def _api(cls, method: str, path: str, body=None):
        import json
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            cls._base() + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            # only the status code matters; assertions surface the details
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    def _start_run(self, workflow: str, timeout: float = 30) -> str:
        """Start a workflow and wait for a terminal state, returning the run_id (empty on
        failure)."""
        out = self._api("POST", "/api/v1/runs", {"workflow": workflow, "params": {}})
        rid = (out or {}).get("id")
        if not rid:
            return ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = self._api("GET", f"/api/v1/runs/{rid}")
            if (got or {}).get("status") in ("success", "failed", "canceled"):
                return rid
            time.sleep(0.5)
        return rid

    def _open(self, hash_path: str):
        pg = self.browser.new_page(viewport={"width": 1400, "height": 950},
                                   locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}")
              if m.type == "error" and not any(x in m.text for x in IGNORE_CONSOLE)
              else None)
        pg.goto(f"{self._base()}/#{hash_path}", wait_until="domcontentloaded")
        pg.wait_for_timeout(1400)          # wait for the first-paint requests and rendering
        return pg, errs

    def _assert_clean(self, pg, errs, where: str) -> None:
        self.assertEqual(errs, [], f"{where} raised JS errors:\n" + "\n".join(errs))
        # Page-level error banner. Match the element marker, not its text: matching the
        # localized words used to pass silently whenever the UI was not in Chinese.
        banners = pg.locator('[data-kind="error"]').all_inner_texts()
        self.assertEqual(banners, [], f"{where} shows an error banner: {banners}")

    # ------------------------------------------------------------------ cases

    def test_every_page_renders_without_console_error(self):
        for path, name in PAGES:
            with self.subTest(page=name, path=path):
                pg, errs = self._open(path)
                try:
                    self._assert_clean(pg, errs, f"{name} ({path})")
                    # the page header must render: guards against "blank page, no error"
                    self.assertGreater(
                        pg.locator("h1, h2, .page-head__title, .page-head__desc").count(), 0,
                        f"{name} ({path}) has no page header at all, possibly a blank page")
                finally:
                    pg.close()

    def test_accounts_page_opens_the_create_dialog(self):
        """The account lifecycle page (create / reset / disable / delete) must at least render
        and open its dialog: it replaced the command line tool, so a JS error here means those
        operations have no entrance at all."""
        pg, errs = self._open("/accounts")
        try:
            pg.click("button:has-text('新建账号')")
            pg.wait_for_selector(".modal__title", timeout=8000)
            self.assertIn("新建账号", pg.inner_text(".modal__title"))
            self.assertIn("初始密码", pg.inner_text(".modal__body"))
            self._assert_clean(pg, errs, "accounts create dialog")
            pg.click(".modal__close")
        finally:
            pg.close()

    def test_applications_page_offers_delete_with_a_confirmation(self):
        """A tenant could not be deleted at all (405, and no entry in the UI). The button and
        the confirmation dialog are the visible half of DELETE /applications/{id}; the other
        half is that it does not exist on the built-in application."""
        self._api("POST", "/api/v1/applications",
                  {"id": "790000000000001", "name": "smoke-tenant"})
        pg, errs = self._open("/applications")
        try:
            # The action lives in the card's "⋯" menu now: seven equal pills put Delete right
            # beside Switch, which read as one row of equally likely choices.
            mine = pg.locator(".card", has_text="smoke-tenant")
            builtin = pg.locator(".card", has_text="当前应用")
            self.assertEqual(mine.locator("button:has-text('删除应用')").count(), 1,
                             "only the non-built-in application should be deletable")
            self.assertEqual(builtin.locator("button:has-text('删除应用')").count(), 0,
                             "the built-in `default` must never offer deletion")
            mine.locator(".menu-wrap .btn").click()
            mine.locator(".menu__item", has_text="删除应用").click()
            pg.wait_for_selector(".modal__title", timeout=8000)
            self.assertIn("smoke-tenant", pg.inner_text(".modal__title"))
            self.assertIn("不可撤销", pg.inner_text(".modal__body"))
            self._assert_clean(pg, errs, "application delete confirmation")
            pg.click("button:has-text('取消')")
        finally:
            pg.close()

    def test_credential_tabs_and_type_actions(self):
        """Both tabs of the credentials page plus the three buttons of a type row, clicked one
        by one.

        This is exactly the `t is not a function` reported in production in 2026-10:
        `TypeRow(t)` / `openTypeDetail(t)` / `askDeleteType(t)` shadowed the i18n `t`, and
        without opening the credential-types tab it is simply undiscoverable.
        """
        pg, errs = self._open("/credentials")
        try:
            pg.click("button:has-text('凭据类型')")
            pg.wait_for_selector(".cred-item", timeout=10000)
            self._assert_clean(pg, errs, "credential types tab")
            self.assertGreaterEqual(pg.locator(".cred-item").count(), 6,
                                    "built-in types plus the smoke type should both render")

            keys = pg.eval_on_selector_all(".cred-item", "els => els.map(e => e.dataset.key)")
            idx = next((i for i, k in enumerate(keys) if k.startswith("smoke") is False
                        and pg.locator(f'.cred-item[data-key="{k}"] button:has-text("编辑")').count()),
                       None)
            self.assertIsNotNone(idx, "there should be an editable custom type")
            key = keys[idx]
            target = f'.cred-item[data-key="{key}"]'

            # detail
            pg.click(f'{target} button:has-text("详情")')
            pg.wait_for_selector(".modal__title", timeout=8000)
            self.assertIn("凭据类型", pg.inner_text(".modal__title"))
            self.assertIn("字段 schema", pg.inner_text(".modal__body"))
            self._assert_clean(pg, errs, "type detail modal")
            pg.click(".modal__close")
            pg.wait_for_timeout(400)

            # edit
            pg.click(f'{target} button:has-text("编辑")')
            pg.wait_for_selector(".modal__title", timeout=8000)
            self.assertIn("编辑类型", pg.inner_text(".modal__title"))
            self._assert_clean(pg, errs, "type edit modal")
            pg.click(".modal__close")
            pg.wait_for_timeout(400)

            # delete (only open the confirmation, do not really delete)
            pg.click(f'{target} button:has-text("删除")')
            pg.wait_for_selector(".modal", timeout=8000)
            self.assertIn("删除凭据类型", pg.inner_text(".modal"))
            self._assert_clean(pg, errs, "type delete confirmation")
        finally:
            pg.close()

    def test_static_cache_headers(self):
        """Four cache policies: the entry point is immutable, submodules get 60 seconds, a
        forced refresh and HTML are not cached.

        These four decide whether a refresh can open the page: with no submodule caching,
        every refresh makes 14 origin requests, and one flaky gateway response means a blank
        page.
        """
        import urllib.request

        def cache_of(path: str) -> str:
            req = urllib.request.Request(self._base() + path, method="HEAD")
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.headers.get("Cache-Control", "")

        self.assertIn("immutable", cache_of("/js/app.js?v=abc123"))
        self.assertIn("max-age=60", cache_of("/js/api.js"))
        self.assertIn("no-store", cache_of("/js/app.js?v=abc123&cb=42"))
        self.assertIn("no-store", cache_of("/"))

    def test_first_paint_is_lazy(self):
        """First paint must not pull down every page module.

        Before the fix this was 25 concurrent requests; with a 2.5% per-request gateway
        failure rate the page fails to open with probability 1-0.975^25 ~= 47%. After lazy
        loading it was 16, and 17 since 3.3.0 added `pagination.js` — one module both list pages
        on the landing route import. The budget moves only for a module the first route really
        needs, never for a page module: the assertion below, "an unvisited page must not load",
        is the one that catches a static import put back.
        """
        pg = self.browser.new_page(viewport={"width": 1400, "height": 900})
        urls = []
        pg.on("request", lambda r: urls.append(r.url) if ".js" in r.url else None)
        try:
            pg.goto(self._base() + "/", wait_until="domcontentloaded")
            pg.wait_for_timeout(2000)
            self.assertLessEqual(len(urls), 17, f"{len(urls)} js requests on first paint")
            self.assertFalse(
                any(u.endswith("/js/pages/control.js") for u in urls),
                "an unvisited page must not load on first paint (lazy loading is broken)")
        finally:
            pg.close()

    def test_recovers_from_a_failed_module(self):
        """Simulate a flaky gateway: after one module dies the page recovers by itself.

        The real production incident was an intermittent 525 from CloudStudio Gateway. Before
        the fix this stayed blank forever -- an ES module failure is remembered in the module
        map, so re-inserting the script does not refetch; now the whole page is reloaded via
        navigation (which only refetches the one that failed).
        """
        state = {"failed": False}
        pg = self.browser.new_page(viewport={"width": 1400, "height": 900})
        try:
            def handler(route):
                if route.request.url.endswith("/js/api.js") and not state["failed"]:
                    state["failed"] = True
                    route.abort("failed")
                else:
                    route.continue_()

            pg.route("**/js/api.js*", handler)
            pg.goto(self._base() + "/", wait_until="domcontentloaded")
            for _ in range(30):                 # wait at most 15s (auto retry <= 3 times)
                if pg.locator(".app").count():
                    break
                pg.wait_for_timeout(500)
            self.assertTrue(state["failed"], "the failure was never simulated, the case is broken")
            self.assertGreater(pg.locator(".app").count(), 0,
                               "still not recovered after auto retry")
            self.assertEqual(pg.locator(".boot-error").count(), 0,
                             "must not stay on the fallback notice")
        finally:
            pg.close()

    def test_component_card_opens_release_modal(self):
        """Component card -> release modal. This is the most used entry point on the site; if
        it breaks, nothing can be released."""
        pg, errs = self._open("/")
        try:
            card = pg.locator(".comp-card").first
            # A missing fixture used to `skipTest`, which reports as "not covered" instead of
            # "broken". The component directory is pinned to `components/`, so an empty list
            # means loading broke -- exactly what this file exists to notice.
            self.assertGreater(card.count(), 0,
                               "no .comp-card rendered: the component fixture did not load")
            card.click()
            pg.wait_for_selector(".modal__title", timeout=10000)
            self.assertIn("发布", pg.inner_text(".modal__title"))
            # the repository info section must render either way (on failure show a notice
            # plus retry)
            self.assertGreater(pg.locator(".comp-refs").count(), 0,
                               "release modal is missing the repository info section")
            pg.wait_for_timeout(1200)      # wait for the refs request, exposing render errors
            self._assert_clean(pg, errs, "release modal")
        finally:
            pg.close()

    def test_schedule_dialog_offers_the_pipeline_parameters(self):
        """Creating a task that runs a pipeline must let you fill in that pipeline's parameters.

        The dialog used to ask only "which pipeline": a task that needed a value (deploy target,
        feature flag, version) silently ran on the workflow defaults, and the only way to pass
        one was editing the yml by hand.
        """
        pg, errs = self._open("/schedules")
        try:
            pg.click("button:has-text('新建任务')")
            pg.wait_for_selector(".modal__title", timeout=8000)
            # The seeded component binds one workflow twice (staging / prod), which is also the
            # case that shows whether "which binding" is visible.
            pg.select_option(".modal__body select >> nth=1", "sample-app")
            pg.wait_for_selector(".params-form__row", timeout=6000)
            keys = pg.locator(".params-form__key code").all_inner_texts()
            self.assertIn("deploy_target", keys,
                          f"the pipeline's vars are not rendered as fields: {keys}")
            target = ".params-form__row:has(code:text-is('deploy_target')) input"
            self.assertEqual(pg.input_value(target), "staging",
                             "the binding's preset parameters must prefill the fields")
            # Pick the "prod" binding by the option text it happens to have (name · env), rather
            # than hardcoding the separator: what matters is that two bindings exist and the
            # second one seeds different values.
            pipe_sel = ".modal__body select >> nth=2"
            options = pg.locator(pipe_sel).locator("option").all_inner_texts()
            prod = next((o for o in options if "prod" in o), "")
            self.assertTrue(prod, f"the seeded component should bind the workflow twice: {options}")
            pg.select_option(pipe_sel, label=prod)
            pg.wait_for_timeout(400)
            self.assertEqual(pg.input_value(target), "prod",
                             "switching the binding must show that binding's own defaults")
            # The dialog body scrolls (max-height 86vh); the last variable must be reachable,
            # otherwise the form is only half usable on a laptop screen.
            last = pg.locator(".params-form__row").last
            last.scroll_into_view_if_needed(timeout=4000)
            self.assertTrue(last.is_visible(), "the last parameter row cannot be scrolled to")
            self._assert_clean(pg, errs, "schedule dialog")
        finally:
            pg.close()

    def test_language_switch_rebuilds_ui(self):
        """Switching the language from the top bar: this is the "rebuild the whole shell +
        remount the current route" path, which most easily leaves dangling subscriptions."""
        pg, errs = self._open("/")
        try:
            # with the zh-CN locale the sidebar entry is still the Chinese word for components
            self.assertIn("组件", pg.inner_text(".app__nav, nav, aside"))
            pg.select_option(".topbar__locale", "en")
            pg.wait_for_timeout(1200)
            nav = pg.inner_text(".app__nav, nav, aside")
            self.assertIn("Components", nav,
                          f"sidebar unchanged after switching to English: {nav[:120]}")
            self._assert_clean(pg, errs, "switch to English")

            pg.select_option(".topbar__locale", "zh-TW")
            pg.wait_for_timeout(900)
            self.assertIn("組件", pg.inner_text(".app__nav, nav, aside"))
            self._assert_clean(pg, errs, "switch to traditional Chinese")

            # switch back to Chinese so later cases (same browser instance) are unaffected
            pg.select_option(".topbar__locale", "zh-CN")
            pg.wait_for_timeout(600)
        finally:
            pg.close()

    def test_release_stats_cards_survive_translation(self):
        """BB-216-03: the report read 「发布总数 6」 in Chinese -- as if the components card
        had been relabelled with the release total's label and the real total card removed.

        Neither the page nor the dictionaries could reproduce it (the served files are
        byte-identical to this tree, and the page renders five cards at 768-1440 px), so
        this pins the set **and** the order in both locales: a swap or a dropped card is a
        real defect whether or not this particular report saw one.
        """
        pg, errs = self._open("/releases")
        try:
            def cards():
                n = pg.locator(".stat").count()
                return [(pg.locator(".stat").nth(i).locator(".stat__label").inner_text(),
                         pg.locator(".stat").nth(i).locator(".stat__value").inner_text())
                        for i in range(n)]

            zh = cards()
            self.assertEqual([label for label, _ in zh],
                             ["组件", "发布总数", "进行中", "成功", "成功率"], zh)
            # The first two are counts: if one card had been rendered twice they would be
            # identical, which is the shape the report described as "6 / 6".
            for _, value in zh[:2]:
                self.assertRegex(value, r"^\d+$")

            pg.select_option(".topbar__locale", "en")
            pg.wait_for_timeout(900)
            en = cards()
            self.assertEqual([label for label, _ in en],
                             ["Components", "Total releases", "In progress", "Success",
                              "Success rate"], en)
            self._assert_clean(pg, errs, "release stats cards")
        finally:
            pg.close()

    def test_run_detail_page(self):
        """The run detail page has 4 tabs and has hosted t shadowing twice in the past.

        A run must **really be started**: with an empty database the detail page only
        renders a 404, the tabs never appear, and nothing is tested. This uses
        `quickstart.yml` (only debug / copy / clearflight_hello, no network).
        """
        rid = self._start_run("quickstart")
        # Same reasoning as above: an unstartable fixture is a failure, not an absence of test.
        self.assertTrue(rid, "could not start examples/quickstart.yml (see the server log)")
        pg, errs = self._open(f"/runs/{rid}")
        try:
            self._assert_clean(pg, errs, "run detail")
            # The page is opened with locale=zh-CN, so the tabs are Chinese. Assert the full set
            # and click every one: "skip the tabs that are missing" turned a broken tab bar into
            # a pass (2.9.3 review, test quality).
            tabs = pg.locator(".tabs .tab")
            labels = [tabs.nth(i).inner_text() for i in range(tabs.count())]
            for word in ("概览", "日志", "产物", "上下文", "原始"):
                self.assertTrue(any(word in label for label in labels),
                                f"run detail is missing the {word} tab: {labels}")
            for i in range(tabs.count()):
                tabs.nth(i).click()
                pg.wait_for_timeout(500)
                self._assert_clean(pg, errs, f"run detail . tab {i}")
        finally:
            pg.close()

    def test_legacy_local_storage_secrets_are_removed(self):
        """2.9.3 review 🟡11: the old keys are still out there, and they hold access keys.

        Three product names exist in the wild, so three storage generations exist. The middle one
        (the 2.9–2.21 name) was missed by both sweeps and sat on disk for four releases -- the
        3.2.0 review reopened it as a P2. Seeding all three is the only way to keep that closed.

        A fourth, made-up prefix is seeded too: `web/js/store.js` decides by key suffix rather than
        a list of product names, so the next rename must work without touching that file.

        Only the secret fields are removed. `theme` stays: rewriting a whole preferences object
        on load is how a release silently resets what somebody configured.
        """
        ctx = self.browser.new_context(locale="zh-CN")
        try:
            pg = ctx.new_page()
            pg.goto(f"{self._base()}/", wait_until="domcontentloaded")
            pg.evaluate("""() => {
                localStorage.setItem('af.appSecrets', JSON.stringify({default: 'legacy-key'}));
                localStorage.setItem('af.ui.prefs', JSON.stringify(
                    {theme: 'dark', applicationSecrets: {default: 'legacy-key'}}));
                localStorage.setItem('lockflight.appSecrets', JSON.stringify(
                    {default: 'legacy-key'}));
                localStorage.setItem('lockflight.ui.prefs', JSON.stringify(
                    {theme: 'dark', applicationSecrets: {default: 'legacy-key'}}));
                localStorage.setItem('clearflight.ui.prefs', JSON.stringify(
                    {theme: 'dark', applicationSecrets: {default: 'legacy-key'}}));
                localStorage.setItem('clearflight.appSecrets', JSON.stringify(
                    {default: 'legacy-key'}));
                localStorage.setItem('clearflight.ui.prefs.applicationSecrets', JSON.stringify(
                    {default: 'legacy-key'}));
                localStorage.setItem('some-future-name.appSecrets', JSON.stringify(
                    {default: 'legacy-key'}));
                localStorage.setItem('some-future-name.ui.prefs', JSON.stringify(
                    {theme: 'dark', applicationSecrets: {default: 'legacy-key'}}));
                localStorage.setItem('unrelated.theme', 'dark');
            }""")
            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_timeout(1200)
            left = pg.evaluate("""() => ({
                afSecrets: localStorage.getItem('af.appSecrets'),
                lfSecrets: localStorage.getItem('lockflight.appSecrets'),
                cfSecrets: localStorage.getItem('clearflight.appSecrets'),
                cfField: localStorage.getItem('clearflight.ui.prefs.applicationSecrets'),
                futureSecrets: localStorage.getItem('some-future-name.appSecrets'),
                afPrefs: JSON.parse(localStorage.getItem('af.ui.prefs') || '{}'),
                lfPrefs: JSON.parse(localStorage.getItem('lockflight.ui.prefs') || '{}'),
                futurePrefs: JSON.parse(localStorage.getItem('some-future-name.ui.prefs') || '{}'),
                unrelated: localStorage.getItem('unrelated.theme'),
                prefs: JSON.parse(localStorage.getItem('clearflight.ui.prefs') || '{}'),
            })""")
            for name, value in (("af.appSecrets", left["afSecrets"]),
                                ("lockflight.appSecrets", left["lfSecrets"]),
                                ("clearflight.appSecrets", left["cfSecrets"]),
                                ("clearflight.ui.prefs.applicationSecrets", left["cfField"]),
                                ("some-future-name.appSecrets", left["futureSecrets"])):
                self.assertIsNone(value, f"{name} was left in localStorage")
            self.assertNotIn("applicationSecrets", left["afPrefs"])
            self.assertNotIn("applicationSecrets", left["lfPrefs"],
                             "the 2.9-2.21 storage key still carries plaintext secrets")
            self.assertNotIn("applicationSecrets", left["futurePrefs"],
                             "an unknown generation must be swept without editing store.js")
            self.assertNotIn("applicationSecrets", left["prefs"])
            self.assertEqual(left["lfPrefs"].get("theme"), "dark",
                             "non-secret legacy preferences must survive")
            self.assertEqual(left["futurePrefs"].get("theme"), "dark",
                             "non-secret preferences survive whatever the key was called")
            self.assertEqual(left["unrelated"], "dark", "keys we do not own must be untouched")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
