"""UI/UX acceptance layer for the 2.5.0 retest (2.5.1).

The 2.5.0 retest passed three of the eighteen original items outright and left five open. Every one
of them was a "looks fine in the happy path" bug, which is why they survived 887 green tests:

    UI-01  the top bar only overflowed at 1024-1060px, and only with a long application name or in
           English -- the breakpoint was a guess, so it was always one content change behind
    UI-11  three regions still printed English sentences on a Chinese page: the run verdict (built
           by the engine), the run detail's stat labels (hardcoded), the cron description
    UI-12  two cards still put words where every other card shows a number
    UI-16  the schedules page was absolute, the run cards relative, the run detail already right
    UI-17  the ☰ and ⋯ buttons were 36px, the account chip 26px
    N1     fourteen credential types displayed as "QA" -- the labels collided, nothing checked
    N3     the skeleton was one grey block, so it said "waiting" but not "a table is coming"

These are assertions on behaviour, not on markup: the text checks read the rendered page (what the
user sees), and the layout checks read rectangles (where things are).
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

# The band that broke: the wide group was still expanded at 1005-1060px while its content needed
# more. 360 and 390 are the phone widths that lost the account chip to the edge.
EDGE_WIDTHS = [1200, 1160, 1120, 1080, 1060, 1050, 1040, 1030, 1024, 1010, 1000, 960, 900,
               768, 600, 480, 414, 390, 360]

# Every right-cluster child must end inside this. Sub-pixel layout makes exact equality brittle.
SLACK = 0.5

EDGE_JS = """() => {
  const bar = document.querySelector('.app__topbar');
  const cs = getComputedStyle(bar);
  const limit = bar.getBoundingClientRect().right - parseFloat(cs.paddingRight || '0');
  const kids = [...bar.querySelector('.topbar__right').children]
    .filter((k) => getComputedStyle(k).display !== 'none');
  const worst = Math.max(...kids.map((k) => k.getBoundingClientRect().right)) - limit;
  const more = document.querySelector('.topbar__more');
  const wide = document.querySelector('.topbar__wide');
  return {
    over: Math.round(worst * 10) / 10,
    wideShown: getComputedStyle(wide).display !== 'none',
    moreShown: getComputedStyle(more).display !== 'none',
    doc: document.documentElement.scrollWidth - innerWidth,
  };
}"""

# The component card ends in a row of buttons. It used to carry the owner name after them; at 1280px
# the row needed 329px inside a 283px box and the owner leaked 46px past the padding edge (the
# screenshot that reported it shows "platf" cut in half). Measure the row itself, not a breakpoint.
CARD_FOOT_JS = """() => {
  const out = [];
  for (const card of document.querySelectorAll('.comp-card')) {
    const foot = card.querySelector('.comp-card__foot');
    if (!foot) continue;
    const pad = parseFloat(getComputedStyle(card).paddingRight || '0');
    const limit = card.getBoundingClientRect().right - pad;
    let worst = -1e9, who = '';
    for (const k of foot.children) {
      const r = k.getBoundingClientRect();
      if (!r.width) continue;
      if (r.right - limit > worst) {
        worst = r.right - limit; who = (k.textContent || '').trim().slice(0, 24);
      }
    }
    out.push({
      title: (card.querySelector('.comp-card__title') || {}).textContent || '',
      leak: foot.scrollWidth - foot.clientWidth,
      over: Math.round(worst * 10) / 10,
      who,
    });
  }
  return out;
}"""

# English words that must not appear in a Chinese UI. Deliberately *not* a generic "any latin
# letters" check: stage / step / workflow / cron / JSON are the product's own vocabulary and appear
# in the Chinese copy on purpose.
ENGLISH_SENTENCES = [
    'All stages succeeded', 'Some stage failed', 'Run canceled', 'Rerun canceled',
    'Every day at', 'Every hour', 'Weekdays at', 'Every Monday', 'System restart, run canceled',
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestRetest251(unittest.TestCase):
    """One server, one signed-in administrator, one browser.

    A signed-in instance is needed for all of it: schedules, members, run detail and credential
    types are admin surfaces, and an anonymous instance would render the login form instead.
    """

    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""
    session = ""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="af-uiux-251-")
        # Its own database: "run this file alone" and "run the whole suite" must test the same
        # thing, and inheriting CLEARFLIGHT_DB_URL from tests/_harness made them differ.
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux251"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "1",  # shown only while the worker runs
               "CLEARFLIGHT_BACKEND": "local"}
        # A workflow directory of our own: the repo's examples/ would run real ansible modules and
        # take minutes. One trivial pipeline is enough for the list, the verdict and the detail.
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "ux-simple.yml").write_text(
            "name: ux-simple\ntrigger: auto\nstages:\n"
            "  - name: build\n    display: Build\n    steps:\n"
            "      - name: echo\n        module: debug\n        args: {msg: hello}\n",
            encoding="utf-8")
        # Twelve stages, for the height half of "the run page uses the window": one stage is
        # shorter than any viewport, so a page that scrolls as a whole and one that scrolls under
        # its tabs look identical.
        Path(wf_dir, "ux-long.yml").write_text(
            "name: ux-long\ntrigger: auto\nstages:\n" + "".join(
                f"  - name: s{i:02d}\n    display: S{i:02d}\n    steps:\n"
                f"      - name: echo\n        module: debug\n        args: {{msg: hello}}\n"
                for i in range(12)),
            encoding="utf-8")
        env["CLEARFLIGHT_WORKFLOW_DIRS"] = wf_dir

        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env,
            stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        # First registrant = system administrator of the default application, and the jar keeps the
        # session cookie for the fixtures below.
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "ux251", "password": "S3cure-elsewhere-9",
                           "display_name": "retest admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar, cls.opener = jar, opener
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")

        # Two components of our own: the card footer's width depends on the language and on the
        # longest button label, and a repository that already has components would make the
        # measurement depend on whatever happened to be checked in.
        for name, display, owner in (("foot-one", "All-features CI/CD demo", "platform"),
                                     ("foot-two", "Spring Boot Hello", "demo")):
            made = cls._post("/api/v1/components", {
                "name": name, "display": display, "owner": owner,
                "pipelines": [{"id": "p1", "name": "ux-simple"}]})
            if not made.get("name"):
                raise RuntimeError(f"could not create the component fixture {name}: {made}")

        # A schedule: the cron description and the scheduler card live on that page
        made = cls._post("/api/v1/schedules", {"name": "nightly", "cron": "0 5 * * *",
                                               "kind": "run", "workflow": "ux-simple"})
        if not made.get("id"):
            raise RuntimeError(f"could not create the schedule fixture: {made}")
        # A finished run: the run list, the verdict text and the run detail labels all need one
        cls.run_id = cls._make_run("ux-simple")
        cls.long_run_id = cls._make_run("ux-long")

        # A credential type, to prove the display-name check rejects a second one with the same label
        cls._post("/api/v1/credential-types", {
            "name": "ux-qa-one", "kind": "custom", "display": "QA",
            "inputs": {"fields": [{"id": "token", "label": "Token", "type": "string", "secret": True}],
                       "required": ["token"]},
            "injectors": {"env": {"TOKEN": "{{ token }}"}}})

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
        """POST as the administrator: session cookie + the double-submit CSRF pair."""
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
    def _make_run(cls, workflow: str) -> str:
        """Start a run and wait for a terminal state (the verdict text only exists after that)."""
        made = cls._post("/api/v1/runs", {"workflow": workflow})
        run_id = made.get("id", "")
        if not run_id:
            raise RuntimeError(f"could not start a run of {workflow}: {made}")
        deadline = time.time() + 60
        while time.time() < deadline:
            with cls.opener.open(cls._base() + f"/api/v1/runs/{run_id}", timeout=10) as r:
                run = json.loads(r.read().decode())
            if run.get("status") in ("success", "failed", "canceled", "timed_out"):
                return run_id
            time.sleep(0.4)
        raise RuntimeError(f"run {run_id} did not finish within 60s")

    def _open(self, path: str, width: int = 1440, height: int = 950, locale: str = "zh-CN"):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, locale=locale)
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        ctx.add_init_script(
            "localStorage.setItem('clearflight.ui.prefs', "
            "JSON.stringify({locale: '%s', theme: 'light'}));" % locale)
        pg = ctx.new_page()
        pg.goto(f"{self._base()}/#{path}", wait_until="domcontentloaded")
        pg.wait_for_timeout(1600)
        return ctx, pg

    def _body(self, pg) -> str:
        return pg.inner_text(".app__main")

    # ---------------------------------------------------------------- UI-01

    def test_the_top_bar_folds_before_it_overflows_in_both_languages(self):
        """UI-01 remained because the breakpoint was a fixed 1000px while the content's width depends
        on the language and on the names in it. The fix measures; this proves the measurement holds
        at every width in the band, in Chinese and in English."""
        for locale in ("zh-CN", "en"):
            ctx, pg = self._open("/runs", width=1440, locale=locale)
            try:
                for width in EDGE_WIDTHS:
                    with self.subTest(locale=locale, width=width):
                        pg.set_viewport_size({"width": width, "height": 900})
                        pg.wait_for_timeout(140)
                        m = pg.evaluate(EDGE_JS)
                        self.assertLessEqual(
                            m["over"], SLACK,
                            f"{locale} @{width}px: the last action ends {m['over']}px past the edge "
                            f"(wide group shown: {m['wideShown']})")
                        self.assertLessEqual(m["doc"], 0,
                                             f"{locale} @{width}px: the document scrolls sideways")
                        # exactly one of the two presentations is on show, never both
                        self.assertNotEqual(m["wideShown"], m["moreShown"],
                                            f"{locale} @{width}px: both the inline group and ⋯ are visible")
            finally:
                ctx.close()

    def test_wide_actions_come_back_when_the_window_grows(self):
        """The measurement must be reversible: a one-way latch would leave a maximised window without
        its buttons until the next reload."""
        ctx, pg = self._open("/runs", width=980)
        try:
            self.assertFalse(pg.evaluate(EDGE_JS)["wideShown"], "980px should fold the inline group")
            pg.set_viewport_size({"width": 1600, "height": 900})
            pg.wait_for_timeout(250)
            m = pg.evaluate(EDGE_JS)
            self.assertTrue(m["wideShown"], "widening to 1600px did not restore the inline actions")
            self.assertLessEqual(m["over"], SLACK, "the restored group overflows")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- component card footer

    def test_the_component_card_action_row_stays_inside_the_card(self):
        """The reported bug was a screenshot of "platf" cut in half at the bottom of a card.

        The footer put the owner name after four buttons and could not wrap, so at 1280px it
        needed 329px inside a 283px content box. The owner is gone (the list view has an Owner
        column) and the row wraps. Both languages matter: the labels are different widths, and
        "Bind pipelines" is the longest in English."""
        for locale in ("zh-CN", "en"):
            ctx, pg = self._open("/components", width=1440, locale=locale)
            try:
                pg.wait_for_selector(".comp-card", timeout=15000)
                self.assertTrue(pg.locator(".comp-card").count(), "no component card rendered")
                for width in (1440, 1360, 1280, 1200, 1100, 1024, 960, 900, 768, 640, 480, 390, 320):
                    with self.subTest(locale=locale, width=width):
                        pg.set_viewport_size({"width": width, "height": 1000})
                        pg.wait_for_timeout(180)
                        rows = pg.evaluate(CARD_FOOT_JS)
                        self.assertTrue(rows, f"{locale} @{width}px: no component card rendered")
                        for row in rows:
                            self.assertLessEqual(
                                row["leak"], 1,
                                f"{locale} @{width}px: {row['title']!r} footer scrolls {row['leak']}px")
                            self.assertLessEqual(
                                row["over"], SLACK,
                                f"{locale} @{width}px: {row['title']!r} — {row['who']!r} ends "
                                f"{row['over']}px past the card's padding edge")
            finally:
                ctx.close()

    # ---------------------------------------------------------------- layout width

    def test_a_long_table_takes_the_height_left_under_the_filters(self):
        """A list that outgrows the window used to grow the page.

        The header row went with it, so a reader scrolled to the bottom of a twenty-row table and
        could no longer tell which column was which -- and the filters scrolled away too, which on
        the schedules page meant scrolling back up to change the status. `[data-fill]` marks the
        one box per page that takes the remaining height instead: it scrolls, the page does not,
        and `th` stays pinned by position: sticky inside that box.
        """
        for i in range(2, 16):
            made = self._post("/api/v1/schedules", {
                "name": f"nightly-{i}", "cron": f"{i % 24} 3 * * *",
                "kind": "run", "workflow": "ux-simple"})
            if not made.get("id"):
                raise RuntimeError(f"could not seed schedule {i}: {made}")

        ctx, pg = self._open("/schedules", width=1440, height=900)
        try:
            pg.wait_for_selector(".schedule-table tbody tr", timeout=20000)
            pg.wait_for_timeout(500)
            box = pg.evaluate("""() => {
              const wrap = document.querySelector('[data-fill="1"]');
              const main = document.querySelector('.app__main');
              const th = wrap.querySelector('thead th');
              const r = wrap.getBoundingClientRect();
              return {
                sized: wrap.style.maxHeight,
                height: Math.round(r.height),
                insideScroll: wrap.scrollHeight - wrap.clientHeight,
                pageScroll: main.scrollHeight - main.clientHeight,
                bottom: Math.round(r.bottom),
                viewport: innerHeight,
                headOffset: Math.round(th.getBoundingClientRect().top - r.top),
              };
            }""")
            self.assertTrue(box["sized"], "the table was not sized to the window")
            self.assertGreater(box["insideScroll"], 0,
                               "the table still grows the page instead of scrolling inside it")
            self.assertLessEqual(box["pageScroll"], 1, "the page still scrolls as a whole")
            self.assertLessEqual(box["bottom"], box["viewport"] + 1,
                                 f"the table ends {box['bottom'] - box['viewport']}px below the window")
            self.assertLessEqual(abs(box["headOffset"]), 2, "the header did not start at the top")

            # The point of the box: after scrolling the rows, the column titles are still there.
            pg.evaluate("""() => {
              const w = document.querySelector('[data-fill="1"]');
              w.scrollTop = 260;
            }""")
            pg.wait_for_timeout(250)
            after = pg.evaluate("""() => {
              const wrap = document.querySelector('[data-fill="1"]');
              const th = wrap.querySelector('thead th');
              return {offset: Math.round(th.getBoundingClientRect().top
                                         - wrap.getBoundingClientRect().top),
                      scrolled: wrap.scrollTop};
            }""")
            self.assertGreater(after["scrolled"], 0, "the box did not scroll")
            self.assertLessEqual(abs(after["offset"]), 2,
                                 "the header scrolled away with the rows it labels")
        finally:
            ctx.close()

    def test_stage_dots_sit_under_their_headers(self):
        """Every stage column was centred in the header row and left-aligned in the body.

        `.stage-cell { text-align: center }` lost the cascade to `.table td { text-align: left }`
        (class + element beats one class), so the dot sat at the left edge of its cell while its
        label sat in the middle -- measured, 33px apart on a 110px column. Nobody wrote a failing
        assertion for "the column looks like it slipped", and the 24px dots are the only thing in
        that cell, so the misalignment is the whole reading of the column.
        """
        made = self._post("/api/v1/releases", {
            "component": "foot-one", "version": "1.0.0", "pipeline": "ux-simple"})
        release_id = made.get("id", "")
        self.assertTrue(release_id, f"could not create a release fixture: {made}")
        deadline = time.time() + 60
        while time.time() < deadline:
            with self.opener.open(self._base() + f"/api/v1/releases/{release_id}", timeout=10) as r:
                if json.loads(r.read().decode()).get("status") in (
                        "success", "failed", "canceled", "timed_out"):
                    break
            time.sleep(0.4)

        ctx, pg = self._open("/releases", width=1440)
        try:
            pg.wait_for_selector(".stage-cell .status-dot", timeout=20000)
            offsets = pg.evaluate("""() => {
              const ths = [...document.querySelectorAll('.release-table thead th')];
              const tds = [...document.querySelectorAll('.release-table tbody tr:first-child td')];
              const stages = [];
              ths.forEach((th, i) => {
                if (!th.classList.contains('stage-col') || !tds[i]) return;
                const dot = tds[i].querySelector('.status-dot, .stage-cell__none');
                if (!dot) return;
                const a = th.getBoundingClientRect(), b = dot.getBoundingClientRect();
                const dx = (b.x + b.width / 2) - (a.x + a.width / 2);
                stages.push({head: th.innerText.trim(), dx: Math.round(dx * 10) / 10});
              });
              const cell = document.querySelector('.rel-row__status');
              const dot = cell.querySelector('.status-dot');
              const c = cell.getBoundingClientRect(), d = dot.getBoundingClientRect();
              const sdx = (d.x + d.width / 2) - (c.x + c.width / 2);
              return {stages, status: Math.round(sdx * 10) / 10};
            }""")
            self.assertTrue(offsets["stages"], "no stage column rendered in the release row")
            for stage in offsets["stages"]:
                self.assertLessEqual(
                    abs(stage["dx"]), 1,
                    f"the dot under {stage['head']} sits {stage['dx']}px off the header's centre")
            self.assertLessEqual(abs(offsets["status"]), 1,
                                 f"the status dot is {offsets['status']}px off its column's centre")
        finally:
            ctx.close()

    def test_the_ledger_search_filters_and_keeps_the_caret(self):
        """The ledger had a component select, a status select and a label box -- everything except
        the one thing a reader arrives with: a version they remember, a component name, a pipeline
        or an id from a link.

        Two releases, so "filtered" means one row and not "there was only ever one". The caret
        assertion matters as much as the filtering: the first version of this page rebuilt the
        toolbar on every reload, which blurred the box after the first keystroke.
        """
        for version in ("7.7.7", "7.7.8"):
            made = self._post("/api/v1/releases", {
                "component": "foot-one", "version": version, "pipeline": "ux-simple"})
            self.assertTrue(made.get("id"), f"could not create the {version} fixture: {made}")

        ctx, pg = self._open("/releases", width=1440)
        try:
            pg.wait_for_selector(".release-table tbody .rel-row", timeout=20000)
            box = pg.locator(".toolbar input[type=search]")
            self.assertEqual(box.count(), 1, "the ledger has no search box")

            box.fill("7.7.8")
            pg.wait_for_timeout(900)
            rows = pg.evaluate(
                "() => [...document.querySelectorAll('.release-table tbody .rel-row')]"
                ".map((r) => r.innerText)")
            self.assertEqual(len(rows), 1, f"the search did not narrow the ledger: {rows}")
            self.assertIn("7.7.8", rows[0])
            self.assertTrue(
                pg.evaluate("() => document.activeElement"
                            " === document.querySelector('.toolbar input[type=search]')"),
                "the search box lost the caret while the rows reloaded")

            box.fill("")
            pg.wait_for_timeout(900)
            self.assertGreaterEqual(
                pg.locator(".release-table tbody .rel-row").count(), 2,
                "clearing the search did not bring the other release back")
        finally:
            ctx.close()

    def test_every_page_takes_the_window_except_the_form_that_should_not(self):
        """A fixed 1400px content box scrolled the seventeen-column ledger sideways at 1920 while
        ~250px of unused air sat on each side, and the gap only grew as the window did.

        The rule covers every page whose body is a table, a row list, a dashboard, a two-pane
        editor or a card grid: the extra width lands in the row rather than in a longer line of
        prose. Card pages take it by adding columns instead of stretching one card -- measured at
        1920 before that, an application card put its name at x=150 and its buttons at x=1550 with
        1400px of nothing between.

        The component registry takes the wide tier in both views now too: its grid spends the
        width on more columns and its table has six columns to place. Only the release-policy form
        keeps the reading width, where a label and its input 1600px apart is not a wider form but
        a worse one."""
        wide_cases = ("/releases", "/components", "/users", "/accounts", "/schedules", "/runs",
                      "/credentials", "/ops", "/applications", "/workflows", "/modules",
                      "/component-templates", "/ledger-templates")
        narrow_cases = ("/control",)
        for width, floor in ((1920, 1600), (2560, 1900)):
            for path in wide_cases + narrow_cases:
                wide = path in wide_cases
                ctx, pg = self._open(path, width=width)
                try:
                    pg.wait_for_function(
                        "() => { const c = document.querySelector('.app__content');"
                        " return c && c.children.length > 0; }", timeout=20000)
                    pg.wait_for_timeout(200)
                    box = pg.evaluate("""() => {
                      const c = document.querySelector('.app__content');
                      return { w: Math.round(c.getBoundingClientRect().width),
                               wide: c.classList.contains('app__content--wide'),
                               docOver: document.documentElement.scrollWidth - innerWidth };
                    }""")
                    with self.subTest(path=path, width=width):
                        self.assertEqual(box["wide"], wide,
                                         f"{path} @{width}px: the wide class is {box['wide']}")
                        if wide:
                            self.assertGreaterEqual(
                                box["w"], floor,
                                f"{path} @{width}px: content stayed at {box['w']}px, the width is unused")
                        else:
                            self.assertLessEqual(
                                box["w"], 1400,
                                f"{path} @{width}px: grew to {box['w']}px, past the reading width")
                        self.assertLessEqual(box["docOver"], 0, f"{path} @{width}px: scrolls sideways")
                finally:
                    ctx.close()

    def test_a_card_page_spends_the_extra_width_on_columns(self):
        """The other half of the rule: a card page that simply got wider would be a 1600px strip
        with its buttons at the far edge. The grid reflows instead, so at 1920 the applications
        page shows more than one card per row and no card is a strip."""
        ctx, pg = self._open("/applications", width=1920)
        try:
            pg.wait_for_selector(".card-grid .card", timeout=20000)
            m = pg.evaluate("""() => {
              const g = document.querySelector('.card-grid');
              const card = g.querySelector('.card');
              const c = document.querySelector('.app__content');
              return { cols: getComputedStyle(g).gridTemplateColumns.split(' ').length,
                       card: Math.round(card.getBoundingClientRect().width),
                       wide: c.classList.contains('app__content--wide') };
            }""")
            self.assertTrue(m["wide"], f"the card page did not take the window: {m}")
            self.assertGreaterEqual(m["cols"], 2, f"one card per row at 1920: {m}")
            self.assertLessEqual(m["card"], 900, f"a card became a strip: {m}")
        finally:
            ctx.close()

    def test_a_card_page_is_scrolled_by_the_page_not_a_pane(self):
        """A short window turned the applications into a ~200px pane: the fourth card was cut in
        half, the fifth was out of sight, and the scrollbar sat inside the card area instead of at
        the window's edge -- with the space below the cards still empty.

        A table earns a pane because its header has to stay; a card list has nothing to pin, so it
        is read by scrolling the page (see the note above `fitFills`). Measured at 1080x640, the
        window this was reported on."""
        for i in range(5):
            self._post("/api/v1/applications", {
                "id": f"90000000000000{i}", "name": f"card-page-{i}"})
        for path in ("/applications", "/workflows", "/modules"):
            ctx, pg = self._open(path, width=1080, height=640)
            try:
                pg.wait_for_selector(".card-grid .card", timeout=20000)
                pg.wait_for_timeout(400)
                m = pg.evaluate("""() => {
                  const g = document.querySelector('.card-grid');
                  const main = document.querySelector('.app__main');
                  const gr = g.getBoundingClientRect(), mr = main.getBoundingClientRect();
                  const page = main.scrollHeight - main.clientHeight;
                  return { maxH: g.style.maxHeight, overflow: getComputedStyle(g).overflowY,
                           inner: g.scrollHeight - g.clientHeight,
                           page,
                           reachable: Math.round(gr.bottom - mr.bottom - page),
                           cards: g.querySelectorAll('.card').length };
                }""")
                with self.subTest(path=path):
                    self.assertEqual(m["maxH"], "", "the card grid was given a height")
                    self.assertNotEqual(m["overflow"], "auto",
                                        "the cards scroll inside their own pane")
                    self.assertLessEqual(m["inner"], 1, "a card is clipped by the grid")
                    self.assertLessEqual(m["reachable"], 1,
                                         "the last card cannot be reached by scrolling the page")
            finally:
                ctx.close()

    def test_the_run_list_scrolls_under_its_own_header(self):
        """Twenty runs scrolled the head, the filters and the stats off the screen, so the pager sat
        under a list whose controls you could no longer see. The list is the page's scroll pane now,
        and the pager stays on screen.

        Six extra runs: the fixture starts two, and two rows do not overflow a 500px pane, so
        without them this would pass on a page that had not changed at all."""
        for _ in range(6):
            self._make_run("ux-simple")
        ctx, pg = self._open("/runs", width=1440, height=900)
        try:
            pg.wait_for_selector(".run-list", timeout=20000)
            pg.wait_for_timeout(400)
            m = pg.evaluate("""() => {
              const main = document.querySelector('.app__main');
              const list = document.querySelector('.run-list');
              const pager = document.querySelector('[class*=pager]');
              const onScreen = pager ? pager.getBoundingClientRect().bottom <= innerHeight : null;
              return { page: main.scrollHeight - main.clientHeight,
                       pane: list.scrollHeight - list.clientHeight,
                       pagerOnScreen: onScreen };
            }""")
            self.assertLessEqual(m["page"], 2, f"the page still scrolls as a whole: {m}")
            self.assertGreater(m["pane"], 0, f"the run list does not scroll: {m}")
            self.assertTrue(m["pagerOnScreen"], f"the pager left the screen: {m}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- UI-11

    def test_no_english_sentences_are_left_in_the_chinese_ui(self):
        """The three reported regions: the run list verdict, the run detail labels, the cron text."""
        ctx, pg = self._open("/runs")
        try:
            pg.wait_for_selector("a.run-item", timeout=15000)
            text = self._body(pg)
            for phrase in ENGLISH_SENTENCES:
                self.assertNotIn(phrase, text, f"the run list still prints “{phrase}”")
            self.assertIn("全部阶段成功", text,
                          "the verdict is not translated at all -- did the run message mapping go?")
        finally:
            ctx.close()

        ctx, pg = self._open("/schedules")
        try:
            pg.wait_for_selector(".table tbody tr", timeout=15000)
            text = self._body(pg)
            for phrase in ENGLISH_SENTENCES:
                self.assertNotIn(phrase, text, f"the schedules page still prints “{phrase}”")
            self.assertIn("每天 05:00", text,
                          f"the cron expression was not described in the zh-CN locale: {text[:400]}")
        finally:
            ctx.close()

    def test_run_detail_labels_are_translated(self):
        """`Stage` / `Step` / `Backend` were string literals in run-detail.js."""
        ctx, pg = self._open("/runs")
        try:
            pg.wait_for_selector("a.run-item", timeout=15000)
            pg.click("a.run-item")
            pg.wait_for_timeout(2500)
            labels = pg.evaluate("""() => [...document.querySelectorAll('.stat__label')]
              .map((el) => el.textContent.trim())""")
            for english in ("Stage", "Step", "Backend"):
                self.assertNotIn(english, labels, f"a stat card is still labelled “{english}”: {labels}")
            self.assertIn("阶段", labels, f"the stage card lost its label: {labels}")
            self.assertIn("执行后端", labels, f"the backend card lost its label: {labels}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- typing

    def test_typing_in_a_filter_keeps_the_caret(self):
        """A keystroke redrew the whole page, including the field being typed into.

        `paint()` replaced every node on the page, and the browser blurs a node that leaves the
        document -- so the first letter of a search put the caret on the floor, the second landed
        nowhere, and the list "reloaded" on each key. Only the results depend on the keyword, and
        they now have a node of their own."""
        for path, selector in (("/components", ".toolbar input.input"),
                               ("/releases", ".toolbar input[list]")):
            ctx, pg = self._open(path)
            try:
                box = pg.wait_for_selector(selector, timeout=20000)
                box.click()
                state = {}
                for ch in "abc":
                    pg.keyboard.type(ch, delay=60)
                    state = pg.evaluate(
                        "(sel) => { const el = document.querySelector(sel);"
                        " return { focused: document.activeElement === el, value: el.value }; }",
                        selector)
                    with self.subTest(path=path, typed=ch):
                        self.assertTrue(state["focused"],
                                        f"{path}: the caret left the filter after “{ch}”")
                with self.subTest(path=path):
                    self.assertEqual(state["value"], "abc",
                                     f"{path}: the field lost what had already been typed")
                if path == "/components":
                    # ... and the filter still filters: no fixture component contains "abc"
                    pg.wait_for_timeout(200)
                    self.assertEqual(pg.locator(".comp-card").count(), 0,
                                     "the list was not filtered while the caret stayed put")
                else:
                    pg.wait_for_timeout(900)     # 350ms debounce, then the reload
                    self.assertIn("tag=abc", pg.url,
                                  "the label search never reached the query string")
            finally:
                ctx.close()

    # ---------------------------------------------------------------- the window

    def test_the_run_page_uses_the_window_and_scrolls_under_its_tabs(self):
        """At 1920 the reading width left 260px of air on each side while the stage list pushed the
        tab strip off the top of the window. The page takes the window now, and its tab body is the
        fill box: the head, the stats and the tabs stay put while the stages scroll under them."""
        ctx, pg = self._open(f"/runs/{self.long_run_id}", width=1920, height=960)
        try:
            pg.wait_for_selector(".run-tabpanel", timeout=20000)
            pg.wait_for_timeout(500)
            box = pg.evaluate("""() => {
              const c = document.querySelector('.app__content');
              const m = document.querySelector('.app__main');
              const p = document.querySelector('.run-tabpanel');
              return { w: Math.round(c.getBoundingClientRect().width),
                       wide: c.classList.contains('app__content--wide'),
                       page: m.scrollHeight - m.clientHeight,
                       panel: p.scrollHeight - p.clientHeight,
                       doc: document.documentElement.scrollWidth - innerWidth };
            }""")
            self.assertTrue(box["wide"], f"the run page stayed at the reading width: {box}")
            self.assertGreaterEqual(box["w"], 1600, f"the width is unused: {box}")
            self.assertLessEqual(box["page"], 2, f"the page still scrolls as a whole: {box}")
            self.assertGreater(box["panel"], 0, f"the tab body does not scroll: {box}")
            self.assertLessEqual(box["doc"], 0, f"the page scrolls sideways: {box}")
        finally:
            ctx.close()

    def test_the_console_fills_the_tab_body(self):
        """The tab body was a fill box but the console inside kept a fixed 420px, so a 900px window
        ended the log page ~250px above the bottom with blank page under it. The body is a frame
        around one pane: the pane takes the frame's height and scrolls inside it."""
        ctx, pg = self._open(f"/runs/{self.long_run_id}", width=1440, height=900)
        try:
            pg.wait_for_selector(".run-tabpanel", timeout=20000)
            pg.evaluate("""() => [...document.querySelectorAll('button.tab')]
                .find((b) => b.textContent.trim().startsWith('日志')).click()""")
            pg.wait_for_selector(".log-view", timeout=15000)
            pg.wait_for_timeout(500)
            m = pg.evaluate("""() => {
              const panel = document.querySelector('.run-tabpanel');
              const view = document.querySelector('.log-view');
              const main = document.querySelector('.app__main');
              const pr = panel.getBoundingClientRect(), vr = view.getBoundingClientRect();
              return { gap: Math.round(pr.bottom - vr.bottom),
                       console: Math.round(vr.height),
                       panel: Math.round(pr.height),
                       page: main.scrollHeight - main.clientHeight };
            }""")
            # A border and a rounding pixel are allowed; a band of page is not.
            self.assertLessEqual(abs(m["gap"]), 2, f"blank space under the console: {m}")
            self.assertGreater(m["console"], 420, f"the console kept its fixed 420px box: {m}")
            self.assertLessEqual(m["page"], 2, f"the page scrolled instead of the console: {m}")
        finally:
            ctx.close()

    def test_the_console_keeps_its_box_where_the_page_scrolls(self):
        """The counter-case: on a phone the tab body has no height to grow into, and a console that
        grew to its content would make a 347-line log a thirty-thousand-pixel page. It stays 420px
        and scrolls itself, with the page scrolling as usual."""
        ctx, pg = self._open(f"/runs/{self.long_run_id}", width=390, height=844)
        try:
            pg.wait_for_selector(".run-tabpanel", timeout=20000)
            pg.evaluate("""() => [...document.querySelectorAll('button.tab')]
                .find((b) => b.textContent.trim().startsWith('日志')).click()""")
            pg.wait_for_selector(".log-view", timeout=15000)
            pg.wait_for_timeout(500)
            m = pg.evaluate("""() => {
              const panel = document.querySelector('.run-tabpanel');
              const view = document.querySelector('.log-view');
              return { console: Math.round(view.getBoundingClientRect().height),
                       filled: panel.dataset.filled || '',
                       doc: document.documentElement.scrollWidth - innerWidth };
            }""")
            self.assertFalse(m["filled"], f"a phone got a fixed tab body: {m}")
            self.assertTrue(400 <= m["console"] <= 440, f"the console is not its 420px box: {m}")
            self.assertLessEqual(m["doc"], 0, f"the page scrolls sideways: {m}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- UI-12

    def test_cards_that_hold_a_word_render_a_badge(self):
        """The "my role" and "scheduler" cards used to print words at 24px where the
                neighbouring cards print a
        number. They carry a tag / status badge now, and no display-size number slot is left."""
        ctx, pg = self._open("/users")
        try:
            # Wait for the card, do not sleep and hope: the assertion is about the badge, not about
            # the page painting inside `_open`'s fixed 1.6s (a loaded machine missed it once).
            pg.wait_for_selector(".stat__label", timeout=15000)
            m = pg.evaluate("""() => {
              const card = [...document.querySelectorAll('.stat')]
                .find((c) => (c.querySelector('.stat__label') || {}).textContent === '我的角色');
              if (!card) return {found: false};
              const tag = card.querySelector('.role-tag');
              const num = card.querySelector('.stat__value');
              return {found: true, tag: !!tag, text: tag ? tag.textContent.trim() : '',
                      size: num ? parseFloat(getComputedStyle(num).fontSize) : 0};
            }""")
            self.assertTrue(m["found"], "the my-role card is gone")
            self.assertTrue(m["tag"], "the role is still plain text, not a tag")
            self.assertIn(m["text"], ("管理员", "开发者"), f"unexpected role text: {m['text']}")
            self.assertEqual(m["size"], 0, "the role is still rendered in the numeric value slot")
        finally:
            ctx.close()

        ctx, pg = self._open("/schedules")
        try:
            pg.wait_for_selector(".stat__label", timeout=15000)
            m = pg.evaluate("""() => {
              const card = [...document.querySelectorAll('.stat')]
                .find((c) => (c.querySelector('.stat__label') || {}).textContent === '调度器');
              if (!card) return {found: false};
              const badge = card.querySelector('.badge');
              const hint = card.querySelector('.stat__hint');
              return {found: true, badge: badge ? badge.textContent.trim() : '',
                      hint: hint ? hint.textContent.trim() : '',
                      num: !!card.querySelector('.stat__value')};
            }""")
            self.assertTrue(m["found"], "the scheduler card is gone")
            self.assertIn(m["badge"], ("运行中", "未启用"),
                          f"the scheduler state is not a badge: {m['badge']!r}")
            self.assertFalse(m["num"], "the scheduler state still occupies the numeric slot")
            self.assertTrue(m["hint"].startswith("上次检查"),
                            f"the last check time did not move next to the state: {m['hint']!r}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- UI-17

    def test_phone_icon_buttons_are_44px_targets(self):
        """☰ and ⋯ were 36px, the account chip 26px tall. 44 is the size a thumb hits without aiming."""
        ctx, pg = self._open("/runs", width=390, height=844)
        try:
            m = pg.evaluate("""() => {
              const box = (sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {w: Math.round(r.width), h: Math.round(r.height)};
              };
              return {menu: box('.nav-toggle'), more: box('.topbar__more > button'),
                      chip: box('.user-chip')};
            }""")
            for name, key in (("☰", "menu"), ("⋯", "more")):
                box = m[key]
                self.assertIsNotNone(box, f"the {name} button is missing on a phone")
                self.assertGreaterEqual(min(box["w"], box["h"]), 44,
                                        f"the {name} button is {box['w']}×{box['h']}, below 44×44")
            self.assertGreaterEqual(m["chip"]["h"], 32,
                                    f"the account chip is only {m['chip']['h']}px tall")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- N1

    def test_a_second_type_with_the_same_display_name_is_rejected(self):
        """Fourteen types all labelled "QA" made the type dropdown useless. The API refuses the
        duplicate now; the dropdown still disambiguates rows written before that check."""
        r = self._post("/api/v1/credential-types", {
            "name": "ux-qa-two", "kind": "custom", "display": "qa",
            "inputs": {"fields": [], "required": []}, "injectors": {"env": {}}})
        self.assertEqual(r.get("_status"), 409,
                         f"a duplicate display name was accepted: {r}")

        ctx, pg = self._open("/credentials")
        try:
            pg.wait_for_timeout(1200)
            labels = pg.evaluate("""() => [...document.querySelectorAll('.toolbar select option')]
              .map((o) => o.textContent.trim())""")
            self.assertEqual(len(labels), len(set(labels)),
                             f"the type filter shows two identical options: {labels}")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- N3

    def test_the_skeleton_has_the_shape_of_what_is_coming(self):
        """A single grey block says "waiting"; a stat strip plus a table with columns says "a table is
        loading". Cards for the card pages."""
        ctx, pg = self._open("/runs")
        try:
            held = []
            pg.route("**/pages/workflows.js*", lambda r: held.append(r))
            pg.evaluate("() => { location.hash = '#/workflows'; }")
            pg.wait_for_timeout(600)
            cards = pg.evaluate("""() => ({
              stats: document.querySelectorAll('.page-skeleton__stat').length,
              cards: document.querySelectorAll('.page-skeleton__card').length,
              rows: document.querySelectorAll('.page-skeleton__row').length,
            })""")
            self.assertEqual(cards["cards"], 6, f"a card page should draw cards: {cards}")
            self.assertEqual(cards["rows"], 0, f"a card page drew a table: {cards}")
            for r in held:
                r.abort()
            pg.unroute("**/pages/workflows.js*")
        finally:
            ctx.close()

        ctx, pg = self._open("/runs")
        try:
            held = []
            pg.route("**/pages/releases.js*", lambda r: held.append(r))
            pg.evaluate("() => { location.hash = '#/releases'; }")
            pg.wait_for_timeout(600)
            table = pg.evaluate("""() => ({
              stats: document.querySelectorAll('.page-skeleton__stat').length,
              rows: document.querySelectorAll('.page-skeleton__row').length,
              cells: document.querySelectorAll('.page-skeleton__cell').length,
            })""")
            self.assertEqual(table["stats"], 4, f"a table page should sketch its stat strip: {table}")
            self.assertGreaterEqual(table["rows"], 6, f"a table page should sketch rows: {table}")
            self.assertGreaterEqual(table["cells"], table["rows"] * 3,
                                    f"the rows have no columns: {table}")
            for r in held:
                r.abort()
            pg.unroute("**/pages/releases.js*")
        finally:
            ctx.close()


if __name__ == "__main__":              # pragma: no cover
    unittest.main()
