"""Custom module (extension point) tests: discovery / metadata / execution on both backends /
routing / CLI / API.

The module directory points at a temp dir in _harness, so test cases do not interfere with each
other; CLEARFLIGHT_BACKEND=local is the default and ansible-specific cases are skipped as needed.
"""
from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

try:                                              # POSIX only: the permission check reads /etc/passwd
    import pwd
except ImportError:                               # pragma: no cover - Windows
    pwd = None  # type: ignore assignment

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import (  # noqa: E402
    MODULE_DIR, SETTINGS, repos, write_module, write_workflow,
    )

from clearflight import backend_ansible, backend_local, modules  # noqa: E402
from clearflight.backend_local import ExecContext  # noqa: E402
from clearflight.core import hostenv  # noqa: E402
from clearflight.schema import Step  # noqa: E402

# ---------------------------------------------------------------- test module source
#
# Shaped like the examples under modules/: single file, pure stdlib, with the three doc
# sections.
# Written as strings here so each case can trim it (timeout / failure / nested args).

SHIM = '''
import json, os, sys
try:
    from ansible.module_utils.basic import AnsibleModule
except ImportError:
    def _load_args():
        raw = os.environ.get("ANSIBLE_MODULE_ARGS", "")
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data.get("ANSIBLE_MODULE_ARGS") or data if isinstance(data, dict) else {}
    class AnsibleModule:
        def __init__(self, argument_spec=None, supports_check_mode=False, **_kw):
            args = _load_args()
            self.check_mode = bool(args.get("_ansible_check_mode", False))
            self.params = {}
            for key, opt in (argument_spec or {}).items():
                self.params[key] = args.get(key, (opt or {}).get("default"))
        def _emit(self, **kw):
            kw.setdefault("changed", False)
            print(json.dumps(kw, ensure_ascii=False))
            raise SystemExit(1 if kw.get("failed") else 0)
        def exit_json(self, **kw):
            self._emit(failed=False, **kw)
        def fail_json(self, **kw):
            self._emit(failed=True, **kw)
'''

DOC = '''
DOCUMENTATION = """
module: {name}
short_description: {desc}
description:
  - test module
options:
  msg:
    description: the text to echo
    type: str
    default: hi
author: test
"""
EXAMPLES = """
- name: {name}
  {name}:
    msg: hi
"""
RETURN = """
msg:
  description: echoed content
  type: str
  returned: always
"""
'''


def echo_module(name: str = "cf_test_echo", desc: str = "echo the argument (for tests)",
                body: str = "") -> str:
    """Assemble an executable test module."""
    main = body or '''
def main():
    module = AnsibleModule(
        argument_spec={"msg": {"type": "str", "default": "hi"},
                       "payload": {"type": "dict", "default": {}}},
        supports_check_mode=True)
    if module.check_mode:
        module.exit_json(changed=False, msg="[check] " + str(module.params.get("msg")))
    module.exit_json(changed=True, msg=str(module.params.get("msg")),
                     payload=module.params.get("payload") or {})
'''
    return f"#!/usr/bin/python3\n{SHIM}\n{DOC.format(name=name, desc=desc)}\n{main}\n" \
        "\nif __name__ == '__main__':\n    main()\n"


def ctx_for(workspace: str, timeout: int = 30, **kw) -> ExecContext:
    return ExecContext(run_id="testmod", workspace=workspace, timeout=timeout, **kw)


