"""Built-in context variables: `component` and `application_id`.

These two are run metadata, not user-supplied parameters:
- `component`: injected from the ledger on release (`ReleaseService` overrides the
  params with the ledger fields); a direct run or a schedule `kind=run` has no
  component concept, so it is **set to an empty string instead of being omitted**
- `application_id`: read back from the run row; the async execution thread has no
  request context

An empty string rather than a missing key keeps templating consistent: `{{ component }}`
is always "present, maybe empty" instead of "sometimes empty, sometimes undefined".
`ChainableUndefined` renders undefined as an empty string, so both look the same, but
`| default(...)` and `is defined` do not behave the same.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.repositories.contexts import BUILTIN_KEYS  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

WORKFLOW = """
name: ctx-builtin
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args:
          cmd: 'echo "comp=[{{ component }}] app={{ application_id }} run={{ run_id }}"'
        register: out
"""


class TestContextBuiltins(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(settings=SETTINGS, repos=repos())
        self.wf = load_workflow_file(write_workflow(WORKFLOW, name="ctx-builtin"))
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                repos().runs.delete(rid)
            except Exception:
                pass

    def _run(self, params=None):
        rid = self.engine.run_sync(self.wf, params or {})["id"]
        self._runs.append(rid)
        return rid

    def _tree(self, rid):
        return repos().contexts.tree(rid)

    def _stdout(self, rid):
        return (self._tree(rid)["steps"]["out"].get("stdout") or "").strip()

    # ------------------------------------------------------------------ cases

    def test_present_without_component(self):
        """component is an empty string on a direct run, not a missing key."""
        rid = self._run()
        out = self._stdout(rid)
        self.assertIn("comp=[]", out, f"actual output: {out}")
        self.assertIn("app=default", out)
        tree = self._tree(rid)
        self.assertEqual(tree["env"]["component"], "")
        self.assertEqual(tree["env"]["application_id"], "default")
        self.assertEqual(tree["env"]["workflow"], "ctx-builtin")
        self.assertTrue(tree["env"]["run_id"])
        # the flat view must expose them directly too
        flat = repos().contexts.flat(rid)
        self.assertEqual(flat.get("component"), "")
        self.assertEqual(flat.get("application_id"), "default")

    def test_component_from_params(self):
        """The release path writes the ledger field into params, the built-in reflects it."""
        rid = self._run({"component": "payment-api"})
        self.assertIn("comp=[payment-api]", self._stdout(rid))
        self.assertEqual(self._tree(rid)["env"]["component"], "payment-api")

    def test_builtins_win_over_vars_and_params(self):
        """Neither `wf.vars` nor the launch params may override built-in run metadata."""
        wf = load_workflow_file(write_workflow(
            WORKFLOW.replace("name: ctx-builtin", "name: ctx-builtin-override"),
            name="ctx-builtin-override"))
        # the workflow hardcodes a fake application_id
        wf.vars = {"application_id": "hacker", "component": "fake-comp"}
        rid = self.engine.run_sync(wf, {"application_id": "also-hacker"})["id"]
        self._runs.append(rid)
        env = self._tree(rid)["env"]
        self.assertEqual(env["application_id"], "default", "Built-in values must be written last")
        # component comes from params; none given here, so the fake wf.vars value must not apply
        self.assertEqual(env["component"], "", "wf.vars must not forge the component name")

    def test_tree_partition_matches_builtin_keys(self):
        """The `ctx.env` / `ctx.vars` split must match BUILTIN_KEYS.

        With two separate sets, adding a built-in value easily updates only one side —
        it shows up in the JSON but is classified wrongly.
        """
        rid = self._run({"version": "1.2.3"})
        tree = self._tree(rid)
        env_keys = set(tree["env"])
        self.assertEqual(env_keys, set(BUILTIN_KEYS), "The built-in key set drifted")
        var_keys = set(tree["vars"])
        self.assertFalse(var_keys & set(BUILTIN_KEYS), "Built-in values must not appear in ctx.vars")
        self.assertIn("version", var_keys, "Plain params still belong to vars")

    def test_rerun_keeps_builtins_and_original_now(self):
        """A rerun keeps the original started_at, component / application_id stay the same."""
        rid = self._run({"component": "payment-api"})
        before = self._tree(rid)["env"]

        self.engine.submit_rerun(self.wf, rid, "s", "show")
        for _ in range(200):
            if not self.engine.is_active(rid):
                break
            import time
            time.sleep(0.02)

        after = self._tree(rid)["env"]
        self.assertEqual(after["now"], before["now"],
                         "A rerun must reproduce the time of the original execution")
        self.assertEqual(after["component"], "payment-api")
        self.assertEqual(after["application_id"], "default")
        self.assertEqual(after["run_id"], rid)


if __name__ == "__main__":
    unittest.main()
