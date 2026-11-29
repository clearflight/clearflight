"""UI/UX acceptance layer (2.5.0): the walkthrough report's measured numbers, turned into checks.

Why this file exists
--------------------
The 2026-10 walkthrough (1440x900 / 820x1180 / 390x844 plus eleven breakpoints) found 18 issues.
Seventeen were layout or colour regressions, and every one of them was invisible to the existing
suites: 867 backend tests green, `test_ui_smoke.py` green, and the top bar still pushed its theme
button 69px outside the viewport. Smoke tests answer "does the page explode"; nothing answered
"is the last pixel of the last column reachable".

So this layer asserts **geometric and colour facts**, not text:

    UI-01  the top bar never overflows, at any of the 17 widths, and the actions are clickable
    UI-02  on a 390x667 drawer every navigation item can be scrolled to
    UI-03  the row actions of the accounts table stay inside the phone viewport
    UI-05  the SSE response head arrives immediately, not with the first keepalive
    UI-06  credential counters are consistent, plaintext can never go negative
    UI-07  body text meets WCAG AA 4.5:1 (3:1 for large text) on its own background
    UI-08  every truncated element carries a tooltip

Colour: backgrounds reached through a gradient are skipped, not guessed. The audit script of the
walkthrough estimated a flat colour under an icon and reported 35 false positives; a test that
guesses would fail forever, so this one only measures elements with a real solid background.

Skip condition: auto-skipped when playwright / chromium is unavailable, like the smoke layer.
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

# The widths of the walkthrough, plus the two that broke during the fix (901 / 360).
WIDTHS = [1920, 1600, 1440, 1366, 1280, 1200, 1100, 1024, 1000, 960, 901, 900, 820, 768,
          600, 480, 414, 390, 360]

# One page per layout family: stat cards, wide table, step rows, audit table.
LAYOUT_PAGES = ["/runs", "/accounts", "/ops", "/workflows"]

IGNORE_CONSOLE = ("favicon", "/api/v1/system/health")

# Reads the geometric facts of the top bar. One evaluate() per width keeps 19 reflows cheap.
TOPBAR_JS = """() => {
  const bar = document.querySelector('.app__topbar');
  const app = document.querySelector('.app');
  const wide = document.querySelector('.topbar__wide');
  const outside = [];
  if (wide && getComputedStyle(wide).display !== 'none') {
    for (const el of wide.children) {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && (r.right > innerWidth + 1 || r.left < -1)) {
        outside.push((el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
      }
    }
  }
  // scrollWidth alone is not enough: the right cluster is a nowrap flex row, so a child that does
  // not fit simply paints past the edge without growing any scroll box. 2.5.0 passed this check at
  // 1024px and still cut the "API" button in half. Measure the right edge of the last visible child.
  const cs = getComputedStyle(bar);
  const limit = bar.getBoundingClientRect().right - parseFloat(cs.paddingRight || '0');
  const kids = [...bar.querySelector('.topbar__right').children]
    .filter((k) => getComputedStyle(k).display !== 'none');
  const edge = kids.length
    ? Math.round((Math.max(...kids.map((k) => k.getBoundingClientRect().right)) - limit) * 10) / 10
    : 0;
  return {
    bar: bar.scrollWidth - bar.clientWidth,
    edge,
    app: app.scrollWidth - app.clientWidth,
    doc: document.documentElement.scrollWidth - innerWidth,
    outside,
    wideVisible: !!wide && getComputedStyle(wide).display !== 'none',
  };
}"""

# Document-level horizontal scrolling must stay 0 here too: the shell clips it, which is exactly
# how UI-01 stayed invisible -- the content was painted, just outside the viewport.
TRUNCATION_JS = """() => {
  const skip = new Set(['INPUT', 'SELECT', 'TEXTAREA', 'svg', 'SVG', 'CANVAS']);
  const clipped = [];
  for (const el of document.querySelectorAll('.app__main *')) {
    if (skip.has(el.tagName)) continue;
    if (el.children.length) continue;                 // leaf text only: a wrapper clips on purpose
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (el.scrollWidth <= el.clientWidth + 1) continue;
    if (!(el.textContent || '').trim()) continue;      // an icon box is not truncated text
    const label = (el.getAttribute('title') || '').trim();
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (label || aria) continue;
    clipped.push({tag: el.tagName, cls: String(el.className).slice(0, 40),
                  text: (el.textContent || '').trim().slice(0, 40),
                  over: el.scrollWidth - el.clientWidth});
  }
  return clipped;
}"""

CONTRAST_JS = """(selectors) => {
  const parse = (c) => {
    const m = String(c).match(/rgba?\\(([^)]+)\\)/);
    if (!m) return null;
    const p = m[1].split(',').map(Number);
    return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1};
  };
  const lum = ({r, g, b}) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const ratio = (a, b) => {
    const l1 = lum(a), l2 = lum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  // Nearest ancestor that actually paints a solid background; gradients are "unknown", not white.
  const bgOf = (el) => {
    let n = el;
    while (n && n !== document.documentElement) {
      const s = getComputedStyle(n);
      if (s.backgroundImage && s.backgroundImage !== 'none') return {gradient: true};
      const c = parse(s.backgroundColor);
      if (c && c.a > 0.9) return c;
      n = n.parentElement;
    }
    return {r: 255, g: 255, b: 255, a: 1};
  };
  const rows = [];
  let skipped = 0;
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const rect = el.getBoundingClientRect();
      if (!rect.width || !rect.height) continue;
      const text = (el.textContent || '').trim();
      if (!text) continue;
      const s = getComputedStyle(el);
      const fg = parse(s.color);
      const bg = bgOf(el);
      if (!fg || bg.gradient) { skipped += 1; continue; }
      const size = parseFloat(s.fontSize);
      const bold = Number(s.fontWeight) >= 700;
      const large = size >= 24 || (size >= 18.66 && bold);
      rows.push({sel, text: text.slice(0, 30), size,
                 ratio: Math.round(ratio(fg, bg) * 100) / 100,
                 need: large ? 3 : 4.5});
    }
  }
  return {checked: rows.length, skipped, bad: rows.filter((r) => r.ratio < r.need)};
}"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestUIUX(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="af-uiux-")
        # Its own database: "run this file alone" and "run the whole suite" must test the same
        # thing, and inheriting CLEARFLIGHT_DB_URL from tests/_harness made them differ.
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux250"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        # Server output goes to a file, never to an unread pipe: this suite makes hundreds of
        # requests, the access log passes 64KB, and a full pipe blocks uvicorn mid-write -- every
        # page then times out at `domcontentloaded` with no error anywhere. (Found the hard way.)
        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env,
            stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        # Deliberately **no** accounts: an empty instance runs in anonymous-operator mode, and
        # the moment a user exists every page shows the login form instead of the shell. The
        # signed-in checks live in TestUIUXSignedIn below, with their own instance.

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

    # ------------------------------------------------------------------ helpers

    @classmethod
    def _base(cls) -> str:
        return f"http://127.0.0.1:{cls.port}"

    @classmethod
    def _wait_ready(cls) -> None:
        url = cls._base() + "/api/v1/system/health"
        deadline = time.time() + 40
        while time.time() < deadline:
            if cls.proc.poll() is not None:            # pragma: no cover
                try:
                    out = Path(cls.logpath).read_text(encoding="utf-8", errors="replace")[-2000:]
                except Exception:
                    out = "(no server log)"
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
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            cls._base() + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    def _open(self, hash_path: str, width: int = 1400, height: int = 950):
        pg = self.browser.new_page(viewport={"width": width, "height": height},
                                   locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}")
              if m.type == "error" and not any(x in m.text for x in IGNORE_CONSOLE)
              else None)
        pg.goto(f"{self._base()}/#{hash_path}", wait_until="domcontentloaded")
        pg.wait_for_timeout(1400)          # first-paint requests + polish.js decoration
        return pg, errs

    # ------------------------------------------------------------------ UI-01

    def test_topbar_never_overflows_at_any_width(self):
        """The top bar is a single row that must fit, at all 19 widths.

        Root cause of the 2.4.0 regression: `.topbar__wide` was a block `div`, and the `.select`
        base class says `width: 100%` -- inside a block of unknown width that resolves to 155px,
        which pushed the theme button 69px past the right edge at every width >= 1024px. Nothing
        threw, nothing scrolled (the shell clips), the button was simply unclickable.
        """
        pg, _ = self._open("/runs")
        try:
            for width in WIDTHS:
                with self.subTest(width=width):
                    pg.set_viewport_size({"width": width, "height": 900})
                    pg.wait_for_timeout(90)
                    m = pg.evaluate(TOPBAR_JS)
                    self.assertLessEqual(m["bar"], 0, f"top bar overflows by {m['bar']}px at {width}")
                    # the real edge: no child of the right cluster may end past the padding box
                    self.assertLessEqual(m["edge"], 0.5,
                                         f"the top bar's last action ends {m['edge']}px "
                                         f"past the edge at {width}")
                    self.assertLessEqual(m["doc"], 0, f"document overflows by {m['doc']}px at {width}")
                    self.assertEqual(m["outside"], [],
                                     f"painted outside the viewport at {width}: {m['outside']}")
        finally:
            pg.close()

    def test_theme_switch_is_reachable_on_desktop_and_phone(self):
        """The two ways in: the ◐ button on wide screens, the "⋯" menu below 1000px."""
        pg, _ = self._open("/runs", width=1440)
        try:
            before = pg.evaluate("() => document.documentElement.dataset.theme || 'light'")
            pg.click(".topbar__wide button.btn--icon:has-text('◐')")
            pg.wait_for_timeout(300)
            self.assertNotEqual(
                pg.evaluate("() => document.documentElement.dataset.theme || 'light'"), before,
                "the theme button on a 1440px screen does not switch the theme")
        finally:
            pg.close()

        pg, _ = self._open("/runs", width=390, height=844)
        try:
            wide_shown = ("() => getComputedStyle(document.querySelector('.topbar__wide'))"
                          ".display !== 'none'")
            self.assertFalse(pg.evaluate(wide_shown),
                             "the wide action group must be folded away on a phone")
            pg.click(".topbar__more > button")
            pg.wait_for_timeout(250)
            menu = pg.evaluate("""() => {
              const m = document.querySelector('.topbar__menu');
              const r = m.getBoundingClientRect();
              return {visible: getComputedStyle(m).display !== 'none',
                      left: r.left, right: r.right, width: innerWidth};
            }""")
            self.assertTrue(menu["visible"], "the ⋯ menu does not open on a phone")
            self.assertLessEqual(menu["right"], menu["width"] + 1, "the ⋯ menu is painted off screen")
            before = pg.evaluate("() => document.documentElement.dataset.theme || 'light'")
            # The theme entry is the only menu row carrying the half-circle icon
            pg.click(".topbar__menu .topbar__menu-item:has(.topbar__menu-icon)")
            pg.wait_for_timeout(300)
            self.assertNotEqual(
                pg.evaluate("() => document.documentElement.dataset.theme || 'light'"), before,
                "the theme entry inside the ⋯ menu does not switch the theme")
        finally:
            pg.close()

    # ------------------------------------------------------------------ UI-02

    def test_drawer_scrolls_to_the_last_nav_item(self):
        """390x667: the drawer is the only navigation, so its last entry must be scrollable into
        view. It used to start at y=124 (70px of dead space under the top bar) and not scroll at
        all -- "members / accounts / release policy / operations" were unreachable."""
        pg, _ = self._open("/runs", width=390, height=667)
        try:
            pg.click(".nav-toggle")
            pg.wait_for_timeout(400)
            m = pg.evaluate("""() => {
              const sb = document.querySelector('.app__sidebar');
              const bar = document.querySelector('.app__topbar');
              sb.scrollTop = 1e7;
              const items = [...document.querySelectorAll('.nav__item')];
              const last = items[items.length - 1].getBoundingClientRect();
              return {
                gap: Math.round(sb.getBoundingClientRect().top - bar.getBoundingClientRect().bottom),
                lastTop: Math.round(last.top), lastBottom: Math.round(last.bottom),
                vh: innerHeight, count: items.length,
                scrollable: sb.scrollHeight - sb.clientHeight,
              };
            }""")
            self.assertGreaterEqual(m["count"], 10, "the drawer lost navigation entries")
            self.assertLessEqual(m["gap"], 1, f"the drawer starts {m['gap']}px below the top bar")
            self.assertGreaterEqual(m["gap"], -1, "the drawer overlaps the top bar")
            self.assertGreater(m["lastBottom"], 0, "the last navigation entry is scrolled out of view")
            self.assertLessEqual(m["lastBottom"], m["vh"],
                                 f"the last navigation entry ends at y={m['lastBottom']} "
                                 f"on a {m['vh']}px screen -- unreachable")
        finally:
            pg.close()

    # ------------------------------------------------------------------ UI-03

    # ------------------------------------------------------------------ UI-08

    def test_every_truncated_element_has_a_tooltip(self):
        """0% of the clipped elements carried a `title` (24 on desktop, 133 on a phone).

        Only leaf text counts: a wrapper that clips on purpose (the scroll container) is the fix,
        not the bug.
        """
        for path in LAYOUT_PAGES:
            with self.subTest(page=path):
                pg, errs = self._open(path, width=390, height=844)
                try:
                    clipped = pg.evaluate(TRUNCATION_JS)
                    self.assertEqual(clipped, [],
                                     f"{path} clips text without a tooltip: {clipped[:5]}")
                    self.assertEqual(errs, [], f"{path} raised JS errors: {errs}")
                finally:
                    pg.close()

    # ------------------------------------------------------------------ UI-07

    def test_body_text_meets_wcag_aa(self):
        """`--fg-subtle` was #95a1ae: 2.63:1 on white, 2.41:1 on the app background, used 394
        times. AA needs 4.5:1 for body text and 3:1 for large text.

        Measured on the rendered page rather than parsed out of the token file: a token can be
        right while a component overrides the colour inline.
        """
        selectors = [".page-head__title", ".page-head__desc", ".stat__label", ".stat__hint",
                     ".subtle", ".nav__item", ".nav__group-title", ".topbar__sub",
                     ".table th", ".table td", ".btn--primary", ".chip", ".badge"]
        for path in ("/runs", "/accounts"):
            with self.subTest(page=path):
                pg, _ = self._open(path, width=1440)
                try:
                    r = pg.evaluate(CONTRAST_JS, selectors)
                    self.assertGreaterEqual(r["checked"], 8,
                                            f"only {r['checked']} text nodes measured on {path}")
                    self.assertEqual(r["bad"], [],
                                     f"{path} has text below WCAG AA: {r['bad'][:6]}")
                finally:
                    pg.close()

    def test_dark_theme_text_meets_wcag_aa(self):
        """Dark mode had its own dark-on-dark pair: #6d7a84 on #12181f is 3.89:1."""
        pg, _ = self._open("/runs", width=1440)
        try:
            pg.evaluate("""() => {
              const p = JSON.parse(localStorage.getItem('clearflight.ui.prefs') || '{}');
              p.theme = 'dark';
              localStorage.setItem('clearflight.ui.prefs', JSON.stringify(p));
            }""")
            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_timeout(1400)
            theme = pg.evaluate("() => document.documentElement.dataset.theme")
            self.assertEqual(theme, "dark", "the dark theme did not apply")
            r = pg.evaluate(CONTRAST_JS, [".page-head__desc", ".stat__label", ".subtle",
                                          ".nav__item", ".table td"])
            self.assertEqual(r["bad"], [], f"dark theme text below WCAG AA: {r['bad'][:6]}")
        finally:
            pg.close()

    # ------------------------------------------------------------------ UI-05

    def test_sse_headers_arrive_without_waiting_for_an_event(self):
        """Starlette sends the response head together with the first body chunk. A stream that
        starts with `await q.get()` therefore holds the head for the whole 15s keepalive, and the
        run page shows "disconnected, reconnecting…" on every single visit."""
        flows = self._api("GET", "/api/v1/workflows")
        names = [w.get("name") for w in (flows if isinstance(flows, list) else []) if w.get("name")]
        if not names:
            self.skipTest("no workflow to start")
        out = self._api("POST", "/api/v1/runs", {"workflow": names[0], "params": {}})
        rid = (out or {}).get("id")
        self.assertTrue(rid, f"could not start a run: {out}")

        path = f"/api/v1/runs/{rid}/events"
        req = urllib.request.Request(self._base() + path, headers={"Accept": "text/event-stream"})
        started = time.time()
        with urllib.request.urlopen(req, timeout=20) as r:
            self.assertEqual(r.status, 200)
            first = r.read(32)
        ttfb = time.time() - started
        self.assertLess(ttfb, 1.0,
                        f"the SSE response head took {ttfb:.2f}s -- the client sits in 'connecting'")
        self.assertIn(b": connected", first,
                      f"the first bytes are not the preamble: {first!r}")

    # ------------------------------------------------------------------ UI-06

    def test_credential_counters_are_consistent(self):
        """`total` was filtered by application while `encrypted` counted globally, so the page
        printed "plaintext -1". Three numbers, one scope, and plaintext can never go negative."""
        stats = self._api("GET", "/api/v1/credentials/stats")
        self.assertNotIn("_status", stats, f"stats failed: {stats}")
        for key in ("total", "encrypted", "plaintext"):
            self.assertIn(key, stats, f"missing counter {key}")
            self.assertGreaterEqual(stats[key], 0, f"{key} is negative: {stats}")
        self.assertEqual(stats["plaintext"], stats["total"] - stats["encrypted"],
                         f"the three counters disagree: {stats}")


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestUIUXSignedIn(unittest.TestCase):
    """The accounts table only exists for a signed-in system administrator.

    A second instance, because signing in changes everything else: with one account in the
    database anonymous-operator mode is off and every other page asks for a password, so mixing
    the two in one class would make the suite order-dependent.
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
        cls.tmpdir = tempfile.mkdtemp(prefix="af-uiux-in-")
        # Its own database: "run this file alone" and "run the whole suite" must test the same
        # thing, and inheriting CLEARFLIGHT_DB_URL from tests/_harness made them differ.
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiux250"),
               "CLEARFLIGHT_DATA_DIR": os.path.join(cls.tmpdir, "data"),
               "CLEARFLIGHT_CLEANUP_ENABLED": "0",
               "CLEARFLIGHT_SCHEDULER_ENABLED": "0",
               "CLEARFLIGHT_BACKEND": "local"}
        cls.logpath = os.path.join(cls.tmpdir, "server.log")
        cls.log = open(cls.logpath, "w", encoding="utf-8")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "clearflight", "--host", "127.0.0.1", "--port", str(cls.port)],
            cwd=str(ROOT), env=env,
            stdout=cls.log, stderr=subprocess.STDOUT, text=True)
        cls._wait_ready()

        # The first registrant is the system administrator of the instance -- that is the only
        # path to an admin without an admin, and it also leaves a session cookie in the jar.
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps({"username": "ux-admin", "password": "S3cure-elsewhere-9",
                           "display_name": "UX admin"}).encode()
        req = urllib.request.Request(cls._base() + "/api/v1/auth/register", data=body,
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=20):
            pass
        cls.jar = jar
        cls.session = next(c.value for c in jar if c.name == "clearflight_session")
        cls.opener = opener          # keeps the cookie for the API-side fixtures

        # Two more accounts: the row-height check needs rows that are not "you".
        # Password must not contain the username (policy), names stay similar in length so a
        # difference in height means the layout broke, not that a name is long.
        for i, name in enumerate(("anna", "boris"), start=1):
            made = cls._post("/api/v1/users", {"username": name,
                                               "password": f"S3cure-elsewhere-{i}",
                                               "display_name": f"ops user {i}",
                                               "role": "developer"})
            if "id" not in made:
                raise RuntimeError(f"could not create the fixture account {name}: {made}")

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
        """POST as the administrator: session cookie from the jar + the double-submit CSRF pair."""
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
            return {"_status": e.code, "_body": e.read().decode()[:300]}

    def _open(self, path: str, width: int = 1400, height: int = 950):
        ctx = self.browser.new_context(viewport={"width": width, "height": height},
                                       locale="zh-CN")
        ctx.add_cookies([{"name": "clearflight_session", "value": self.session,
                          "domain": "127.0.0.1", "path": "/"}])
        pg = ctx.new_page()
        pg.goto(f"{self._base()}/#{path}", wait_until="domcontentloaded")
        pg.wait_for_timeout(1400)
        return ctx, pg

    def test_account_rows_line_up_and_actions_are_reachable_on_a_phone(self):
        """UI-03 + UI-19: at 390px the four buttons sat 350px off screen, and rows were 86 / 66 /
        48px tall because application chips wrapped onto a second line."""
        ctx, pg = self._open("/accounts", width=390, height=844)
        try:
            pg.wait_for_selector(".user-table tbody tr", timeout=10000)
            rows = pg.evaluate("""() => [...document.querySelectorAll('.user-table tbody tr')]
              .map((tr) => Math.round(tr.getBoundingClientRect().height))""")
            self.assertGreaterEqual(len(rows), 3, f"expected the accounts rows, got {rows}")
            self.assertLessEqual(max(rows) - min(rows), 4,
                                 f"row heights differ by more than a line: {rows}")
            # UI-18: chips wrapped onto a second line, which is what made the heights differ
            chips = pg.evaluate("""() => [...document.querySelectorAll('.user-table .app-chips')]
              .map((el) => ({wrap: getComputedStyle(el).whiteSpace,
                             count: el.querySelectorAll('.app-chip').length}))""")
            self.assertTrue(chips, "no application chips on the accounts table")
            for c in chips:
                self.assertEqual(c["wrap"], "nowrap", "application chips wrap onto a second line")
                self.assertLessEqual(c["count"], 3, "chips were not folded into +N")

            m = pg.evaluate("""() => {
              const btn = document.querySelector('.user-table .acts-more');
              if (!btn) return {found: false};
              const r = btn.getBoundingClientRect();
              return {found: true, left: Math.round(r.left), right: Math.round(r.right),
                      vw: innerWidth, height: Math.round(r.height)};
            }""")
            self.assertTrue(m["found"], "no ⋯ action button on a phone-width accounts table")
            self.assertGreaterEqual(m["left"], 0, f"the action button starts at x={m['left']}")
            self.assertLessEqual(m["right"], m["vw"],
                                 f"the action button ends at x={m['right']} on a {m['vw']}px screen")
            self.assertGreaterEqual(m["height"], 28, "the action button is a 26px target")

            pg.click(".user-table .acts-more")
            pg.wait_for_selector(".sheet-action", timeout=8000)
            sheet = pg.evaluate("""() => {
              const rows = [...document.querySelectorAll('.sheet-action')];
              const last = rows[rows.length - 1].getBoundingClientRect();
              return {count: rows.length, lastBottom: Math.round(last.bottom), vh: innerHeight,
                      labels: rows.map((r) => r.textContent.trim()),
                      height: Math.round(rows[0].getBoundingClientRect().height)};
            }""")
            self.assertEqual(sheet["count"], 4, f"the sheet lost actions: {sheet['labels']}")
            self.assertLessEqual(sheet["lastBottom"], sheet["vh"],
                                 "the last action in the sheet is outside the viewport")
            self.assertGreaterEqual(sheet["height"], 40, "the sheet rows are below a tappable size")
        finally:
            ctx.close()

    def test_audit_details_expand_instead_of_squeezing_into_a_sliver(self):
        """UI-08: a 1274px audit detail was compressed into a 278px cell. It is a <details> now,
        so the row keeps one line and the full text is one click away."""
        ctx, pg = self._open("/ops", width=1440)
        try:
            pg.wait_for_selector(".audit-details", timeout=10000)
            m = pg.evaluate("""() => {
              const d = document.querySelector('.audit-details');
              const s = d.querySelector('summary');
              return {width: Math.round(d.getBoundingClientRect().width),
                      open: d.open, hasPre: !!d.querySelector('pre'),
                      summaryOverflow: s.scrollWidth - s.clientWidth};
            }""")
            self.assertFalse(m["open"], "audit details start collapsed")
            self.assertTrue(m["hasPre"], "the collapsed details carry no full text")
            self.assertLessEqual(m["width"], 1500, "the details block is not constrained by the cell")
        finally:
            ctx.close()


if __name__ == "__main__":              # pragma: no cover
    unittest.main()