class TestDiscover(unittest.TestCase):
    """Scanning and metadata extraction (read-only: no execution, no import)."""

    def setUp(self) -> None:
        for p in MODULE_DIR.iterdir():
            p.unlink()

    def test_discover_and_docs(self):
        write_module(echo_module(), name="cf_test_echo")
        svc = modules.ModuleService()
        items = svc.list(refresh=True)
        names = [m.name for m in items]
        self.assertIn("cf_test_echo", names)
        info = svc.get("cf_test_echo", refresh=True)
        self.assertIsNotNone(info)
        self.assertTrue(info.has_docs)
        self.assertEqual(info.short_description, "echo the argument (for tests)")
        self.assertEqual(info.kind, "python")
        self.assertTrue(info.interpreter.endswith("python3"), info.interpreter)
        self.assertEqual(info.syntax_ok, True)

    def test_skip_underscore_and_other_suffix(self):
        write_module(echo_module(), name="cf_test_echo")
        write_module(echo_module(), name="_template")
        (MODULE_DIR / "notes.txt").write_text("hello", encoding="utf-8")
        svc = modules.ModuleService()
        names = [m.name for m in svc.list(refresh=True)]
        self.assertEqual(names, ["cf_test_echo"], names)

    def test_shell_module(self):
        p = MODULE_DIR / "af_test_sh.sh"
        p.write_text("#!/bin/sh\n# short_description: the shell module\necho '{\"changed\":false}'\n",
                     encoding="utf-8")
        info = modules.parse_module_meta(p)
        self.assertEqual(info.kind, "shell")
        self.assertEqual(info.short_description, "the shell module")

    def test_bad_syntax_not_fatal(self):
        write_module("def broken(:\n    pass\n", name="af_test_broken")
        svc = modules.ModuleService()
        info = svc.get("af_test_broken", refresh=True)
        self.assertIsNotNone(info)
        self.assertFalse(info.syntax_ok)
        self.assertFalse(info.has_docs)

    def test_bad_docs_yaml_not_fatal(self):
        src = '#!/usr/bin/python3\nDOCUMENTATION = """\nmodule: x\n  bad: [unclosed\n"""\n'
        write_module(src, name="af_test_baddoc")
        info = modules.parse_module_meta(MODULE_DIR / "af_test_baddoc.py")
        self.assertFalse(info.has_docs)
        self.assertTrue(info.syntax_ok)

    def test_cache_behaviour(self):
        write_module(echo_module(desc="first version"), name="af_test_cache")
        svc = modules.ModuleService()
        a = svc.list(refresh=True)
        b = svc.list()
        # Fingerprint unchanged -> reuse the previous scan result (no re-stat / re-parse)
        self.assertIs(a[0], b[0])
        # File content changed -> fingerprint changed, cache invalidates itself, no explicit
        # refresh needed
        write_module(echo_module(desc="second version"), name="af_test_cache")
        self.assertEqual(svc.list()[0].short_description, "second version")
        # After invalidate, force a rescan
        svc.invalidate()
        self.assertEqual(svc.list(refresh=True)[0].short_description, "second version")

    def test_docs_and_source_readers(self):
        write_module(echo_module(), name="cf_test_echo")
        path = str(MODULE_DIR / "cf_test_echo.py")
        docs = modules.read_module_docs(path)
        self.assertEqual(docs["documentation"]["module"], "cf_test_echo")
        self.assertIn("cf_test_echo", docs["examples"])
        src, truncated = modules.read_module_source(path, limit=50)
        self.assertTrue(truncated)
        self.assertEqual(len(src), 50)


