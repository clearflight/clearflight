"""Environment variable isolation for step subprocesses (both backends).

Corresponds to Phase-3 review #7.1: the local backend used to do `env = dict(os.environ)`,
handing the whole service environment to the workflow. So an ordinary developer writing

    - name: debug
      module: shell
      args: {cmd: "env | sort > env.dump"}
      artifacts: ["env.dump"]

could turn `CLEARFLIGHT_SECRET_KEY` (the credential master key) and `CLEARFLIGHT_AUTH_TOKEN` (the
cross-tenant ops token) into artifacts. Artifacts only require "application member"
read access, and whoever wrote the step is a member -- nothing stops it.

That fix landed in the local backend only, and this file inherited the same blind spot: it
pins `CLEARFLIGHT_BACKEND=local` (`_harness.py`), so the ansible path was never exercised.
`module: shell` is not in `LOCAL_FIRST`, so on any installation with ansible available it is
the ansible backend that runs it -- and ansible-runner seeds its child from
`os.environ.copy()`. DEF-011 was the result: `CLEARFLIGHT_DB_URL`, database password included,
reached every step. The ansible cases below run that path for real.

Current semantics (one policy in `clearflight/core/child_env.py`):
  empty by default -> allowlisted base entries -> CLEARFLIGHT_ENV_PASSTHROUGH explicit opt-in
  -> strip inherited CLEARFLIGHT_* -> merge this run's injection
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight import backend_ansible  # noqa: E402
from clearflight.backend_local import _sandbox_env  # noqa: E402
from clearflight.core.config import get_settings, set_settings  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

WF_TEMPLATE = """\
name: env-probe
stages:
  - name: s
    steps:
      - name: dump
        module: shell
        args:
          cmd: "env | sort > env.dump"
        env:
          STEP_LEVEL_TOKEN: explicit-from-step
