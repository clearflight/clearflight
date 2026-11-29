"""The component-template surface, measured in a browser.

The design says a template is metadata: it adds fields to a component, the card shows the ones
marked "on card", and it never changes what a release runs. That is a claim about what a person
sees, so this file drives the real page instead of asserting on markup:

    * an administrator gets the navigation entry, a member does not (and the page says why)
    * the editor lists the fields in order, with the key, the type and the badges
    * the create dialog renders the template's form, and a missing required value comes back as a
      message under that field rather than a toast that names nothing
    * the card shows at most four values plus "+N", and a required field left empty is a hint
    * the list view carries the template name and can be filtered by it
    * the whole thing still fits a phone

One server, one database, one browser. The templates and components are created through the API
(driving the field editor with a mouse would make the assertions depend on the editor's own
markup); everything after that is read off the rendered page, and the one write the test performs
through the UI is read back from the API so "it looked saved" is not the evidence.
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
name: tpl-wf
trigger: auto
stages:
  - name: build
    display: Build
    steps:
      - name: echo
        module: debug
        args: {msg: hello}
"""


def _opt(value, label):
    return {"value": value, "label": label}


def _f(key, label, kind, **rest):
    return {"key": key, "label": label, "type": kind, **rest}


# Five fields: four carry a value and are marked on-card, one is required and not on the card — so
# "every field on the card" and "every field of the template" cannot be confused by an accident.
MICROSERVICE = [
    _f("runtime", "Runtime", "select", show_on_card=True, required=True,
       options=[_opt("jdk21", "JDK 21"), _opt("jdk17", "JDK 17")]),
    _f("replicas", "Replicas", "number", show_on_card=True, min=1, max=20),
    _f("zone", "Zone", "multiselect", show_on_card=True,
       options=[_opt("cn-north", "North"), _opt("cn-east", "East")]),
    _f("oncall", "On-call team", "text", required=True),
    _f("public", "Public", "checkbox", show_on_card=True),
]