class TestInterpreter(unittest.TestCase):
    """A Python module runs on the service interpreter, whatever its shebang names.

    `#!/usr/bin/python3` is 3.6 on RHEL 7 / Ubuntu 18.04; a module using
    `from __future__ import annotations` then dies before it starts, while the service itself
    runs on 3.9+. The shebang names a language, not a binary we should trust.
    """

    def test_python_shebang_is_replaced_by_the_service_interpreter(self):
        for shebang in ("/usr/bin/python3", "/usr/local/bin/python3.6", "python3",
                        "/usr/bin/env python3", "/usr/bin/env python3 -u"):
            info = modules.ModuleInfo(name="m", kind="python", interpreter=shebang)
            self.assertEqual(modules.resolve_interpreter(info), sys.executable, shebang)

    def test_python_module_without_a_shebang(self):
        info = modules.ModuleInfo(name="m", kind="python", interpreter="")
        self.assertEqual(modules.resolve_interpreter(info), sys.executable)

    def test_shell_shebang_is_honoured(self):
        info = modules.ModuleInfo(name="m", kind="shell", interpreter="/bin/bash")
        self.assertEqual(modules.resolve_interpreter(info), "/bin/bash")

    def test_shell_module_without_a_shebang_runs_sh(self):
        info = modules.ModuleInfo(name="m", kind="shell", interpreter="")
        self.assertEqual(modules.resolve_interpreter(info), "/bin/sh")

    def test_module_argv_never_starts_the_shebang_binary(self):
        """The regression: /usr/bin/python3 was executed verbatim, version and all."""
        info = modules.ModuleInfo(name="m", kind="python", interpreter="/usr/bin/python3")
        argv = backend_local._module_argv("/tmp/cf_test_m.py",
                                          modules.resolve_interpreter(info))
        self.assertEqual(argv, [sys.executable, "/tmp/cf_test_m.py"])

    def test_a_shebang_that_cannot_parse_the_module_is_never_executed(self):
        """End to end: a "python3" that rejects the module must not be the one that runs it.

        This is the reported failure -- `/usr/bin/python3` older than 3.7 answers
        `from __future__ import annotations` with "future feature annotations is not defined".
        The fake interpreter below reproduces exactly that.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "python3"
            fake.write_text("#!/bin/sh\n"
                            "echo 'SyntaxError: future feature annotations is not defined' >&2\n"
                            "exit 1\n", encoding="utf-8")
            fake.chmod(0o755)                      # old code took os.access(X_OK) and ran it
            write_module("#!%s\n" % fake +
                         "from __future__ import annotations\n"
                         "import json\n"
                         'print(json.dumps({"changed": False, "msg": "ran"}))\n',
                         name="cf_test_future")
            info = modules.find("cf_test_future")
            res = backend_local._run_module_file(
                info.path, {}, ctx_for(str(SETTINGS.data_dir)),
                interpreter=modules.resolve_interpreter(info))
            self.assertFalse(res.failed, res.msg)
            self.assertEqual(res.msg, "ran")

    @unittest.skipUnless(hostenv.can_demote() and shutil.which("runuser"),
                         "needs root + runuser to judge a step user's permission")
    def test_an_interpreter_the_step_user_cannot_run_is_reported_with_the_fix(self):
        """A venv under the 0750 app dir is invisible to the step user.

        The service runs as root, so `os.access` says the interpreter is fine and the failure
        only appeared at exec time as "[Errno 13] Permission denied: '<app>/.venv/bin/python'".
        The message must name the cure, not just the errno.
        """
        import tempfile

        try:
            gid = pwd.getpwnam("nobody").pw_gid
        except KeyError:
            self.skipTest("no 'nobody' account")
        with tempfile.TemporaryDirectory() as tmp:
            venv = Path(tmp) / "app" / ".venv"
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            interp = venv / "bin" / "python"
            interp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            interp.chmod(0o755)                 # root, and only root: `app/` is 0700 below
            write_module(echo_module(), name="cf_test_perm")
            info = modules.find("cf_test_perm")
            res = backend_local._run_module_file(
                info.path, {"msg": "ping"},
                ctx_for(str(SETTINGS.data_dir), run_user="nobody"),
                interpreter=str(interp))
            self.assertTrue(res.failed)
            self.assertEqual(res.rc, 126)
            self.assertIn("Cannot execute module", res.msg)
            self.assertIn("not executable by nobody", res.msg)
            self.assertIn(f"chown -R root:{gid} {venv}", res.msg)
            self.assertIn(f"chmod -R u=rwX,g=rX,o= {venv}", res.msg)


class TestAnsibleLibrary(unittest.TestCase):
    """The module search path reaches ansible through `-M`, never through the environment."""

    def setUp(self) -> None:
        # `_uses_custom_module` only looks for the file; it is never imported here.
        MODULE_DIR.mkdir(parents=True, exist_ok=True)
        (MODULE_DIR / "cf_test_echo.py").write_text("", encoding="utf-8")

    def test_envvars_does_not_carry_the_library(self):
        # DEF-013 / ENV01b: the deployment's module directory is executor configuration. A step
        # that only calls `clearflight_python_script` has no business reading where it lives.
        env = backend_ansible._envvars(ctx_for(str(SETTINGS.data_dir)))
        self.assertNotIn("ANSIBLE_LIBRARY", env)
        self.assertNotIn(str(MODULE_DIR), " ".join(env.values()))

    def test_envvars_disables_target_syslog_by_default(self):
        # AnsibleModule logs `Invoked with ...` to journald/syslog unless ANSIBLE_NO_TARGET_SYSLOG
        # is true; ClearFlight turns it off globally, and a step can still override it in env.
        from clearflight.backend_ansible import _envvars

        self.assertEqual(_envvars(ctx_for(str(SETTINGS.data_dir)))["ANSIBLE_NO_TARGET_SYSLOG"],
                         "True")
        ctx = ctx_for(str(SETTINGS.data_dir))
        ctx.env = {"ANSIBLE_NO_TARGET_SYSLOG": "False"}
        self.assertEqual(_envvars(ctx)["ANSIBLE_NO_TARGET_SYSLOG"], "False")

    def test_user_value_is_left_alone(self):
        ctx = ctx_for(str(SETTINGS.data_dir))
        ctx.env = {"ANSIBLE_LIBRARY": "/tmp/mine"}
        env = backend_ansible._envvars(ctx)
        # We do not inject it; what the caller set stays exactly as the caller set it.
        self.assertEqual(env["ANSIBLE_LIBRARY"], "/tmp/mine")

    def test_custom_module_gets_m_s_on_the_cmdline(self):
        import tempfile

        pdd = tempfile.mkdtemp(prefix="pdd-")
        backend_ansible._module_path_cmdline(pdd, ctx_for(str(SETTINGS.data_dir)),
                                             module="cf_test_echo")
        line = (Path(pdd) / "env" / "cmdline").read_text(encoding="utf-8")
        self.assertTrue(line.startswith("-M "), line)
        self.assertIn(str(MODULE_DIR), line)

    def test_builtin_module_gets_no_cmdline(self):
        import tempfile

        pdd = tempfile.mkdtemp(prefix="pdd-")
        backend_ansible._module_path_cmdline(pdd, ctx_for(str(SETTINGS.data_dir)),
                                             module="shell")
        self.assertFalse((Path(pdd) / "env" / "cmdline").exists())

    def test_playbook_gets_m_s(self):
        import tempfile

        pdd = tempfile.mkdtemp(prefix="pdd-")
        backend_ansible._module_path_cmdline(pdd, ctx_for(str(SETTINGS.data_dir)),
                                             playbook="/tmp/site.yml")
        self.assertIn(str(MODULE_DIR),
                      (Path(pdd) / "env" / "cmdline").read_text(encoding="utf-8"))

    def test_caller_supplied_library_suppresses_m(self):
        import tempfile

        pdd = tempfile.mkdtemp(prefix="pdd-")
        ctx = ctx_for(str(SETTINGS.data_dir))
        ctx.env = {"ANSIBLE_LIBRARY": "/tmp/mine"}
        # `-M` would win over the variable, silently overriding the caller's own path.
        backend_ansible._module_path_cmdline(pdd, ctx, module="cf_test_echo")
        self.assertFalse((Path(pdd) / "env" / "cmdline").exists())

    def test_module_dirs_env(self):
        self.assertIn(str(MODULE_DIR), modules.module_dirs_env())

    @unittest.skipUnless(backend_ansible.available(), "ansible-runner is not installed")
    def test_a_custom_module_runs_without_the_library_in_its_env(self):
        """The `-M` path must work *and* stay invisible: both halves, one real step.

        If `-M` were dropped the module would not resolve; if the variable came back the step
        could read the deployment path again. This asserts the module ran and saw neither.
        """
        import tempfile

        body = '''
def main():
    module = AnsibleModule(argument_spec={"msg": {"type": "str", "default": "hi"}},
                           supports_check_mode=True)
    module.exit_json(changed=False, msg="ok",
                     library_in_env="ANSIBLE_LIBRARY" in os.environ,
                     path_in_env=any(v == %r for v in os.environ.values()))
''' % str(MODULE_DIR)
        write_module(echo_module(body=body), name="cf_test_echo")
        modules.service(refresh=True)
        ctx = ctx_for(tempfile.mkdtemp(prefix="modlib-"), timeout=120)
        result = backend_ansible.execute("cf_test_echo", {"msg": "x"}, ctx)
        self.assertFalse(result.failed, result.msg)
        self.assertNotIn("_no_result", result.data, result.msg)
        self.assertIs(result.data.get("library_in_env"), False, result.data)
        self.assertIs(result.data.get("path_in_env"), False, result.data)


class TestLocalExecution(unittest.TestCase):
    """The built-in executor runs custom modules over the ansible protocol."""

    def setUp(self) -> None:
        for p in MODULE_DIR.iterdir():
            p.unlink()
        self.ws = Path(MODULE_DIR).parent / "ws"
        self.ws.mkdir(exist_ok=True)

    def _ctx(self, **kw) -> ExecContext:
        return ctx_for(str(self.ws), **kw)

    def test_execute_custom_module(self):
        write_module(echo_module(), name="cf_test_echo")
        r = backend_local.execute("cf_test_echo", {"msg": "ping"}, self._ctx())
        self.assertFalse(r.failed, r.msg)
        self.assertEqual(r.rc, 0)
        self.assertTrue(r.changed)
        self.assertEqual(r.msg, "ping")
        self.assertEqual(r.backend, "local")

    def test_module_result_envelope_is_not_logged(self):
        """The ansible-protocol JSON is transport, not step log.

        When the ansible backend fails and the local backend runs the module as fallback,
        streaming stdout into ctx.log dumped the entire result envelope (invocation,
        module_args, nested stdout) into the run log as unrelated lines.
        """
        write_module(
            'import json\n'
            'print(json.dumps({"changed": False, "msg": "ok", "rc": 0,\n'
            '    "stdout": "script output\\n", "stderr": "script warning\\n",\n'
            '    "invocation": {"module_args": {"token": "S3CRET"}}}))\n',
            name="cf_test_envelope")
        lines = []
        ctx = ctx_for(str(self.ws), on_line=lambda stream, line: lines.append((stream, line)))
        r = backend_local.execute("cf_test_envelope", {}, ctx)
        self.assertFalse(r.failed, r.msg)
        self.assertEqual(r.stdout, "script output\n")
        self.assertEqual(r.stderr, "script warning\n")
        self.assertNotIn("stdout", r.data)
        self.assertNotIn("stderr", r.data)
        self.assertNotIn("invocation", r.data)
        logged = "\n".join(line for _s, line in lines)
        self.assertNotIn("invocation", logged)
        self.assertNotIn("S3CRET", logged)
        self.assertNotIn('"stdout"', logged)

    def test_ansible_invocation_is_dropped(self):
        """`AnsibleModule` echoes its arguments, secrets included; `data` is persisted.

        The shim path has no `invocation`, so this only ever showed up once a module found
        ansible on its interpreter -- which is now always, since modules run on the service's
        venv. Nothing reads the key, so dropping it keeps both paths identical.
        """
        write_module('import json\n'
                     'print(json.dumps({"changed": False, "msg": "ok", "answer": 1,\n'
                     '    "invocation": {"module_args": {"token": "S3CRET"}}}))\n',
                     name="cf_test_invocation")
        r = backend_local.execute("cf_test_invocation", {}, self._ctx())
        self.assertFalse(r.failed, r.msg)
        self.assertNotIn("invocation", r.data)
        self.assertNotIn("S3CRET", json.dumps(r.data))
        self.assertEqual(r.data["answer"], 1)

    def test_nested_dict_args(self):
        write_module(echo_module(), name="cf_test_echo")
        payload = {"a": {"b": [1, 2]}, "c": "d"}
        r = backend_local.execute("cf_test_echo", {"msg": "x", "payload": payload}, self._ctx())
        self.assertFalse(r.failed, r.msg)
        self.assertEqual(r.data["payload"], payload)

    def test_check_mode(self):
        write_module(echo_module(), name="cf_test_echo")
        ctx = self._ctx()
        ctx.variables = {"ansible_check_mode": True}
        r = backend_local.execute("cf_test_echo",
                                  {"msg": "x", "_ansible_check_mode": True}, ctx)
        self.assertFalse(r.failed, r.msg)
        self.assertIn("[check]", r.msg)
        self.assertFalse(r.changed)

    def test_module_failure(self):
        body = '''
def main():
    module = AnsibleModule(argument_spec={}, supports_check_mode=True)
    module.fail_json(msg="boom")
'''
        write_module(echo_module(body=body), name="af_test_fail")
        r = backend_local.execute("af_test_fail", {}, self._ctx())
        self.assertTrue(r.failed)
        self.assertIn("boom", r.msg)

    def test_timeout(self):
        body = '''
import time
def main():
    time.sleep(10)
    module = AnsibleModule(argument_spec={}, supports_check_mode=True)
    module.exit_json(changed=False, msg="done")
'''
        write_module(echo_module(body=body), name="af_test_slow")
        r = backend_local.execute("af_test_slow", {}, self._ctx(timeout=1))
        self.assertTrue(r.failed)
        self.assertEqual(r.rc, 124)
        self.assertIn("timed out", r.msg)

    def test_non_json_output(self):
        body = '''
def main():
    print("just text", file=sys.stderr)
    raise SystemExit(3)
'''
        write_module(echo_module(body=body), name="af_test_text")
        r = backend_local.execute("af_test_text", {}, self._ctx())
        self.assertTrue(r.failed)
        self.assertEqual(r.rc, 3)
        self.assertIn("just text", r.msg)

    def test_unknown_module_message_mentions_dirs(self):
        r = backend_local.execute("no_such_module_at_all", {}, self._ctx())
        self.assertTrue(r.failed)
        self.assertIn("does not support module", r.msg)
        self.assertIn(str(MODULE_DIR), r.msg)

    def test_can_execute(self):
        write_module(echo_module(), name="cf_test_echo")
        self.assertTrue(backend_local.can_execute("cf_test_echo"))
        self.assertTrue(backend_local.can_execute("debug"))       # built-in
        self.assertFalse(backend_local.can_execute("nope_nope"))  # neither

    def test_is_custom(self):
        write_module(echo_module(), name="cf_test_echo")
        modules.service(refresh=True)
        self.assertTrue(modules.is_custom("cf_test_echo"))
        self.assertFalse(modules.is_custom("debug"))
        self.assertFalse(modules.is_custom(""))

    def test_lineinfile_rejects_dangerous_regexp(self):
        # R-01: a `lineinfile` regexp comes from workflow YAML, so it needs the same
        # structural guard as policy rules, not just a syntax check.
        (self.ws / "conf.txt").write_text("aaaaaa\n", encoding="utf-8")
        r = backend_local.execute(
            "lineinfile", {"path": "conf.txt", "regexp": "((a)+)+b", "line": "x"},
            self._ctx())
        self.assertTrue(r.failed, r.msg)
        self.assertIn("unsafe regexp", r.msg)

    def test_lineinfile_rejects_invalid_regexp(self):
        (self.ws / "conf.txt").write_text("existing\n", encoding="utf-8")
        r = backend_local.execute(
            "lineinfile", {"path": "conf.txt", "regexp": "([unclosed", "line": "new"},
            self._ctx())
        self.assertTrue(r.failed, r.msg)
        self.assertIn("invalid regexp", r.msg)

    def test_lineinfile_accepts_plain_regexp(self):
        f = self.ws / "conf.txt"
        f.write_text("build-web\n", encoding="utf-8")
        r = backend_local.execute(
            "lineinfile",
            {"path": "conf.txt", "regexp": "^build-.*$", "line": "build-all"},
            self._ctx())
        self.assertFalse(r.failed, r.msg)
        self.assertTrue(r.changed)
        self.assertIn("build-all", f.read_text(encoding="utf-8"))


class TestBackendProbe(unittest.TestCase):
    """The availability probe must not import ansible-core into this process.

    ansible-core is GPL-3.0-or-later; we talk to it as a separate program. A stray
    `import ansible` would make the licensing story arguable instead of trivial, so the
    invariant is asserted here rather than left to code review.
    """

    def setUp(self) -> None:
        self._cache = dict(backend_ansible._CACHE)
        backend_ansible._CACHE.clear()
        self._saved = sys.modules.pop("ansible", None)

    def tearDown(self) -> None:
        backend_ansible._CACHE.clear()
        backend_ansible._CACHE.update(self._cache)
        if self._saved is not None:
            sys.modules["ansible"] = self._saved

    # ansible-runner is optional (requirements.txt says "missing -> degrade to the local
    # backend"), so a bare `import ansible_runner` at the top of available() made these two
    # cases fail on any clean checkout before the mocked find_spec was ever reached. The test is
    # about the probe's shape, not about what this machine installed: stub the import too.
    def test_missing_ansible_core_is_reported_without_importing_it(self):
        from unittest import mock

        with mock.patch.dict(sys.modules, {"ansible_runner": mock.MagicMock()}), \
                mock.patch.object(backend_ansible.shutil, "which", return_value=None), \
                mock.patch.object(backend_ansible.importlib.util, "find_spec", return_value=None):
            self.assertFalse(backend_ansible.available())
        self.assertIn("ansible-core unavailable", backend_ansible.reason())
        self.assertNotIn("ansible", sys.modules)

    def test_probe_never_imports_ansible_core_when_it_is_present(self):
        from unittest import mock

        # Spec "found" but the CLI is missing: still must not fall back to importing it.
        with mock.patch.dict(sys.modules, {"ansible_runner": mock.MagicMock()}), \
                mock.patch.object(backend_ansible.shutil, "which", return_value=None), \
                mock.patch.object(backend_ansible.importlib.util, "find_spec",
                                  return_value=object()):
            self.assertTrue(backend_ansible.available())
        self.assertNotIn("ansible", sys.modules)


class TestBackendRouting(unittest.TestCase):
    """Routing logic must not misfire on custom modules."""

    def setUp(self) -> None:
        for p in MODULE_DIR.iterdir():
            p.unlink()
        modules.service(refresh=True)

    def test_nested_args_not_forced_to_local(self):
        from clearflight.engine import Engine

        write_module(echo_module(), name="cf_test_echo")
        modules.service(refresh=True)
        eng = Engine(backend="ansible" if backend_ansible.available() else "local")
        step = Step(name="s", module="cf_test_echo", args={"payload": {"a": 1}})
        # Nested args used to push any unknown module to local; a custom module should follow
        # the configured backend
        expected = "ansible" if backend_ansible.available() else "local"
        self.assertEqual(eng._pick_backend(step, {"payload": {"a": 1}}), expected)

    def test_custom_module_shadows_local_first(self):
        from clearflight.engine import Engine

        write_module(echo_module(), name="debug")
        modules.service(refresh=True)
        eng = Engine(backend="ansible" if backend_ansible.available() else "local")
        step = Step(name="s", module="debug")
        expected = "ansible" if backend_ansible.available() else "local"
        self.assertEqual(eng._pick_backend(step, {}), expected)

    def test_builtin_nested_still_local(self):
        from clearflight.engine import Engine

        eng = Engine(backend="ansible")
        step = Step(name="s", module="git", args={"opts": {"a": 1}})
        self.assertEqual(eng._pick_backend(step, {"opts": {"a": 1}}), "local")


class TestEndToEnd(unittest.TestCase):
    """The whole chain: workflow -> custom module -> register -> downstream reference."""

    def setUp(self) -> None:
        for p in MODULE_DIR.iterdir():
            p.unlink()
        modules.service(refresh=True)

    def _run(self, backend: str):
        from clearflight.engine import Engine
        from clearflight.schema import load_workflow_file

        write_module(echo_module(), name="cf_test_echo")
        modules.service(refresh=True)
        wf_text = """
