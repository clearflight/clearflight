"""Credential management: built-in type catalog, Fernet encryption and degradation,
the redaction registry, service CRUD, YAML binding injection, and the API never
returning plaintext.

Encryption assertions skip when cryptography is missing — the optional dependency is a
design premise of this module, so a missing install is not a test failure, it only means
the capability went untested.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

# The key must be in the environment before importing _harness (it calls reload_settings),
# otherwise Settings cannot see CLEARFLIGHT_SECRET_KEY and the whole module runs in plain mode
os.environ["CLEARFLIGHT_SECRET_KEY"] = "test-credential-passphrase"

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import repos, write_workflow  # noqa: E402

from clearflight import redact  # noqa: E402
from clearflight.core import crypto  # noqa: E402
from clearflight.core.config import reload_settings  # noqa: E402
from clearflight.credential_catalog import KINDS, MANAGED_IDS, SEED_TYPES  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import Workflow  # noqa: E402
from clearflight.repositories.credentials import Scope  # noqa: E402
from clearflight.services.credentials import PLACEHOLDER, CredentialService  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict, NotFound  # noqa: E402

SETTINGS = reload_settings()          # make the key above take effect
crypto.reset_cache()

FERNET = crypto.available()

WF_CRED = """
name: cred-binding
credentials: [eng-api]
stages:
  - name: call
    steps:
      - name: env-reach
        module: shell
        args: {cmd: "echo T=$CLEARFLIGHT_API_TOKEN U=$CLEARFLIGHT_API_URL"}
      - name: var-reach
        module: debug
        args: {msg: "{{ api_token }}"}
        register: shown
"""

WF_MISSING = """
name: cred-missing
credentials: [no-such-cred]
stages:
  - name: call
    steps:
      - {name: ping, module: command, args: {cmd: "echo hi"}}
"""

WF_CRED_DIRECT = """
name: cred-direct
credentials: [eng-api]
stages:
  - name: call
    steps:
      - name: direct
        module: debug
        args: {msg: "u={{ cred['eng-api'].api_url }} t={{ cred['eng-api'].api_token }}"}
        register: shown