# Six on-card fields plus one required field that is not on the card: four chips, "+2" and a
# "1 required empty" hint is the worst case the card has to survive. The required flag is turned on
# *after* the component exists — that is the only way to reach this state, because a required field
# blocks the save that creates the component in the first place.
WIDE = [_f(f"slot{i}", f"Slot {i}", "text", show_on_card=True) for i in range(1, 7)]
WIDE.append(_f("must", "Must fill", "text"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(
    HAS_PLAYWRIGHT,
    "playwright is required (pip install playwright && playwright install chromium)")
class TestComponentTemplatesUI(unittest.TestCase):
    proc = None
    port = 0
    browser = None
    pw = None
    tmpdir = ""
    session = ""
    dev_session = ""
    tpl_id = ""
    wide_id = ""

    # ---------------------------------------------------------------- fixture

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmpdir = tempfile.mkdtemp(prefix="af-ui-tpl-")
        wf_dir = os.path.join(cls.tmpdir, "workflows")
        os.makedirs(wf_dir, exist_ok=True)
        Path(wf_dir, "tpl-wf.yml").write_text(WORKFLOW, encoding="utf-8")

        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uitpl"),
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

        # First registrant = system administrator of the default application; the second one is a
        # member, which is the account the "no entry" assertions need.
        cls.jar, cls.opener, cls.session = cls._register("tpl-admin", "Template admin")
        _, _, cls.dev_session = cls._register("tpl-dev", "Template dev")

        cls.tpl = cls._post("/api/v1/component-templates", {
            "name": "microservice", "display": "Microservice",
            "description": "Standard fields for a service",
            "fields": MICROSERVICE})
        if not cls.tpl.get("id"):
            raise RuntimeError(f"could not create the template fixture: {cls.tpl}")
        cls.tpl_id = cls.tpl["id"]

        wide = cls._post("/api/v1/component-templates", {
            "name": "wide-card", "display": "Wide card", "fields": WIDE})
        if not wide.get("id"):
            raise RuntimeError(f"could not create the wide template: {wide}")
        cls.wide_id = wide["id"]

        for name, display, tpl, custom in (
            ("svc-one", "Payments", "microservice",
             {"runtime": "jdk21", "replicas": 4, "zone": ["cn-north", "cn-east"],
              "oncall": "platform", "public": True}),
            ("svc-two", "Wide one", "wide-card",
             {f"slot{i}": f"value {i}" for i in range(1, 7)}),
        ):
            made = cls._post("/api/v1/components", {
                "name": name, "display": display, "pipelines": [{"name": "tpl-wf"}],
                "template": tpl, "custom": custom})
            if not made.get("name"):
                raise RuntimeError(f"could not create the component fixture {name}: {made}")

        # Make "Must fill" required after the fact: svc-two now carries an empty required value,
        # which is exactly the state a template change leaves behind in real use.
        wide_fields = [dict(f) for f in WIDE]
        wide_fields[-1]["required"] = True
        done = cls._put(f"/api/v1/component-templates/{cls.wide_id}", {"fields": wide_fields})
        if not done.get("id"):
            raise RuntimeError(f"could not make a field required: {done}")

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
                                     method="POST", headers={"Content-Type": "application/json"})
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
    def _delete(cls, path: str) -> int:
        csrf = next((c.value for c in cls.jar if c.name == "clearflight_csrf"), "")
        req = urllib.request.Request(cls._base() + path, method="DELETE",
                                     headers={"X-ClearFlight-CSRF": csrf})
        try:
            with cls.opener.open(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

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

    # ---------------------------------------------------------------- who sees it

    def test_only_an_administrator_gets_the_entry(self):
        """A template decides which fields this application's components have, so it sits on the
        same permission line as editing a component. The entry is hidden by isAdmin(); the verdict
        is the server's — this test only proves the entry and the message reach the right people."""
        ctx, pg = self._open("/components")
        try:
            pg.wait_for_selector(".comp-card", timeout=20000)
            self.assertEqual(pg.locator('[data-nav="component-templates"]').count(), 1,
                             "the administrator has no entry in the navigation")
        finally:
            ctx.close()

        ctx, pg = self._open("/components", developer=True)
        try:
            pg.wait_for_selector(".comp-card", timeout=20000)
            self.assertEqual(pg.locator('[data-nav="component-templates"]').count(), 0,
                             "a member was offered the administrator-only entry")
        finally:
            ctx.close()

    def test_a_member_who_types_the_url_is_told_why_it_is_empty(self):
        """Hidden navigation is not access control: the page has to say what it is instead of
        rendering an empty editor that reads as broken."""
        ctx, pg = self._open("/component-templates", developer=True)
        try:
            body = pg.inner_text(".app__main")
            self.assertIn("仅管理员可见", body)
            self.assertEqual(pg.locator(".tpl-editor").count(), 0,
                             "a member got the template editor")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the editor

    def test_the_editor_lists_the_fields_in_order_with_their_badges(self):
        ctx, pg = self._open("/component-templates")
        try:
            pg.wait_for_selector(".tpl-field", timeout=20000)
            self.assertEqual(pg.locator(".tpl-field").count(), 5,
                             "the editor did not render one card per field")
            labels = pg.eval_on_selector_all(
                ".tpl-field .tpl-field__title", "els => els.map(e => e.textContent.trim())")
            self.assertEqual(labels, ["Runtime", "Replicas", "Zone", "On-call team", "Public"])

            head = pg.inner_text(".tpl-field >> nth=0")
            self.assertIn("runtime", head, "the key is not shown next to the label")
            self.assertIn("必填", head, "the required badge is missing")
            self.assertIn("上卡片", head, "the on-card badge is missing")
            self.assertIn("1 / 5", head, "the position counter is missing")

            # the list on the left answers "is anything using it" without opening the template
            pane = pg.inner_text(".tpl-list-pane")
            self.assertIn("Microservice", pane)
            self.assertIn("5 个字段", pane)
            self.assertIn("1 个组件", pane)
        finally:
            ctx.close()

    def test_the_preview_is_a_real_form_and_saves_nothing(self):
        ctx, pg = self._open("/component-templates")
        try:
            pg.wait_for_selector(".tpl-editor", timeout=20000)
            pg.click(".seg__item:has-text('预览')")
            pg.wait_for_selector(".tpl-preview .schema-form", timeout=10000)
            self.assertEqual(pg.locator(".tpl-preview .schema-form label.field").count(), 5,
                             "the preview does not render one row per field")
            self.assertEqual(pg.locator(".tpl-preview .schema-form .schema-form__pick").count(), 2,
                             "the multiselect lost its options")
            # read-only: a preview you can type into is a form that lies about what it saves
            self.assertTrue(pg.locator(".tpl-preview .schema-form .input").first.is_disabled(),
                            "the preview inputs are editable")
            self.assertIn("此处不会保存任何内容", pg.inner_text(".tpl-editor"))
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the component dialog

    def test_the_create_dialog_renders_the_template_and_marks_the_missing_required_field(self):
        ctx, pg = self._open("/components")
        try:
            pg.wait_for_selector(".comp-card", timeout=20000)
            pg.click("button:has-text('新建组件')")
            pg.wait_for_selector(".modal", timeout=15000)
            # no template = no custom form; the fields only appear once one is picked
            self.assertEqual(pg.locator(".modal .schema-form").count(), 0,
                             "a template-less component already shows a custom form")
            pg.select_option(".modal .field:has-text('组件模板') select", self.tpl_id)
            pg.wait_for_selector(".modal .schema-form", timeout=10000)
            self.assertEqual(pg.locator(".modal .schema-form label.field").count(), 5,
                             "the dialog does not render one control per field")

            pg.fill(".modal input.input >> nth=0", "svc-three")
            pg.click(".modal__foot button:has-text('创建')")

            # 422 → the message lands under the field, the dialog stays open with the typing intact
            pg.wait_for_selector(".modal .schema-form .field__error:not(:empty)", timeout=10000)
            under = pg.inner_text(
                ".modal .schema-form label.field:has-text('Runtime') .field__error")
            self.assertTrue(under.strip(), "the required-field error did not land under Runtime")
            self.assertEqual(pg.locator(".modal").count(), 1,
                             "the dialog closed on a validation error")
            self.assertEqual(pg.input_value(".modal input.input >> nth=0"), "svc-three",
                             "the dialog lost the typed name")

            # fill the two required fields through their own controls, then create for real
            pg.select_option(".modal .schema-form label.field:has-text('Runtime') select", "jdk17")
            pg.fill(".modal .schema-form label.field:has-text('On-call team') input", "sre")
            pg.click(".modal__foot button:has-text('创建')")
            pg.wait_for_function("() => !document.querySelector('.modal')", timeout=15000)
            pg.wait_for_selector('[data-key="svc-three"]', timeout=15000)

            chips = pg.inner_text('[data-key="svc-three"] .comp-card__custom')
            self.assertIn("JDK 17", chips,
                          "the card shows the stored option value instead of its label")

            # and it is really stored: the dialog said "created", the server is the evidence
            saved = self._get("/api/v1/components/svc-three")
            self.assertEqual(saved["custom"].get("runtime"), "jdk17")
            self.assertEqual(saved["custom"].get("oncall"), "sre")
            self.assertEqual(saved["template"]["name"], "microservice")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the card

    def test_the_card_shows_four_values_then_a_count(self):
        ctx, pg = self._open("/components")
        try:
            pg.wait_for_selector("[data-key='svc-two']", timeout=20000)
            block = pg.locator("[data-key='svc-two'] .comp-card__custom")
            text = block.inner_text()
            self.assertEqual(block.locator(".chip").count(), 6,
                             f"expected four value chips, a +N chip and one hint: {text!r}")
            self.assertIn("value 1", text)
            self.assertNotIn("value 5", text, "more than four values were printed on the card")
            self.assertIn("+2", text, "the overflow count is missing")
            self.assertIn("1 项必填未填", text, "a required field left empty is not called out")

            # the values behind +N are still reachable: the chip carries them as a tooltip
            self.assertIn("Slot 5", block.locator(".chip:has-text('+2')").get_attribute("title"))
        finally:
            ctx.close()

    def test_an_empty_field_is_left_off_the_card(self):
        """svc-one has five fields, four of them on-card, all four with a value. An optional field
        left blank must not print an empty chip, and option values must read as their labels."""
        ctx, pg = self._open("/components")
        try:
            pg.wait_for_selector("[data-key='svc-one']", timeout=20000)
            block = pg.locator("[data-key='svc-one'] .comp-card__custom")
            text = block.inner_text()
            self.assertEqual(block.locator(".chip").count(), 4, f"unexpected chips: {text!r}")
            self.assertIn("North, East", text,
                          "multiselect shows the stored values instead of their labels")
            self.assertIn("是", text, "the checkbox does not read as 是")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the list view

    def test_the_list_view_names_the_template_and_filters_by_it(self):
        ctx, pg = self._open("/components")
        try:
            pg.wait_for_selector(".comp-card", timeout=20000)
            pg.click(".seg__item:has-text('列表')")
            pg.wait_for_selector(".comp-row", timeout=10000)
            # another test creates a component, so count against the page rather than a constant
            before = pg.locator(".comp-row").count()
            self.assertGreaterEqual(before, 2, "expected the fixture components in the list")
            self.assertIn("Microservice", pg.inner_text(".comp-row >> nth=0"),
                          "the row does not name the template")

            pg.select_option("select[aria-label='按模板筛选']", self.wide_id)
            pg.wait_for_timeout(400)
            names = pg.eval_on_selector_all(
                ".comp-row .comp-row__name", "els => els.map(e => e.textContent.trim())")
            self.assertEqual(names, ["svc-two"], "the template filter did not narrow the list")

            pg.select_option("select[aria-label='按模板筛选']", "")
            pg.wait_for_timeout(400)
            self.assertEqual(pg.locator(".comp-row").count(), before,
                             "clearing the filter lost rows")
        finally:
            ctx.close()

    # ---------------------------------------------------------------- the phone

    def test_the_template_page_fits_a_phone(self):
        """390px is the width this gets triaged on. The editor is a two-column layout that has to
        fold, and a field card carries five badges in a single row."""
        for locale in ("zh-CN", "en"):
            ctx, pg = self._open("/component-templates", width=390, locale=locale)
            try:
                pg.wait_for_selector(".tpl-field", timeout=20000)
                over = pg.evaluate("() => document.documentElement.scrollWidth - innerWidth")
                self.assertLessEqual(over, 0, f"{locale}: the page scrolls sideways by {over}px")
                leak = pg.evaluate(
                    "() => { const c = document.querySelector('.tpl-field');"
                    " return c.scrollWidth - c.clientWidth; }")
                self.assertLessEqual(leak, 1,
                                     f"{locale}: a field card overflows its box by {leak}px")
            finally:
                ctx.close()

    # ---------------------------------------------------------------- YAML in and out

    def test_a_template_downloads_as_yaml(self):
        """The editor is precise but long; the file is how a sheet gets copied to another
        application. The download is asserted, not the toast: what matters is the bytes."""
        ctx, pg = self._open("/component-templates")
        try:
            pg.wait_for_selector(".tpl-field", timeout=20000)
            with pg.expect_download(timeout=20000) as waiting:
                pg.click("button:has-text('导出 YAML')")
            download = waiting.value
            self.assertTrue(download.suggested_filename.endswith(".yml"),
                            download.suggested_filename)
            text = Path(download.path()).read_text(encoding="utf-8")
            self.assertIn("name: microservice", text)
            self.assertIn("key: runtime", text)
        finally:
            ctx.close()

    def test_import_creates_a_template_and_offers_to_replace_the_owner(self):
        suffix = uuid.uuid4().hex[:6]
        name = f"imported-{suffix}"
        yaml_text = (f"name: {name}\n"
                     "display: Imported sheet\n"
                     "fields:\n"
                     "  - key: runtime\n"
                     "    label: Runtime\n"
                     "    type: text\n")
        ctx, pg = self._open("/component-templates")
        made = ""
        try:
            pg.wait_for_selector(".page-head", timeout=20000)
            pg.click("button:has-text('导入 YAML')")
            pg.wait_for_selector(".modal textarea", timeout=10000)
            pg.fill(".modal textarea", yaml_text)
            pg.click(".modal__foot button:has-text('导入')")
            pg.wait_for_selector(f".tpl-list__item:has-text('{name}')", timeout=20000)

            created = [x for x in self._get("/api/v1/component-templates") if x["name"] == name]
            self.assertTrue(created, "the import did not reach the server")
            made = created[0]["id"]
            self.assertEqual(len(created[0]["fields"]), 1)
            self.assertEqual(pg.locator(".modal-backdrop").count(), 0,
                             "the dialog stayed open after a successful import")

            # A second document for the same name cannot silently win: the dialog names the
            # template that owns it and asks before overwriting.
            pg.click("button:has-text('导入 YAML')")
            pg.wait_for_selector(".modal textarea", timeout=10000)
            pg.fill(".modal textarea", yaml_text.replace("key: runtime", "key: owner"))
            pg.click(".modal__foot button:has-text('导入')")
            pg.wait_for_selector(".modal .alert--warn", timeout=20000)
            alert = pg.inner_text(".modal .alert--warn")
            self.assertIn(name, alert)
            pg.click(".modal .alert__actions button:has-text('替换它')")
            pg.wait_for_selector(".modal-backdrop", state="detached", timeout=20000)

            replaced = [x for x in self._get("/api/v1/component-templates") if x["name"] == name]
            self.assertEqual([f["key"] for f in replaced[0]["fields"]], ["owner"],
                             "replacing did not take the file's fields")
        finally:
            ctx.close()
            # Leave the fixture list as it was: the editor opens the first template by name, and a
            # leftover `imported-…` would silently become the one the other cases read.
            if made:
                self._delete(f"/api/v1/component-templates/{made}")

    def test_import_that_would_drop_a_value_asks_before_doing_it(self):
        """An import is a schema edit, not a file copy: dropping a field a component has filled in
        is the same 409 the editor gets, so the dialog has to ask the same second question."""
        suffix = uuid.uuid4().hex[:6]
        name = f"loss-{suffix}"
        comp = f"loss-comp-{suffix}"
        tpl = self._post("/api/v1/component-templates", {
            "name": name,
            "fields": [{"key": "runtime", "label": "Runtime", "type": "text"},
                       {"key": "owner", "label": "Owner", "type": "text"}]})
        self.assertTrue(tpl.get("id"), tpl)
        made = self._post("/api/v1/components", {
            "name": comp, "pipelines": [{"name": "tpl-wf"}], "template": name,
            "custom": {"runtime": "jdk21", "owner": "platform"}})
        self.assertTrue(made.get("name"), made)

        yaml_text = (f"name: {name}\n"
                     "fields:\n"
                     "  - key: runtime\n"
                     "    label: Runtime\n"
                     "    type: text\n")
        ctx, pg = self._open("/component-templates")
        try:
            pg.wait_for_selector(".page-head", timeout=20000)
            pg.click("button:has-text('导入 YAML')")
            pg.wait_for_selector(".modal textarea", timeout=10000)
            pg.fill(".modal textarea", yaml_text)
            pg.click(".modal__foot button:has-text('导入')")
            pg.wait_for_selector(".modal .alert--warn", timeout=20000)
            pg.click(".modal .alert__actions button:has-text('替换它')")

            # The loss is named before anything is written -- with the component that would lose it
            confirm = pg.locator(".modal-backdrop").last
            confirm.locator(".modal__title").filter(has_text="丢失数据").wait_for(timeout=20000)
            self.assertIn(comp, confirm.inner_text())
            unchanged = [x for x in self._get("/api/v1/component-templates") if x["name"] == name]
            self.assertEqual(len(unchanged[0]["fields"]), 2,
                             "the fields were replaced before the confirmation")

            confirm.locator("button:has-text('仍然应用')").click()
            pg.wait_for_function(
                "() => document.querySelectorAll('.modal-backdrop').length === 0", timeout=20000)
            after = [x for x in self._get("/api/v1/component-templates") if x["name"] == name]
            self.assertEqual([f["key"] for f in after[0]["fields"]], ["runtime"])
            still = self._get(f"/api/v1/components/{comp}")
            self.assertEqual(still["custom"]["owner"], "platform",
                             "the removed field's value was deleted with the field")
        finally:
            ctx.close()
            self._delete(f"/api/v1/components/{comp}")
            if tpl.get("id"):
                self._delete(f"/api/v1/component-templates/{tpl['id']}")


if __name__ == "__main__":
    unittest.main()
