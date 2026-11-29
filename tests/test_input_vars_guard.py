"""Input variable protection (regression for Phase-1 review issue 8).

"Input variables" = built-ins + `wf.vars` + launch params. A step's `register` / `set_fact`
must not rewrite them: `{{ key }}` would point at different things in different places, and a
rerun rebuilding the table from the DB would read back the rewritten value.

Two layers, because each sees what the other cannot:

- **load time** — a `register` / `set_fact` name colliding with a built-in or a workflow var
  is rejected by the schema, so the author fixes the YAML instead of reading a warn line in a
  long log after the run;
- **run time** — launch params only exist once the run starts, and a module may return
  `ansible_facts` nobody declared. Those writes are still dropped, with a warning.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.logstore import read_all  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_file  # noqa: E402

# A step tries to overwrite a **launch param**: unknown at load time, so the schema cannot
# reject it -- this is the case the runtime guard exists for.
SHADOW = """
name: guard-shadow
vars:
  target: "1.2.3"
stages:
  - name: a
    steps:
      - name: hijack_param
        module: shell
        args: {cmd: "echo HIJACKED"}
        register: env_name
      - name: show
        needs: [hijack_param]
        module: shell
        args:
          cmd: "echo run_id=[{{ run_id }}] target=[{{ target }}] env=[{{ env_name }}]"
        register: shown
"""

# Load-time rejections: one built-in, one workflow var, one set_fact
CLASH_BUILTIN = """
name: guard-clash-builtin
stages:
  - name: a
    steps:
      - name: hijack_builtin
        module: shell
        args: {cmd: "echo HIJACKED"}
        register: run_id
"""

CLASH_VAR = """
name: guard-clash-var
vars:
  target: "1.2.3"
stages:
  - name: a
    steps:
      - name: hijack_var
        module: shell
        args: {cmd: "echo HIJACKED"}
        register: target
"""

CLASH_FACTS = """
name: guard-facts
vars:
  target: "1.2.3"
stages:
  - name: a
    steps:
      - name: hijack_by_facts
        module: set_fact
        args: {target: "HIJACKED", fresh: "ok"}
"""

# An ordinary register is unaffected
PLAIN = """
name: guard-plain
vars:
  app: demo
stages:
  - name: a
    steps:
      - name: bump
        module: set_fact
        args: {version: "9.9.9"}
        register: ver
      - name: show
        needs: [bump]
        module: shell
        args: {cmd: "echo {{ app }}={{ version }}"}
        register: shown