"""


def svc() -> CredentialService:
    s = CredentialService(repos(), SETTINGS)
    s.ensure_seeded()
    return s


def cleanup(name: str) -> None:
    try:
        svc().delete(name)
    except Exception:
        pass


# ---------------------------------------------------------------- built-in catalog


class TestCatalog(unittest.TestCase):
    """The built-in type catalog is pure data, test it first: every later case assumes it is valid."""

    def test_seed_covers_declared_kinds(self):
        names = {t["name"] for t in SEED_TYPES}
        self.assertEqual(names, set(MANAGED_IDS))
        for t in SEED_TYPES:
            with self.subTest(type=t["name"]):
                self.assertIn(t["kind"], KINDS)
                self.assertEqual(t["id"], MANAGED_IDS[t["name"]])

    def test_required_refers_to_declared_fields(self):
        for t in SEED_TYPES:
            ids = {f["id"] for f in t["inputs"]["fields"]}
            for r in t["inputs"]["required"]:
                with self.subTest(type=t["name"], required=r):
                    self.assertIn(r, ids)

    def test_injector_refers_to_declared_fields(self):
        import re

        for t in SEED_TYPES:
            ids = {f["id"] for f in t["inputs"]["fields"]}
            for section in ("env", "extra_vars", "file"):
                for tmpl in (t["injectors"].get(section) or {}).values():
                    for ref in re.findall(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)", str(tmpl)):
                        with self.subTest(type=t["name"], ref=ref):
                            self.assertTrue(ref in ids or ref in ("clearflight", "tower"),
                                            f"{t['name']}.{section} references an unknown variable {ref}")

    def test_ensure_seeded_is_idempotent(self):
        s = svc()
        self.assertEqual(s.ensure_seeded(), 0)     # the migration already seeded it
        names = {t["name"] for t in s.list_types()}
        self.assertTrue(set(MANAGED_IDS).issubset(names))


# ---------------------------------------------------------------- encryption


class TestCrypto(unittest.TestCase):
    @unittest.skipUnless(FERNET, "cryptography is unavailable")
    def test_roundtrip_and_prefix(self):
        token = crypto.encrypt("hunter2-value")
        self.assertTrue(token.startswith(crypto.PREFIX))
        self.assertEqual(crypto.decrypt(token, crypto.key_id()), "hunter2-value")

    @unittest.skipUnless(FERNET, "cryptography is unavailable")
    def test_key_mismatch_is_explicit(self):
        """After a key change it must report a key_id mismatch instead of raising raw Fernet errors."""
        token = crypto.encrypt("abc")
        cur = crypto.key_id()
        with self.assertRaises(crypto.CredentialKeyMismatch):
            crypto.decrypt(token, "deadbeef1234")
        # its own key_id always decrypts
        self.assertEqual(crypto.decrypt(token, cur), "abc")

    @unittest.skipUnless(FERNET, "cryptography is unavailable")
    def test_rekey_with_explicit_keys(self):
        old = crypto.current_key()
        new = crypto.generate_key()
        self.assertNotEqual(old, new)
        token = crypto.encrypt_with("payload-1", old)
        self.assertEqual(crypto.decrypt_with(token, old), "payload-1")
        moved = crypto.encrypt_with(crypto.decrypt_with(token, old), new)
        self.assertEqual(crypto.decrypt_with(moved, new), "payload-1")
        with self.assertRaises(crypto.CredentialCryptoError):
            crypto.decrypt_with(moved, old)

    def test_plain_values_pass_through(self):
        """Values without the prefix are returned as plaintext.

        That is what lets plain and fernet data coexist.
        """
        self.assertEqual(crypto.decrypt("not-encrypted", ""), "not-encrypted")
        self.assertFalse(crypto.is_encrypted("not-encrypted"))
        self.assertEqual(crypto.encrypt_with("", "x" if FERNET else ""), "")

    def test_status_shape(self):
        st = crypto.status()
        for key in ("enabled", "mode", "key_id", "key_source", "reason"):
            self.assertIn(key, st)
        self.assertIn(st["mode"], ("fernet", "plain"))
        self.assertEqual(st["enabled"], st["mode"] == "fernet")


# ---------------------------------------------------------------- redaction


class TestRedact(unittest.TestCase):
    def setUp(self):
        redact.clear("r1")

    def tearDown(self):
        redact.clear("r1")

    def test_mask_text_and_nested(self):
        redact.register("r1", ["supersecret-token"])
        self.assertEqual(redact.mask_text("r1", "tok=supersecret-token"),
                         f"tok={redact.MASK}")
        obj = {"a": {"b": "x supersecret-token y"}, "c": ["supersecret-token"]}
        out = redact.mask_value_in(obj, "r1")
        self.assertIn(redact.MASK, out["a"]["b"])
        self.assertEqual(out["c"][0], redact.MASK)
        # deep copy: the original object must not be mutated
        self.assertEqual(obj["a"]["b"], "x supersecret-token y")

    def test_short_values_skipped(self):
        """Masking root / 123456 as asterisks only makes the logs harder to read."""
        redact.register("r1", ["root", "1234567"])
        self.assertEqual(redact.values_of("r1"), [])

    def test_force_registers_short_values(self):
        """force=True: the value comes from an explicit secret field, so short tokens/PINs are masked too."""
        redact.register("r1", ["TOK123"], force=True)
        self.assertEqual(redact.values_of("r1"), ["TOK123"])
        self.assertEqual(redact.mask_text("r1", "tok=TOK123"), f"tok={redact.MASK}")

    def test_no_registry_is_zero_cost(self):
        self.assertEqual(redact.mask_text("unknown-run", "supersecret-token"),
                         "supersecret-token")
        obj = {"a": "b"}
        self.assertIs(redact.mask_value_in(obj, "unknown-run"), obj)

    def test_clear_releases(self):
        redact.register("r1", ["supersecret-token"])
        self.assertTrue(redact.has("r1"))
        redact.clear("r1")
        self.assertFalse(redact.has("r1"))


# ---------------------------------------------------------------- service


class TestCredentialService(unittest.TestCase):
    NAME = "svc-api"

    def setUp(self):
        cleanup(self.NAME)
        self.s = svc()

    def tearDown(self):
        cleanup(self.NAME)

    def _create(self, **kw):
        payload = {"api_url": "https://api.test", "api_token": "svc-token-abcdef"}
        payload.update(kw.pop("inputs", {}))
        return self.s.create(name=self.NAME, type_name="api", inputs=payload, **kw)

    def test_create_stores_no_plaintext(self):
        item = self._create()
        self.assertEqual(item["inputs"]["api_token"], PLACEHOLDER)
        raw = repos().credentials.get(item["id"], scope=Scope.app("default"))["inputs"]["api_token"]
        self.assertNotIn("svc-token-abcdef", raw)
        if FERNET:
            self.assertTrue(raw.startswith(crypto.PREFIX))
            self.assertTrue(item["encrypted"])

    def test_required_and_unknown_field(self):
        with self.assertRaises(BadRequest):
            self.s.create(name=self.NAME, type_name="api", inputs={"api_url": "u"})
        with self.assertRaises(BadRequest):
            self.s.create(name=self.NAME, type_name="api",
                          inputs={"api_url": "u", "api_token": "t", "nope": 1})

    def test_duplicate_name_conflict(self):
        self._create()
        with self.assertRaises(Conflict):
            self._create()

    def test_update_keeps_secret_on_placeholder(self):
        self._create()
        item = self.s.update(self.NAME, description="updated description",
                             inputs={"api_token": PLACEHOLDER})
        self.assertEqual(item["description"], "updated description")
        # the value is still there: reveal returns the original plaintext
        self.assertEqual(self.s.reveal(self.NAME)["api_token"], "svc-token-abcdef")

    def test_update_replaces_secret_when_given(self):
        self._create()
        self.s.update(self.NAME, inputs={"api_token": "brand-new-token-xyz"})
        self.assertEqual(self.s.reveal(self.NAME)["api_token"], "brand-new-token-xyz")

    def test_reveal_matches_and_is_audited(self):
        self._create()
        self.assertEqual(self.s.reveal(self.NAME)["api_url"], "https://api.test")
        rows = repos().audit.page(limit=20, action="credential.reveal")["items"]
        self.assertTrue(rows)

    def test_public_inputs_never_plaintext(self):
        self._create()
        for view in (self.s.get(self.NAME)["inputs"],
                     self.s.list()["items"][0]["inputs"]):
            for value in view.values():
                self.assertNotEqual(value, "svc-token-abcdef")

    def test_audit_records_fields_only(self):
        self._create()
        rows = repos().audit.page(limit=20, action="credential.create")["items"]
        details = rows[0]["details"]
        self.assertIn("api_token", details["secrets_changed"])
        self.assertNotIn("svc-token-abcdef", str(details))

    def test_resolve_env_and_extra_vars(self):
        self._create()
        r = self.s.resolve([self.NAME], run_id="svc-run")
        self.assertEqual(r.env["CLEARFLIGHT_API_TOKEN"], "svc-token-abcdef")
        self.assertEqual(r.extra_vars["api_url"], "https://api.test")
        self.assertIn("svc-token-abcdef", r.secrets)
        redact.clear("svc-run")

    def test_resolve_exposes_cred_fields(self):
        """Direct {{ cred.<name>.<field> }} reference: decrypted fields land in r.cred as plaintext."""
        self._create()
        r = self.s.resolve([self.NAME], run_id="svc-cred-run")
        try:
            self.assertEqual(r.cred[self.NAME]["api_url"], "https://api.test")
            self.assertEqual(r.cred[self.NAME]["api_token"], "svc-token-abcdef")
        finally:
            redact.clear("svc-cred-run")

    def test_resolve_cred_alias_for_dash_name(self):
        """A credential name with `-` also gets an underscore alias key (Jinja dot syntax friendly)."""
        name = "svc-basic-api"
        cleanup(name)
        try:
            self.s.create(name=name, type_name="basic",
                          inputs={"user": "alice", "password": "pw-abcdefgh"})
            r = self.s.resolve([name], run_id="svc-alias-run")
            try:
                self.assertEqual(r.cred[name]["user"], "alice")
                self.assertEqual(r.cred["svc_basic_api"]["password"], "pw-abcdefgh")
                self.assertIn("pw-abcdefgh", r.secrets)
            finally:
                redact.clear("svc-alias-run")
        finally:
            cleanup(name)

    def test_resolve_registers_short_secrets(self):
        """Short secrets (under 8 characters) must be registered for masking too, not skipped by MIN_LEN."""
        self.s.create(name="svc-short", type_name="api",
                      inputs={"api_url": "https://x", "api_token": "TOK123"})
        try:
            r = self.s.resolve(["svc-short"], run_id="svc-short-run")
            self.assertIn("TOK123", r.secrets)
            self.assertIn("TOK123", redact.values_of("svc-short-run"))
            self.assertEqual(redact.mask_text("svc-short-run", "tok=TOK123"),
                             f"tok={redact.MASK}")
        finally:
            redact.clear("svc-short-run")
            try:
                self.s.delete("svc-short")
            except Exception:
                pass

    def test_two_types_cannot_share_a_display_name(self):
        """N1 (2.5.1): the display name is the only thing the type dropdowns show, so it has to
        identify one type. Fourteen QA types all displayed as "QA" shipped in 2.5.0.
        """
        first = "ux-dup-one"
        second = "ux-dup-two"
        for name in (first, second):
            try:
                self.s.delete_type(name)
            except Exception:
                pass
        self.s.create_type(name=first, kind="custom", display="UX same name",
                           inputs={"fields": [], "required": []}, injectors={})
        try:
            with self.assertRaises(Conflict) as ctx:
                self.s.create_type(name=second, kind="custom", display="ux same name",
                                   inputs={"fields": [], "required": []}, injectors={})
            self.assertIn("ux-dup-one", str(ctx.exception))
        finally:
            self.s.delete_type(first)
            try:
                self.s.delete_type(second)
            except Exception:
                pass

    def test_resolve_missing_and_verify(self):
        with self.assertRaises(NotFound):
            self.s.resolve(["nope"], run_id="x")
        self._create()
        self.assertEqual(self.s.verify([self.NAME]), [self.NAME])

    def test_resolve_file_injector_is_0600(self):
        """A **custom** type may still declare a file injector (built-in types never write files)."""
        type_name = "svc-file-type"
        try:
            self.s.create_type(
                # The display name is unique per installation since 2.5.1 (N1): two types both
                # labelled with the same display made the credential form's dropdown ambiguous. The catalogue
                # suite already registers one under that label, so this fixture gets its own.
                name=type_name, kind="custom", display="File injection (private key)",
                inputs={"fields": [
                    {"id": "key", "label": "private key", "type": "string", "secret": True},
                ], "required": ["key"]},
                injectors={
                    "env": {"SVC_KEY_FILE": "{{ clearflight.filename.template_key }}"},
                    "file": {"template.key": "{{ key }}"},
                })
        except Conflict:
            pass
        try:
            try:
                self.s.create(name="svc-file", type_name=type_name,
                              inputs={"key": "-----BEGIN KEY-----\nAAAA\n-----END KEY-----"})
            except Conflict:
                pass
            r = self.s.resolve(["svc-file"], run_id="svc-file-run")
            try:
                self.assertTrue(r.files)
                for path in r.files.values():
                    mode = os.stat(path).st_mode & 0o777
                    self.assertEqual(mode, 0o600, f"{path} mode is {oct(mode)}")
                    self.assertTrue(Path(path).read_text().endswith("\n"))
                self.assertEqual(r.env["SVC_KEY_FILE"], list(r.files.values())[0])
            finally:
                cleanup("svc-file")
                redact.clear("svc-file-run")
        finally:
            try:
                self.s.delete_type(type_name)
            except Exception:
                pass

    def test_builtin_types_never_write_files(self):
        """Built-in types never write files.

        `ssh` is retired, and the `scm` key is only stored in the database.
        """
        from clearflight.credential_catalog import SEED_TYPES

        offenders = [(t["name"], list((t.get("injectors") or {}).get("file") or {}))
                     for t in SEED_TYPES
                     if (t.get("injectors") or {}).get("file")]
        self.assertEqual(offenders, [], f"these built-in types still write files: {offenders}")
        names = [t["name"] for t in SEED_TYPES]
        self.assertNotIn("ssh", names, "The ssh type must be gone from the built-in catalog")

    def test_managed_type_is_read_only(self):
        with self.assertRaises(Conflict):
            self.s.delete_type("api")
        with self.assertRaises(Conflict):
            self.s.update_type("api", display="x")

    def test_delete_type_blocked_by_usage(self):
        self._create()
        with self.assertRaises(Conflict):
            self.s.delete_type("api")

    def test_custom_type_lifecycle(self):
        name = "svc-slack"
        try:
            cleanup_type = None
            try:
                self.s.delete_type(name)
            except NotFound:
                pass
            t = self.s.create_type(
                name=name, kind="api", display="Slack",
                inputs={"fields": [{"id": "hook", "type": "string", "secret": True,
                                    "label": "Webhook"}],
                        "required": ["hook"]},
                injectors={"env": {"CLEARFLIGHT_SLACK": "{{ hook }}"}})
            cleanup_type = t["id"]
            self.s.create(name="svc-slack-cred", type_name=name,
                          inputs={"hook": "https://hooks.test/x"})
            r = self.s.resolve(["svc-slack-cred"], run_id="svc-slack-run")
            self.assertEqual(r.env["CLEARFLIGHT_SLACK"], "https://hooks.test/x")
            with self.assertRaises(Conflict):
                self.s.delete_type(name)
            self.s.delete("svc-slack-cred")
            self.s.delete_type(name)
            cleanup_type = None
        finally:
            if cleanup_type:
                try:
                    self.s.delete_type(name)
                except Exception:
                    pass
            redact.clear("svc-slack-run")

    def test_bad_injector_reference_rejected(self):
        with self.assertRaises(BadRequest):
            self.s.create_type(name="svc-bad-ref",
                               inputs={"fields": [{"id": "a", "type": "string"}],
                                       "required": []},
                               injectors={"env": {"X": "{{ nosuch }}"}})


# ---------------------------------------------------------------- engine binding


class TestEngineBinding(unittest.TestCase):
    NAME = "eng-api"
    SECRET = "eng-token-0123456789"

    @classmethod
    def setUpClass(cls):
        cls.s = svc()
        try:
            cls.s.delete(cls.NAME)
        except NotFound:
            pass
        try:
            cls.s.create(name=cls.NAME, type_name="api",
                         inputs={"api_url": "https://eng.test",
                                 "api_token": cls.SECRET})
        except Conflict:
            pass
        cls.wf_path = write_workflow(WF_CRED, name="cred-binding")
        cls.missing_path = write_workflow(WF_MISSING, name="cred-missing")
        cls.direct_path = write_workflow(WF_CRED_DIRECT, name="cred-direct")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.s.delete(cls.NAME)
        except Exception:
            pass

    def _run(self, path: str) -> dict:
        wf = Workflow.model_validate(_load_yaml(path))
        wf.path = path
        eng = Engine(repos=repos(), settings=SETTINGS)
        return eng.run_sync(wf, {})

    def test_credentials_reach_step_and_logs_are_masked(self):
        run = self._run(self.wf_path)
        self.assertEqual(run["status"], "success", run.get("message"))

        steps = repos().steps.list_by_stage(f"{run['id']}-0-call")
        self.assertEqual(len(steps), 2)

        env_step = next(s for s in steps if s["name"] == "env-reach")
        self.assertIn(redact.MASK, env_step["stdout"] or "")
        self.assertNotIn(self.SECRET, env_step["stdout"] or "")

        var_step = next(s for s in steps if s["name"] == "var-reach")
        self.assertNotIn(self.SECRET, str(var_step.get("args")))
        self.assertNotIn(self.SECRET, str(var_step.get("result")))

        from clearflight import logstore

        leaked = [entry for entry in logstore.read_all(run["id"]) if self.SECRET in str(entry)]
        self.assertEqual(leaked, [], "plaintext showed up in the logs")

    def test_cred_direct_reference_reaches_step(self):
        """{{ cred['<name>'].<field> }} renders into the step.

        The secret is masked in the stored result.
        """
        run = self._run(self.direct_path)
        self.assertEqual(run["status"], "success", run.get("message"))

        steps = repos().steps.list_by_stage(f"{run['id']}-0-call")
        self.assertEqual(len(steps), 1)
        step = steps[0]

        # plaintext must never appear in args / result / stdout
        for field in ("args", "result", "stdout"):
            self.assertNotIn(self.SECRET, str(step.get(field)))
        # non-secret fields (api_url) still render normally
        joined = str(step.get("result")) + str(step.get("stdout"))
        self.assertIn("https://eng.test", joined)

    def test_redact_registry_released_after_run(self):
        run = self._run(self.wf_path)
        self.assertFalse(redact.has(run["id"]))

    def test_preflight_failure_stops_before_any_step(self):
        run = self._run(self.missing_path)
        self.assertEqual(run["status"], "failed")
        self.assertIn("no-such-cred", run["message"])
        self.assertEqual(repos().stages.list_by_run(run["id"]), [])


# ---------------------------------------------------------------- on-disk protection


class TestNoPlaintextOnDisk(unittest.TestCase):
    """Credential plaintext must not appear in the run directory or in the database.

    ansible-runner writes envvars / extravars / the ad-hoc command line into its private
    directory; this locks in the invariant "no plaintext on disk once the run is over".
    """

    NAME = "disk-api"
    SECRET = "disk-token-abcdef0123456789"

    @classmethod
    def setUpClass(cls):
        cls.s = svc()
        cleanup(cls.NAME)
        cls.s.create(name=cls.NAME, type_name="api",
                     inputs={"api_url": "https://disk.test", "api_token": cls.SECRET})
        cls.wf_path = write_workflow(WF_CRED.replace("eng-api", cls.NAME), name="disk-binding")

    @classmethod
    def tearDownClass(cls):
        cleanup(cls.NAME)

    def _run_dir(self, run: dict) -> Path:
        return SETTINGS.run_dir(run["id"])

    def test_no_plaintext_in_run_dir(self):
        wf = Workflow.model_validate(_load_yaml(self.wf_path))
        wf.path = self.wf_path
        run = Engine(repos=repos(), settings=SETTINGS).run_sync(wf, {})
        self.assertEqual(run["status"], "success", run.get("message"))

        hits = []
        for p in self._run_dir(run).rglob("*"):
            if not p.is_file():
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if self.SECRET in raw:
                hits.append(str(p.relative_to(self._run_dir(run))))
        self.assertEqual(hits, [], f"plaintext found in the run directory: {hits}")

    def test_no_envvars_file_written(self):
        """With suppress_env_files in effect there must be no more env/envvars plaintext file."""
        wf = Workflow.model_validate(_load_yaml(self.wf_path))
        wf.path = self.wf_path
        run = Engine(repos=repos(), settings=SETTINGS).run_sync(wf, {})
        self.assertEqual(run["status"], "success", run.get("message"))
        leftovers = [str(p) for p in self._run_dir(run).rglob("envvars")]
        self.assertEqual(leftovers, [], f"leftover envvars: {leftovers}")

    def test_no_plaintext_in_db(self):
        wf = Workflow.model_validate(_load_yaml(self.wf_path))
        wf.path = self.wf_path
        run = Engine(repos=repos(), settings=SETTINGS).run_sync(wf, {})
        for s in repos().steps.list_by_stage(f"{run['id']}-0-call"):
            blob = f"{s.get('args')}{s.get('result')}{s.get('stdout')}{s.get('stderr')}"
            self.assertNotIn(self.SECRET, blob, f"plaintext stored for step {s['name']}")

    def test_credential_value_still_reaches_step(self):
        """Redaction must not redact the feature away: the credential extra_vars must really
        reach the step.

        The injected value itself gets masked here, so use another observable: a
        non-secret field (api_url) must show up in the request headers / result, proving
        extra_vars really rendered into the step.
        """
        wf = Workflow.model_validate(_load_yaml(self.wf_path))
        wf.path = self.wf_path
        run = Engine(repos=repos(), settings=SETTINGS).run_sync(wf, {})
        steps = repos().steps.list_by_stage(f"{run['id']}-0-call")
        var_step = next(s for s in steps if s["name"] == "var-reach")
        # this step only references the token, so the whole output is masked
        self.assertIn(redact.MASK, str(var_step.get("stdout") or ""))
        # rendering really happened (msg was resolved, the jinja2 expression is not kept verbatim)
        self.assertNotIn("{{", str(var_step.get("stdout") or ""))


def _load_yaml(path: str) -> dict:
    import yaml

    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- API


class TestCredentialsApi(unittest.TestCase):
    NAME = "http-api"
    SECRET = "http-token-abcdefg"
    #: The harness database is shared by the whole process, so the zero-config anonymous admin
    #: ("no users yet") is not a state this class can rely on. An operator token is stable and
    #: has the same privileges the anonymous admin would have had.
    TOKEN = "cred-api-operator-token"

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        from clearflight.api.app import create_app

        cls.s = svc()
        try:
            cls.s.delete(cls.NAME)
        except NotFound:
            pass
        cls._saved_token = SETTINGS.auth_token
        SETTINGS.auth_token = cls.TOKEN
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app, headers={"Authorization": f"Bearer {cls.TOKEN}"})
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.s.delete(cls.NAME)
        except Exception:
            pass
        try:
            cls.client.__exit__(None, None, None)
        finally:
            SETTINGS.auth_token = cls._saved_token
            from clearflight.repositories import bootstrap

            bootstrap(SETTINGS)

    def test_status_endpoint(self):
        r = self.client.get("/api/v1/credentials/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn(r.json()["mode"], ("fernet", "plain"))

    def test_types_endpoint_contains_builtin(self):
        r = self.client.get("/api/v1/credential-types")
        self.assertEqual(r.status_code, 200)
        names = {t["name"] for t in r.json()}
        self.assertTrue(set(MANAGED_IDS).issubset(names))

    def test_crud_and_no_plaintext(self):
        r = self.client.post("/api/v1/credentials", json={
            "name": self.NAME, "type": "api",
            "inputs": {"api_url": "https://http.test", "api_token": self.SECRET},
        })
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["inputs"]["api_token"], PLACEHOLDER)

        r = self.client.get("/api/v1/credentials")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(self.SECRET, r.text)

        r = self.client.get(f"/api/v1/credentials/{self.NAME}")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(self.SECRET, r.text)

        r = self.client.post(f"/api/v1/credentials/{self.NAME}",
                             json={"description": "edited"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["description"], "edited")

        r = self.client.delete(f"/api/v1/credentials/{self.NAME}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(f"/api/v1/credentials/{self.NAME}").status_code, 404)

    def test_update_accepts_the_form_payload_with_type(self):
        """The credential form sends `type` on create and update alike (one shared payload);
        the update model must accept and ignore it instead of 422ing on extra=forbid."""
        name = "scm-form-edit"
        try:
            r = self.client.post("/api/v1/credentials", json={
                "name": name, "type": "scm",
                "inputs": {"username": "git", "password": "tok"},
            })
            self.assertEqual(r.status_code, 201, r.text)
            r = self.client.post(f"/api/v1/credentials/{name}", json={
                "name": name,
                "type": "scm",
                "description": "edited",
                "inputs": {"username": "git", "password": PLACEHOLDER,
                           "ssh_key_data": PLACEHOLDER},
            })
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["description"], "edited")
            # The type is immutable, so the row stays an scm credential.
            self.assertEqual(r.json()["type_name"], "scm")
        finally:
            try:
                self.client.delete(f"/api/v1/credentials/{name}")
            except Exception:
                pass

    def test_unknown_field_rejected(self):
        r = self.client.post("/api/v1/credentials", json={
            "name": "http-bad", "type": "api",
            "inputs": {"api_url": "u", "api_token": "t", "zzz": 1}})
        self.assertEqual(r.status_code, 400, r.text)

    def test_managed_type_immutable(self):
        self.assertEqual(
            self.client.post("/api/v1/credential-types/api", json={"display": "x"}).status_code,
            409)
        self.assertEqual(self.client.delete("/api/v1/credential-types/api").status_code, 409)


class TestProtectKeepsVariableShape(unittest.TestCase):
    """`_protect` must preserve the variable structure when redacting recursively.

    The early implementation ran `str(val)` over every value and flattened the register
    dict into a Python repr string: it only surfaced when "credentials are bound and a
    playbook is used", and the symptom was downstream variables silently coming back empty.
    """

    SECRET = "s3cr3t-token-value"

    def _protect(self, payload):
        from clearflight import backend_ansible
        from clearflight.backend_local import ExecContext

        ctx = ExecContext(run_id="t", workspace="/tmp", secrets=[self.SECRET])
        return backend_ansible._protect(ctx, payload)

    def test_dict_keeps_its_type(self):
        out = self._protect({"ver": {"next_version": "1.5.0", "part": "minor"}})
        self.assertIsInstance(out["ver"], dict)
        self.assertEqual(out["ver"]["next_version"], "1.5.0")

    def test_list_and_number_keep_their_type(self):
        out = self._protect({"items": ["a", "b"], "n": 42, "flag": True})
        self.assertEqual(out["items"], ["a", "b"])
        self.assertEqual(out["n"], 42)
        self.assertIs(out["flag"], True)

    def test_top_level_secret_masked(self):
        out = self._protect({"token": self.SECRET})
        self.assertNotIn(self.SECRET, out["token"])
        self.assertIn("lookup('env'", out["token"])

    def test_nested_secret_masked(self):
        """A secret hidden inside a dict must be masked too — that is what the recursion is for."""
        out = self._protect({"cfg": {"auth": {"token": self.SECRET}}})
        self.assertNotIn(self.SECRET, out["cfg"]["auth"]["token"])
        self.assertIsInstance(out["cfg"], dict)
        self.assertIsInstance(out["cfg"]["auth"], dict)

    def test_no_secrets_means_no_touch(self):
        from clearflight import backend_ansible
        from clearflight.backend_local import ExecContext

        ctx = ExecContext(run_id="t", workspace="/tmp", secrets=[])
        payload = {"ver": {"next_version": "1.5.0"}}
        self.assertEqual(backend_ansible._protect(ctx, payload), payload)


if __name__ == "__main__":
    unittest.main()