name: mod-e2e
stages:
  - name: build
    steps:
      - name: echo
        module: cf_test_echo
        args: { msg: "from-yaml" }
        register: out
      - name: show
        module: debug
        needs: [echo]
        args: { msg: "got {{ out.msg }}" }
"""
        path = write_workflow(wf_text, name="mod-e2e")
        eng = Engine(backend=backend)
        res = eng.run_sync(load_workflow_file(path), {})
        self.assertEqual(res["status"], "success", res.get("error"))
        steps = repos().steps.list_by_run(res["id"])
        by_name = {s["name"]: s for s in steps}
        self.assertEqual(by_name["echo"]["status"], "success")
        self.assertIn("from-yaml", json.dumps(by_name["echo"].get("result") or {},
                                              ensure_ascii=False))
        show = by_name["show"]
        self.assertIn("got from-yaml", json.dumps(show.get("result") or {},
                                                  ensure_ascii=False))
        return res

    def test_local_backend(self):
        self._run("local")

    @unittest.skipUnless(backend_ansible.available(), "ansible not available")
    def test_ansible_backend(self):
        self._run("ansible")


class TestApi(unittest.TestCase):
    def setUp(self) -> None:
        for p in MODULE_DIR.iterdir():
            p.unlink()
        modules.service(refresh=True)

    def _client(self):
        from clearflight.api.app import create_app
        from fastapi.testclient import TestClient

        return TestClient(create_app())

    def test_list_and_detail(self):
        write_module(echo_module(), name="cf_test_echo")
        c = self._client()
        r = c.get("/api/v1/modules")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["name"], "cf_test_echo")
        self.assertTrue(body["items"][0]["relative_path"].endswith("cf_test_echo.py"),
                        body["items"][0]["relative_path"])

        r = c.get("/api/v1/modules/cf_test_echo")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["documentation"]["module"], "cf_test_echo")
        self.assertIn("cf_test_echo", d["source"])
        self.assertFalse(d["source_truncated"])

        r = c.get("/api/v1/modules/nope")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "not_found")

    def test_reload(self):
        c = self._client()
        write_module(echo_module(), name="cf_test_echo")
        self.assertEqual(c.get("/api/v1/modules").json()["total"], 1)
        write_module(echo_module(), name="cf_test_echo2")
        r = c.post("/api/v1/modules/reload")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"reloaded": True, "total": 2})
        self.assertEqual(c.get("/api/v1/modules").json()["total"], 2)

    def test_index_lists_modules(self):
        c = self._client()
        r = c.get("/api")
        self.assertIn("/api/v1/modules", r.json()["endpoints"])


if __name__ == "__main__":
    unittest.main()