"""


def _wf(text: str, name: str):
    return load_workflow_file(write_workflow(text, name=name))


def _stdout(rid: str, step: str) -> str:
    row = next((r for r in repos().steps.list_by_run(rid) if r["name"] == step), None)
    assert row is not None, f"step {step} not found"
    return row.get("stdout") or ""


def _warns(rid: str) -> list:
    return [r.get("message") or "" for r in read_all(rid, limit=500)
            if r.get("level") == "warn"]


class _Base(unittest.TestCase):
    def _engine(self) -> Engine:
        eng = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.addCleanup(eng.shutdown, False)
        return eng


class TestLoadTimeRejectsShadowing(_Base):
    """The write would be dropped at run time, so say so while the author can still edit."""

    def _assert_rejected(self, text: str, name: str, *needles: str) -> None:
        with self.assertRaises(WorkflowError) as caught:
            _wf(text, name)
        message = str(caught.exception)
        self.assertIn("already owns", message)
        for needle in needles:
            self.assertIn(needle, message)

    def test_register_cannot_take_a_builtin_name(self):
        self._assert_rejected(CLASH_BUILTIN, "guard-clash-builtin", "run_id")

    def test_register_cannot_take_a_workflow_var_name(self):
        self._assert_rejected(CLASH_VAR, "guard-clash-var", "hijack_var", "target")

    def test_set_fact_cannot_take_a_workflow_var_name(self):
        self._assert_rejected(CLASH_FACTS, "guard-facts",
                              "hijack_by_facts", "set_fact `target`")

    def test_normal_register_still_works(self):
        """A name that does not collide keeps working -- not a blanket ban."""
        eng = self._engine()
        run = eng.run_sync(_wf(PLAIN, "guard-plain"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertIn("demo=9.9.9", _stdout(rid, "show"))
        self.assertEqual(repos().contexts.flat(rid).get("version"), "9.9.9")
        self.assertFalse([w for w in _warns(rid) if "input variable" in w])


class TestRuntimeGuardStillApplies(_Base):
    def test_launch_param_cannot_be_overwritten(self):
        eng = self._engine()
        run = eng.run_sync(_wf(SHADOW, "guard-shadow"), {"env_name": "prod"})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "success", run.get("message"))
        out = _stdout(rid, "show")
        self.assertIn(f"run_id=[{rid}]", out)
        self.assertIn("target=[1.2.3]", out)
        self.assertIn("env=[prod]", out)

    def test_blocked_write_is_logged_once(self):
        eng = self._engine()
        run = eng.run_sync(_wf(SHADOW, "guard-shadow"), {"env_name": "prod"})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        warns = [w for w in _warns(rid) if "input variable" in w]
        self.assertTrue(any("`env_name`" in w for w in warns), warns)
        # Reported once per key, no log spam across retries
        self.assertEqual(len(warns), 1, warns)


class TestCtxVarsIsInputOnly(_Base):
    """review #13 decision: `ctx.vars` = input variables, frozen at runtime.

    Built-ins live in `ctx.env` and step output in `ctx.steps` / `ctx.stages` -- the three
    have fixed roles; `ctx.vars` is not updated by register and cannot be overwritten either.
    """

    def test_ctx_vars_holds_only_inputs(self):
        eng = self._engine()
        run = eng.run_sync(_wf(PLAIN, "guard-plain"), {})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        tree = repos().contexts.tree(rid)
        # Only wf.vars (+ launch params); step output register / facts are not here
        self.assertEqual(set(tree["vars"]), {"app"})
        self.assertNotIn("version", tree["vars"], "facts output must not enter ctx.vars")
        self.assertNotIn("ver", tree["vars"], "register keys must not enter ctx.vars")
        # Output lives under steps
        self.assertIn("version", tree["steps"])
        self.assertIn("ver", tree["steps"])
        # Built-ins live in env
        self.assertIn("run_id", tree["env"])
        self.assertNotIn("run_id", tree["vars"])

    def test_ctx_vars_survives_overwrite_attempt(self):
        """After a blocked overwrite, ctx.vars still holds the declared value."""
        eng = self._engine()
        run = eng.run_sync(_wf(SHADOW, "guard-shadow"), {"env_name": "prod"})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        tree = repos().contexts.tree(rid)
        self.assertEqual(tree["vars"]["target"], "1.2.3")
        self.assertEqual(tree["vars"]["env_name"], "prod")
        self.assertEqual(tree["env"]["run_id"], rid)
        # The misbehaving step name appears only under steps and does not pollute vars
        self.assertIn("hijack_param", tree["steps"])
        self.assertNotIn("hijack_param", tree["vars"])


class TestRerunKeepsInputVars(_Base):
    def test_rerun_does_not_read_back_shadowed_value(self):
        """A rerun rebuilds the variable table from the DB; inputs follow the declared values.

        Even if the DB still holds an overwritten value written by an older version
        (historical run), the rerun must ignore it -- otherwise "correct on first run,
        polluted on rerun" is the hardest inconsistency to troubleshoot.
        """
        wf = _wf(SHADOW, "guard-shadow")
        eng = self._engine()
        run = eng.run_sync(wf, {"env_name": "prod"})
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "success", run.get("message"))

        # Force the overwritten value back into the DB to simulate data left by an older version
        repos().contexts.upsert_many(rid, "step", "a", "hijack_param", "success",
                                     99999, {"env_name": "POISONED"})
        self.assertEqual(repos().contexts.flat(rid).get("env_name"), "POISONED")

        self.assertTrue(eng.submit_rerun(wf, rid, "a", "show", {"env_name": "prod"}),
                        "Rerun submission failed")
        # Wait until show really reruns: before the rerun starts, the run status is still the
        # previous `success`, so it cannot be used as the signal.
        wait_until(lambda: _stdout(rid, "show") != "", timeout=25)
        wait_until(lambda: (repos().runs.get(rid) or {}).get("status") == "success",
                   timeout=25)
        out = _stdout(rid, "show")
        self.assertIn("target=[1.2.3]", out)
        self.assertIn(f"run_id=[{rid}]", out)
        self.assertIn("env=[prod]", out)
