"""One way to do each thing: `outputs`, named artifacts, `ctx.run`.

Three cases where 2.15 had two (or more) spellings for one idea:

* `register` (whole module result) vs a second `set_fact` step (a few derived values) ->
  `outputs`, which can also read this step's own `register`.
* an artifact you can only see in the UI vs a path everyone re-derives in the next step ->
  `artifacts: [{name, path}]` and `{{ artifacts.<stage>.<name> }}`.
* `ctx.env` (run metadata) sitting next to `env:` (child-process environment) -> `ctx.run`,
  with `ctx.env` kept as a deprecated alias until 3.0.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.logstore import read_all  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_file  # noqa: E402

OUTPUTS = """
name: outputs-demo
vars:
  base: "2.0.0"
stages:
  - name: build
    steps:
      - name: emit
        module: set_fact
        args: {tag: "rc1"}
        register: fact
        outputs:
          release: "{{ base }}-{{ fact.ansible_facts.tag }}"
          banner: "{{ run_id }}"
      - name: show
        needs: [emit]
        module: assert
        args:
          that: "release == '2.0.0-rc1'"
          fail_msg: "outputs did not reach the next step"
      - name: check_banner
        needs: [emit]
        module: assert
        args:
          that: "banner == run_id"
          fail_msg: "an outputs value may reference a built-in"
"""

CLASH = """
name: outputs-clash
vars:
  release: "1.0.0"
stages:
  - name: build
    steps:
      - name: emit
        module: debug
        args: {msg: hi}
        outputs:
          release: "2.0.0"
"""

NAMED = """
name: named-artifacts
stages:
  - name: build
    steps:
      - name: pack
        module: shell
        args:
          cmd: "mkdir -p dist && echo hello > dist/app.tar.gz && echo log > dist/build.log"
        artifacts:
          - name: package
            path: dist/*.tar.gz
          - "dist/*.log"
      - name: use
        needs: [pack]
        module: assert
        args:
          that: "artifacts.build.package | first | basename == 'app.tar.gz'"
          fail_msg: "{{ artifacts.build.package }}"
      - name: unnamed_is_not_exposed
        needs: [pack]
        module: debug
        args: {msg: "{{ artifacts.build.get('build.log', 'absent') }}"}
"""

RERUN = """
name: rerun-artifacts
stages:
  - name: build
    steps:
      - name: pack
        module: shell
        args:
          cmd: "mkdir -p dist && echo hello > dist/a.txt"
    artifacts:
      - name: bundle
        path: "dist/*.txt"
  - name: use
    needs: [build]
    steps:
      - name: show
        module: assert
        args:
          that: "artifacts.build.bundle | length > 0"
          fail_msg: "the named artifact was not rebuilt after the rerun"
"""

CTX_ALIAS = """
name: ctx-alias
stages:
  - name: one
    steps:
      - name: old
        module: debug
        args: {msg: "{{ ctx.env.run_id }}"}
      - name: new
        module: debug
        args: {msg: "{{ ctx.run.run_id }}"}
"""


class _Case(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                self.engine.repos.runs.delete(rid)
            except Exception:  # noqa: BLE001 - cleanup must not mask a failure
                pass
        self.engine.shutdown()

    def _run(self, text, name=""):
        wf = load_workflow_file(write_workflow(text, name=name))
        run = self.engine.run_sync(wf)
        self._runs.append(run["id"])
        return run

    def _logs(self, rid):
        return " ".join((r.get("message") or "") for r in read_all(rid))


class TestOutputs(_Case):
    def test_outputs_reach_the_next_step(self):
        run = self._run(OUTPUTS, name="outputs")
        self.assertEqual(run["status"], "success", run.get("message"))

    def test_outputs_is_rejected_when_it_would_be_dropped(self):
        """Same rule as register / set_fact: writing a name the run already owns is an error."""
        with self.assertRaises(WorkflowError) as caught:
            load_workflow_file(write_workflow(CLASH, name="outputs-clash"))
        message = str(caught.exception)
        self.assertIn("outputs `release`", message)
        self.assertIn("build/emit", message)


class TestNamedArtifacts(_Case):
    def test_a_named_artifact_is_a_handle_for_later_steps(self):
        run = self._run(NAMED, name="named")
        self.assertEqual(run["status"], "success", run.get("message"))

    def test_unnamed_artifacts_are_still_collected(self):
        run = self._run(NAMED, name="named-2")
        rid = run["id"]
        names = [a["name"] for a in repos().artifacts.list_by_run(rid)]
        self.assertTrue(any(n.endswith("build.log") for n in names),
                        f"the unnamed glob must still be collected, got {names}")
        labels = {a["label"] for a in repos().artifacts.list_by_run(rid)}
        self.assertIn("package", labels, "the named entry must carry its label")
        self.assertIn("", labels, "the unnamed entry keeps an empty label")

    def test_duplicate_names_are_rejected(self):
        bad = NAMED.replace("- name: package\n            path: dist/*.tar.gz",
                            "- name: package\n            path: dist/*.tar.gz\n"
                            "          - name: package\n            path: dist/*.log")
        with self.assertRaises(WorkflowError) as caught:
            load_workflow_file(write_workflow(bad, name="dup-label"))
        self.assertIn("Duplicate artifact name", str(caught.exception))

    def test_a_spec_without_a_path_is_rejected(self):
        bad = NAMED.replace("          - name: package\n            path: dist/*.tar.gz",
                            "          - name: package")
        with self.assertRaises(WorkflowError):
            load_workflow_file(write_workflow(bad, name="no-path"))


class TestRerun(_Case):
    def test_named_artifacts_are_rebuilt_for_a_rerun(self):
        """The handle comes from the artifact rows, not memory: a rerun starts a new process."""
        from _harness import wait_until

        run = self._run(RERUN, name="rerun-arts")
        self.assertEqual(run["status"], "success", run.get("message"))
        rid = run["id"]
        self.assertIn("bundle", repos().contexts.artifact_view(rid).get("build", {}))

        ok = self.engine.submit_rerun(load_workflow_file(write_workflow(RERUN, name="r2")),
                                      rid, "build", "pack")
        self.assertTrue(ok)
        wait_until(lambda: not self.engine.is_active(rid), timeout=40)
        self.assertEqual(repos().runs.get(rid)["status"], "success")
        self.assertIn("bundle", repos().contexts.artifact_view(rid).get("build", {}))


class TestCtxRun(_Case):
    def test_run_and_env_hold_the_same_metadata(self):
        run = self._run(CTX_ALIAS, name="ctx-alias")
        self.assertEqual(run["status"], "success", run.get("message"))
        tree = repos().contexts.tree(run["id"])
        self.assertEqual(tree["run"], tree["env"])
        self.assertIn("run_id", tree["run"])
        self.assertIsNot(tree["run"], tree["env"], "two dicts, not one shared object")

    def test_using_the_old_name_warns_once(self):
        run = self._run(CTX_ALIAS, name="ctx-alias-2")
        logs = self._logs(run["id"])
        self.assertEqual(logs.count("`ctx.env` is deprecated"), 1,
                         f"expected exactly one deprecation line, got: {logs}")
        self.assertIn("ctx.run", logs)

    def test_a_new_style_workflow_does_not_warn(self):
        run = self._run(CTX_ALIAS.replace("ctx.env.run_id", "ctx.run.run_id"), name="no-warn")
        self.assertNotIn("deprecated", self._logs(run["id"]))


if __name__ == "__main__":
    unittest.main()
