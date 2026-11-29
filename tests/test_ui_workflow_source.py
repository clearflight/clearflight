"""Browser test for the workflow-source dialog (2.20.0).

Two things are being locked down here, both from the same field report:

1. **The SCM credential must be a picker.** It was a free text input, so people pasted a
   GitHub token into it (the server then looked for a credential *named* `ghp_...` and
   answered "Credential not found"). The dialog now lists the current application's `scm`
   credentials; this test creates one and expects to find it as an option.
2. **"Save and sync" must not report success when the clone failed, and must not give up
   after 20 seconds.** The route answers 200 with `workflow_sync_error` filled in, which the
   old handler ignored -- it closed the dialog and toasted "saved and synced" for a
   repository that never arrived.

A local git repository is used as the remote, so no network is needed and the sync is fast
enough to assert on its result.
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

ROOT = Path(__file__).resolve().parents[1]

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:                       # pragma: no cover - browser layer only
    HAS_PLAYWRIGHT = False

WORKFLOW = """
name: ui-scm-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""

APP_ID = "123456789012347"
APP_NAME = "UI SCM App"
CRED = "scm-ui-test"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@unittest.skipUnless(HAS_PLAYWRIGHT,
                     "playwright is required (pip install playwright && playwright install chromium)")
class TestWorkflowSource(unittest.TestCase):
    proc = None
    port = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cf-uiscm-"))
        for sub in ("wf", "components", "data", "logs"):
            (cls.tmp / sub).mkdir()

        # The "remote": a local repository whose workflows live in pipelines/
        repo = cls.tmp / "repo"
        (repo / "pipelines").mkdir(parents=True)
        (repo / "pipelines" / "ui-scm-wf.yml").write_text(WORKFLOW, encoding="utf-8")
        _git(repo, "init", "-b", "main")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=test", "-c", "user.email=test@example.com",
             "commit", "-m", "init")
        cls.repo = repo

        cls.port = _free_port()
        cls.log_path = cls.tmp / "server.log"
        cls.log = open(cls.log_path, "w", encoding="utf-8", errors="replace")
        env = {**os.environ,
               "CLEARFLIGHT_DB_URL": create_database("cf_uiscm"),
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

        made = cls._post("/api/v1/applications", {"id": APP_ID, "name": APP_NAME})
        assert made.get("id"), f"could not create the application: {made}"
        made = cls._post("/api/v1/credentials",
                         {"name": CRED, "type": "scm",
                          "inputs": {"username": "git", "password": "token"}},
                         app_id=APP_ID)
        assert made.get("name") == CRED, f"could not create the scm credential: {made}"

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
                raise RuntimeError("server exited:\n" +
                                   cls.log_path.read_text(encoding="utf-8")[-2000:])
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready within 40 seconds")

    @classmethod
    def _get(cls, path: str, app_id: str = ""):
        req = urllib.request.Request(cls._base() + path,
                                     headers={"X-Application-ID": app_id or "default"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    @classmethod
    def _post(cls, path: str, payload: dict, app_id: str = ""):
        req = urllib.request.Request(
            cls._base() + path, method="POST",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "X-Application-ID": app_id or "default"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:              # pragma: no cover
            return {"_status": e.code, "_body": e.read().decode()[:400]}

    def _page(self):
        pg = self.browser.new_page(viewport={"width": 1440, "height": 950}, locale="zh-CN")
        errs = []
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errs.append(f"console: {m.text}") if m.type == "error" else None)
        pg.goto(self._base() + "/#/applications", wait_until="domcontentloaded")
        pg.wait_for_selector(f".card:has-text('{APP_NAME}')", timeout=15000)
        return pg, errs

    def _open_dialog(self, pg):
        # "Workflow source" moved into the card's "⋯" menu (one primary action per card).
        card = pg.locator(".card", has_text=APP_NAME)
        card.locator(".menu-wrap .btn").click()
        card.locator(".menu__item", has_text="workflow 来源").click()
        pg.wait_for_selector(".modal select.input", timeout=10000)

    # ------------------------------------------------------------------ cases

    def test_credential_is_a_picker_with_this_apps_scm_credentials(self):
        pg, errs = self._page()
        try:
            self._open_dialog(pg)
            options = pg.locator(".modal select.input option").all_inner_texts()
            self.assertIn(CRED, options,
                          f"the scm credential is missing from the picker: {options}")
            # The empty option has to be there: a public repository must not require a choice
            self.assertEqual(options[0], "不使用（公开仓库）")
            self.assertEqual(errs, [], "opening the dialog raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_registering_with_a_token_binds_an_scm_credential(self):
        """The register form used to ask for a credential *name*, which can never resolve for
        an application that does not exist yet. It now takes the token itself (2.21.0)."""
        app_id = "123456789012348"
        pg, errs = self._page()
        try:
            # The top bar's "⋯" menu carries the same entry but is collapsed at this width
            pg.click("button:has-text('注册应用'):visible")
            pg.wait_for_selector(".modal input.input", timeout=10000)
            boxes = ".modal input.input"
            pg.fill(f"{boxes} >> nth=0", app_id)            # id
            pg.fill(f"{boxes} >> nth=1", "UI Token App")    # name
            pg.fill(f"{boxes} >> nth=3", str(self.repo))    # repository
            pg.fill(f"{boxes} >> nth=5", "pipelines")       # subdirectory
            # password boxes: 0 = application access secret, 1 = the SCM token
            pg.fill(".modal input[type=password] >> nth=1",
                    "ghp_UITOKENISNOTREAL000000000000000000")
            self.assertTrue(pg.locator(".modal :text('SCM 访问令牌（可选）')").count(),
                            "the dialog still asks for a credential name")
            pg.click(".modal .modal__foot button.btn--primary")

            # Success opens the one-time client_secret dialog; dismiss it before reading the API
            pg.wait_for_selector(".modal button:has-text('我已保存')", timeout=60000)
            pg.click(".modal .modal__foot button.btn--primary")
            pg.wait_for_selector(".modal", state="detached", timeout=20000)

            app = self._get(f"/api/v1/applications/{app_id}")
            self.assertEqual(app.get("workflow_source"), "git", app)
            self.assertEqual(app.get("workflow_sync_error"), "", app)
            self.assertTrue(app.get("workflow_rev"), f"the first sync did not run: {app}")
            name = app.get("scm_credential") or ""
            self.assertTrue(name.startswith("scm-"), f"the token was not bound: {app}")

            page = self._get("/api/v1/credentials?type=scm&limit=100", app_id=app_id)
            names = [c["name"] for c in page.get("items", [])]
            self.assertIn(name, names, f"the credential was not created: {page}")
            cred = next(c for c in page["items"] if c["name"] == name)
            self.assertEqual(cred["inputs"].get("username"), "git", cred)
            self.assertNotEqual(cred["inputs"].get("password"), "ghp_UITOKENISNOTREAL000000000000000000",
                                "the token must never be echoed back")
            self.assertEqual(errs, [], "registration raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_save_and_sync_reports_the_real_sync_result(self):
        pg, errs = self._page()
        try:
            self._open_dialog(pg)
            # Address the boxes by name: `nth=` follows render order, and a dialog that re-renders
            # under load can hand the same index to a different node mid-fill.
            pg.fill(".modal input[name=workflow_repo]", str(self.repo))
            pg.fill(".modal input[name=workflow_branch]", "main")
            pg.fill(".modal input[name=workflow_subdir]", "pipelines")
            pg.select_option(".modal select.input", CRED)
            pg.click(".modal .modal__foot button.btn--primary")
            # Either the dialog closes (sync ok) or it stays with git's message; waiting for
            # "detached" alone would hide the reason behind a 90s timeout.
            pg.wait_for_function(
                "() => { const m = document.querySelector('.modal');"
                " const e = document.querySelector('.modal .field__error');"
                " return !m || (!!e && e.textContent.trim().length > 0); }", timeout=90000)
            # assertEqual's message is evaluated eagerly -- reading the (absent) error box
            # there turns a passing case into a 30s inner_text timeout
            if pg.locator(".modal").count():
                # The dialog stays open with git's message, but "repository does not exist"
                # says nothing about *which* address was sent: read the row back so a failure
                # names the stored repo / subdir instead of only git's verdict.
                saved = self._get(f"/api/v1/applications/{APP_ID}")
                self.fail("sync failed: " + pg.inner_text(".modal .field__error") +
                          f"\nstored repo={saved.get('workflow_repo')!r}"
                          f" subdir={saved.get('workflow_subdir')!r}"
                          f" branch={saved.get('workflow_branch')!r}")

            app = self._get(f"/api/v1/applications/{APP_ID}")
            self.assertEqual(app.get("workflow_source"), "git", app)
            self.assertEqual(app.get("scm_credential"), CRED, app)
            self.assertEqual(app.get("workflow_sync_error"), "", app)
            self.assertTrue(app.get("workflow_rev"), f"sync did not pin a rev: {app}")
            self.assertEqual(errs, [], "saving raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()

    def test_the_header_names_the_repository_not_a_scan_directory(self):
        """The count line used to name `settings.workflow_dirs` unconditionally.

        That is the process-wide directory (the bundled `examples/`), so an application whose
        workflows come from a git checkout was told it had "N workflows · scanned directories:
        .../examples" -- a directory holding none of them. On a repository-backed application
        the line has to name the repository and the pinned commit instead.
        """
        made = self._post(f"/api/v1/applications/{APP_ID}/workflow-repo",
                          {"repo": str(self.repo), "branch": "main", "subdir": "pipelines"},
                          app_id=APP_ID)
        self.assertEqual(made.get("workflow_sync_error"), "", made)
        rev = (self._get(f"/api/v1/applications/{APP_ID}").get("workflow_rev") or "")[:12]
        self.assertTrue(rev, "the sync did not pin a rev")

        ctx = self.browser.new_context(viewport={"width": 1440, "height": 950}, locale="zh-CN")
        pg = ctx.new_page()
        try:
            pg.goto(self._base() + "/#/workflows", wait_until="domcontentloaded")
            pg.wait_for_selector("select.select", timeout=15000)
            pg.locator("select.select").first.select_option(value=APP_ID)
            # Switching applications re-bootstraps the page; waiting for the new sentence is
            # the only reliable signal (the old one is non-empty and would pass immediately).
            # The predicate must tolerate the element being absent: while the page re-renders
            # there is a moment with no count line at all, and `(el || {}).textContent.includes`
            # throws on it, which aborts the wait instead of polling again.
            pg.wait_for_function(
                "() => { const el = document.querySelector('.wf-count');"
                " return !!el && el.textContent.includes('仓库'); }",
                timeout=20000)
            line = pg.inner_text(".wf-count")
        finally:
            ctx.close()

        self.assertIn("仓库", line, line)
        self.assertIn(f"{self.repo}/pipelines", line, line)
        self.assertIn(rev, line, line)
        self.assertNotIn("扫描目录", line, line)

    def test_a_local_application_still_names_the_scan_directory(self):
        """The other half of the same sentence: no repository means the directory really is
        where the files come from, and the empty state must still say which one."""
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 950}, locale="zh-CN")
        pg = ctx.new_page()
        try:
            pg.goto(self._base() + "/#/workflows", wait_until="domcontentloaded")
            pg.wait_for_function(
                "() => (document.querySelector('.wf-count') || {}).textContent || ''",
                timeout=20000)
            line = pg.inner_text(".wf-count")
        finally:
            ctx.close()

        # `settings` is diagnostic and only an operator sees the paths: either sentence is
        # correct as long as it points at the local directory and never claims a repository.
        self.assertTrue(
            "扫描目录" in line or "服务器本地目录" in line, line)
        self.assertTrue(str(self.tmp / "wf") in line or "服务器本地目录" in line, line)
        self.assertNotIn("仓库", line, line)

    def test_z_failed_clone_stays_in_the_dialog_with_gits_message(self):
        """A bad credential must not be toasted as success -- the route answers 200 either way."""
        pg, errs = self._page()
        try:
            self._open_dialog(pg)
            pg.fill(".modal input[name=workflow_repo]", str(self.tmp / "missing-repo"))
            pg.fill(".modal input[name=workflow_branch]", "main")
            self.assertEqual(pg.input_value(".modal input[name=workflow_repo]"),
                             str(self.tmp / "missing-repo"), "the repo field did not take the value")
            pg.select_option(".modal select.input", "")
            pg.click(".modal .modal__foot button.btn--primary")
            # The box is always in the DOM (empty); wait for text, not for the element
            pg.wait_for_function(
                "() => { const e = document.querySelector('.modal .field__error');"
                " return !!e && e.textContent.trim().length > 0; }", timeout=90000)
            text = pg.inner_text(".modal .field__error")
            self.assertTrue(text.strip(), "the failure produced an empty error box")
            self.assertTrue(pg.locator(".modal").count(), "the dialog closed on a failed sync")
            self.assertEqual(errs, [], "the failed sync raised JS errors:\n" + "\n".join(errs))
        finally:
            pg.close()


if __name__ == "__main__":
    unittest.main()