"""

HOST_SECRETS = {
    "CLEARFLIGHT_SECRET_KEY": "host-master-key-should-never-leak",
    "CLEARFLIGHT_AUTH_TOKEN": "host-operator-token-should-never-leak",
    "UNRELATED_SERVICE_TOKEN": "third-party-token-should-not-leak-by-default",
}


class TestStepEnvIsolation(unittest.TestCase):
    def setUp(self):
        self._saved_passthrough = list(SETTINGS.env_passthrough)
        self._saved_env = {k: os.environ.get(k) for k in HOST_SECRETS}
        # `_sandbox_env` reads the global settings: another test case may already have
        # swapped in its own instance (e.g. test_runuser); without pinning it, the
        # passthrough set here would not take effect.
        self._saved_settings = get_settings()
        set_settings(SETTINGS)
        os.environ.update(HOST_SECRETS)
        self.engine = Engine(settings=SETTINGS, repos=repos())

    def tearDown(self):
        SETTINGS.env_passthrough = self._saved_passthrough
        set_settings(self._saved_settings)
        for key, old in self._saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    # ------------------------------------------------------------ helpers

    def _dump_env(self, backend: str = "") -> dict:
        """Run an `env > env.dump` step and read the result as a dict.

        `backend` pins the engine (the harness pins `local`); the run row is kept in
        `self.last_run` so a case can prove which backend actually executed the step.
        """
        wf = load_workflow_file(write_workflow(WF_TEMPLATE, name="env-probe"))
        engine = self.engine if not backend else Engine(
            settings=SETTINGS, repos=repos(), backend=backend)
        run_id = engine.submit(wf, {})
        self.last_run = run_id
        deadline = time.time() + (180 if backend else 60)
        while engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("Run timed out")
            time.sleep(0.02)
        dump = Path(SETTINGS.workspace_dir(run_id)) / "env.dump"
        self.assertTrue(dump.exists(), "The step produced no env.dump")
        env = {}
        for line in dump.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key:
                env[key] = value
        return env

    # ------------------------------------------------------------ cases

    def test_host_secrets_do_not_reach_the_step(self):
        env = self._dump_env()
        for key in HOST_SECRETS:
            self.assertNotIn(key, env, f"{key} leaked from the host environment into the step")
        # But the command still has to run -- the allowlist must not cut base entries
        self.assertIn("PATH", env)
        self.assertTrue(env["PATH"])

    def test_explicit_injection_still_works(self):
        """The allowlist only constrains "inheritance", not explicit injection by the step."""
        env = self._dump_env()
        self.assertEqual(env.get("STEP_LEVEL_TOKEN"), "explicit-from-step")
        self.assertTrue(env.get("CLEARFLIGHT_RUN_ID"),
                        "CLEARFLIGHT_RUN_ID is injected by the engine and must remain")
        self.assertTrue(env.get("CLEARFLIGHT_WORKSPACE"),
                        "CLEARFLIGHT_WORKSPACE is injected by the engine and must remain")

    def test_passthrough_opt_in(self):
        SETTINGS.env_passthrough = ["UNRELATED_SERVICE_TOKEN"]
        env = self._dump_env()
        self.assertEqual(env.get("UNRELATED_SERVICE_TOKEN"),
                         HOST_SECRETS["UNRELATED_SERVICE_TOKEN"])
        # Passing one through does not pass all of them through
        self.assertNotIn("CLEARFLIGHT_SECRET_KEY", env)

    def test_passthrough_cannot_open_reserved_namespace(self):
        """CLEARFLIGHT_ is reserved: naming it explicitly does not grant access."""
        SETTINGS.env_passthrough = ["CLEARFLIGHT_SECRET_KEY", "CLEARFLIGHT_AUTH_TOKEN"]
        env = self._dump_env()
        self.assertNotIn("CLEARFLIGHT_SECRET_KEY", env)
        self.assertNotIn("CLEARFLIGHT_AUTH_TOKEN", env)

    def test_demoted_home_points_at_workspace(self):
        """After the drop, HOME must point at the workspace or ~/.cache and ~/.ssh fail."""
        env = _sandbox_env({"CLEARFLIGHT_RUN_ID": "r1"}, workdir="/tmp/ws-x", demoted=True)
        self.assertEqual(env["HOME"], "/tmp/ws-x")
        self.assertNotIn("USER", env)
        self.assertNotIn("LOGNAME", env)
        self.assertEqual(env["CLEARFLIGHT_RUN_ID"], "r1", "Explicitly injected variables must not be cleared")

    def test_not_demoted_keeps_host_home(self):
        env = _sandbox_env({}, workdir="/tmp/ws-x", demoted=False)
        self.assertEqual(env.get("HOME"), os.environ.get("HOME"))

    # ------------------------------------------------------------ ansible backend

    def test_the_ansible_child_env_is_rebuilt_from_the_allowlist(self):
        """ansible-runner seeds its child from os.environ.copy(); `_child_env` replaces that."""
        from clearflight.backend_ansible import _child_env

        env = _child_env({}, {"CLEARFLIGHT_RUN_ID": "r1", "STEP_LEVEL_TOKEN": "x"})
        for key in HOST_SECRETS:
            self.assertNotIn(key, env, f"{key} survived into the ansible child environment")
        self.assertIn("PATH", env)
        self.assertTrue(env["PATH"])
        # Explicit injection is not "inheritance": it still arrives.
        self.assertEqual(env["CLEARFLIGHT_RUN_ID"], "r1")
        self.assertEqual(env["STEP_LEVEL_TOKEN"], "x")

    def test_the_ansible_child_env_keeps_the_runner_wiring(self):
        """DEF-012: prepare() puts the callback wiring in `config.env` only.

        `ANSIBLE_CALLBACK_PLUGINS` / `ANSIBLE_LOAD_CALLBACK_PLUGINS` load the runner's
        callback plugin, `AWX_ISOLATED_DATA_DIR` is what lets it write events at all. None of
        them exist in `os.environ`. Dropping them does not fail the run -- it silently turns
        every event into a callback traceback, so the step yields no result and the engine
        re-runs it on the local backend.
        """
        from clearflight.backend_ansible import _child_env

        base = {
            "ANSIBLE_CALLBACK_PLUGINS": "/opt/runner/callback",
            "ANSIBLE_LOAD_CALLBACK_PLUGINS": "True",
            "ANSIBLE_STDOUT_CALLBACK": "awx_display",
            "AWX_ISOLATED_DATA_DIR": "/tmp/pdd/artifacts/abc",
            # DEF-013: executor-only settings and possible secret-bearing ANSIBLE_* keys
            # must not ride along just because the prefix matches.
            "ANSIBLE_CACHE_PLUGIN": "jsonfile",
            "ANSIBLE_CACHE_PLUGIN_CONNECTION": "/tmp/pdd/artifacts/cache",
            "ANSIBLE_HOST_KEY_CHECKING": "False",
            "ANSIBLE_VAULT_PASSWORD_FILE": "/etc/vault/pass",
            "CLEARFLIGHT_DB_URL": "postgresql://u:db-password@127.0.0.1:5432/clearflight",
            "CLEARFLIGHT_SECRET_KEY": "host-master-key-should-never-leak",
            "UNRELATED_TOKEN": "nope",
        }
        env = _child_env(base, {})
        self.assertEqual(env["ANSIBLE_CALLBACK_PLUGINS"], "/opt/runner/callback")
        self.assertEqual(env["ANSIBLE_LOAD_CALLBACK_PLUGINS"], "True")
        self.assertEqual(env["ANSIBLE_STDOUT_CALLBACK"], "awx_display")
        self.assertEqual(env["AWX_ISOLATED_DATA_DIR"], "/tmp/pdd/artifacts/abc")
        for key in ("ANSIBLE_CACHE_PLUGIN", "ANSIBLE_CACHE_PLUGIN_CONNECTION",
                    "ANSIBLE_HOST_KEY_CHECKING", "ANSIBLE_VAULT_PASSWORD_FILE"):
            self.assertNotIn(key, env, f"executor-only {key} reached the step")
        self.assertNotIn("CLEARFLIGHT_DB_URL", env)
        self.assertNotIn("CLEARFLIGHT_SECRET_KEY", env)
        self.assertNotIn("UNRELATED_TOKEN", env)

    def test_the_ansible_child_env_keeps_the_reserved_namespace_closed(self):
        from clearflight.backend_ansible import _child_env

        SETTINGS.env_passthrough = ["CLEARFLIGHT_DB_URL", "UNRELATED_SERVICE_TOKEN"]
        # tests/_harness points CLEARFLIGHT_DB_URL at the harness database; restore it rather
        # than delete it, or every later Settings() in this process loses its DSN.
        previous = os.environ.get("CLEARFLIGHT_DB_URL")
        os.environ["CLEARFLIGHT_DB_URL"] = "postgresql://u:db-password@127.0.0.1:5432/clearflight"
        try:
            env = _child_env({}, {})
        finally:
            if previous is None:
                os.environ.pop("CLEARFLIGHT_DB_URL", None)
            else:
                os.environ["CLEARFLIGHT_DB_URL"] = previous
        self.assertNotIn("CLEARFLIGHT_DB_URL", env)
        self.assertEqual(env.get("UNRELATED_SERVICE_TOKEN"),
                         HOST_SECRETS["UNRELATED_SERVICE_TOKEN"])

    @unittest.skipUnless(backend_ansible.available(), "ansible-runner is not installed")
    def test_an_ansible_step_still_runs_after_the_environment_is_replaced(self):
        """The wiring, end to end: replacing config.env must not break the run itself.

        The exact contents are asserted in the case below; this one proves that `_start`
        (init_runner + replace + run) is a working ansible invocation, not just a unit.
        """
        previous = os.environ.get("CLEARFLIGHT_DB_URL")
        os.environ["CLEARFLIGHT_DB_URL"] = "postgresql://u:db-password@127.0.0.1:5432/clearflight"
        try:
            env = self._dump_env(backend="ansible")
        finally:
            if previous is None:
                os.environ.pop("CLEARFLIGHT_DB_URL", None)
            else:
                os.environ["CLEARFLIGHT_DB_URL"] = previous
        self.assertEqual(repos().runs.get(self.last_run).get("backend"), "ansible",
                         "the step ran on the local backend, so this case proves nothing")
        self.assertTrue(env.get("PATH"))
        self.assertTrue(env.get("CLEARFLIGHT_RUN_ID"))

    @unittest.skipUnless(backend_ansible.available(), "ansible-runner is not installed")
    def test_an_ansible_step_returns_a_module_result(self):
        """DEF-012: a successful run with no `runner_on_*` event is not a result.

        Replacing `config.env` wholesale also dropped the callback wiring, so ansible ran the
        task, exited 0, and produced no module result. `_finish` then flagged `_no_result` and
        the engine re-ran the step on the local backend -- every step executing twice while
        the run still reported success. This asserts the event stream survives the
        replacement: a real result, not a fallback.
        """
        import tempfile

        from clearflight.backend_local import ExecContext

        previous = os.environ.get("CLEARFLIGHT_DB_URL")
        os.environ["CLEARFLIGHT_DB_URL"] = "postgresql://u:db-password@127.0.0.1:5432/clearflight"
        try:
            ctx = ExecContext(run_id="def012", workspace=tempfile.mkdtemp(prefix="def012-"),
                              timeout=120)
            result = backend_ansible.execute(
                "shell", {"cmd": "printenv CLEARFLIGHT_DB_URL || echo MISSING"}, ctx)
        finally:
            if previous is None:
                os.environ.pop("CLEARFLIGHT_DB_URL", None)
            else:
                os.environ["CLEARFLIGHT_DB_URL"] = previous
        self.assertNotIn(
            "_no_result", result.data,
            "no module result was captured, so the engine would fall back and run the step twice")
        self.assertFalse(result.failed, result.msg)
        self.assertIn("MISSING", result.stdout or "",
                      "the step read the service DSN, so the environment was not replaced")
        self.assertEqual(result.backend, "ansible")

    def test_the_runner_config_is_replaced_not_merged(self):
        """ansible-runner starts from `os.environ.copy()`; `_start` throws that away.

        A fake runner stands in for ansible-runner: what matters is the environment the real
        one would have been handed, and that is decided before `run()` is called.
        """
        import types

        from clearflight.backend_ansible import _start

        captured = {}

        class FakeRunner:
            def __init__(self, **kwargs):
                self.config = types.SimpleNamespace(env={})
                captured["kwargs"] = kwargs

            def run(self):
                captured["ran"] = True

        def fake_init(**kwargs):
            return FakeRunner(**kwargs)

        package = types.ModuleType("ansible_runner")
        interface = types.ModuleType("ansible_runner.interface")
        interface.init_runner = fake_init
        package.interface = interface
        saved = {name: sys.modules.get(name) for name in ("ansible_runner", "ansible_runner.interface")}
        sys.modules["ansible_runner"] = package
        sys.modules["ansible_runner.interface"] = interface
        try:
            runner = _start("/tmp/pdd-env-test", {
                "envvars": {"PATH": "/bin", "CLEARFLIGHT_RUN_ID": "r1"}}, None)
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        env = runner.config.env
        for key in HOST_SECRETS:
            self.assertNotIn(key, env, f"{key} would have been handed to ansible-runner")
        self.assertEqual(env.get("CLEARFLIGHT_RUN_ID"), "r1", "the run's own injection must survive")
        self.assertEqual(env.get("PATH"), "/bin")
        self.assertTrue(captured.get("ran"), "the runner was never started")

    # ------------------------------------------------------------ fail-closed guards

    def test_the_local_backend_refuses_service_config_in_the_injection(self):
        """`extra` is merged after the strip; a service setting there must stop the step.

        The strip only covers what was inherited. `ctx.env` arrives later, and "it is clean
        today" is a convention. This asserts the exit check, not the convention.
        """
        with self.assertRaises(RuntimeError):
            _sandbox_env({"CLEARFLIGHT_DB_URL": "postgresql://u:db-password@127.0.0.1/db"})

    def test_the_ansible_backend_refuses_service_config_in_envvars(self):
        from clearflight.backend_ansible import _child_env

        with self.assertRaises(RuntimeError):
            _child_env({}, {"CLEARFLIGHT_SECRET_KEY": "host-master-key"})

    def test_unclassified_reserved_keys_are_refused_by_default(self):
        """P4: a new service setting must fail closed, not wait for a blacklist update."""
        from clearflight.backend_ansible import _child_env

        with self.assertRaises(RuntimeError):
            _sandbox_env({"CLEARFLIGHT_REDIS_URL": "redis://user:pass@127.0.0.1:6379/0"})
        with self.assertRaises(RuntimeError):
            _child_env({}, {"CLEARFLIGHT_REDIS_URL": "redis://user:pass@127.0.0.1:6379/0"})

    def test_known_credential_injectors_are_allowed(self):
        """The whitelist must not break credential types that inject into CLEARFLIGHT_*."""
        from clearflight.backend_ansible import _child_env

        allowed = {
            "CLEARFLIGHT_API_TOKEN": "tok",
            "CLEARFLIGHT_VAULT_PASSWORD": "vault-secret",
            "CLEARFLIGHT_CRED_REF_1": "plaintext",
            "CLEARFLIGHT_CRED_FILE_SSH_KEY": "/tmp/key",
            "CLEARFLIGHT_RESULT_FD": "3",
            "CLEARFLIGHT_CONTEXT_FILE": "/tmp/context.json",
        }
        self.assertEqual(_sandbox_env(allowed)["CLEARFLIGHT_API_TOKEN"], "tok")
        self.assertEqual(_child_env({}, allowed)["CLEARFLIGHT_CRED_REF_1"], "plaintext")

    @unittest.skipUnless(backend_ansible.available(), "ansible-runner is not installed")
    def test_a_shell_step_sees_only_the_four_callback_keys_and_syslog_switch(self):
        """DEF-013 gate: the four executor callback keys plus the syslog switch, no regression.

        The retest's ENV01/ENV01b wanted the ten executor-only `ANSIBLE_*` keys gone while
        the four callback-wiring keys stay. Assert both in one real step. The one deliberate
        addition is `ANSIBLE_NO_TARGET_SYSLOG=True`, which stops AnsibleModule logging
        `Invoked with ...` to the host journal.
        """
        import tempfile

        from clearflight.backend_local import ExecContext
        from clearflight.core.child_env import KEEP_KEYS

        ctx = ExecContext(run_id="def013", workspace=tempfile.mkdtemp(prefix="def013-"),
                          timeout=120)
        result = backend_ansible.execute("shell", {"cmd": "env | sort"}, ctx)
        self.assertNotIn("_no_result", result.data, result.msg)
        self.assertFalse(result.failed, result.msg)
        keys = {line.split("=", 1)[0] for line in (result.stdout or "").splitlines()
                if "=" in line}
        executor = {k for k in keys if k.startswith(("ANSIBLE_", "AWX_"))}
        self.assertEqual(executor, set(KEEP_KEYS) | {"ANSIBLE_NO_TARGET_SYSLOG"},
                         "executor variables outside the callback keys and syslog switch reached the step")
        self.assertIn("ANSIBLE_NO_TARGET_SYSLOG=True", result.stdout or "")

    def test_a_successful_run_without_a_task_event_is_an_error(self):
        """DEF-012: success + no `runner_on_*` means no result, and the engine would re-run it.

        Reporting that as an empty result is what produced the silent double execution, so the
        backend refuses instead.
        """
        from types import SimpleNamespace

        from clearflight.backend_ansible import _ensure_result_event

        with self.assertRaises(RuntimeError):
            _ensure_result_event(SimpleNamespace(status="successful"), [{"event": "verbose"}])
        # A real task event is what makes a result -- any outcome qualifies.
        _ensure_result_event(SimpleNamespace(status="successful"), [{"event": "runner_on_ok"}])
        _ensure_result_event(SimpleNamespace(status="successful"), [{"event": "runner_on_failed"}])


if __name__ == "__main__":
    unittest.main()
