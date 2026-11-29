"""Multi-module composition (`tasks`): sequential execution, `when` skipping, ignore_errors
tolerance, abort on failure, single-task compatibility, schema validation."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_dict, load_workflow_file  # noqa: E402


def _run(text: str, name: str):
    wf = load_workflow_file(write_workflow(text, name=name))
    eng = Engine(backend="local", settings=SETTINGS, repos=repos())
    run = eng.run_sync(wf)
    eng.shutdown()
    return run


class TestTasks(unittest.TestCase):
    def test_tasks_sequential_and_artifacts(self):
        run = _run("""
name: t-seq
trigger: auto
stages:
  - name: build
    steps:
      - name: s
        tasks:
          - {name: init, module: shell, args: {cmd: "mkdir -p out"}}
          - {name: write, module: shell, args: {cmd: "echo data > out/f.txt"}}
          - {name: verify, module: stat, args: {path: "out/f.txt"}}
        artifacts: ["out/*.txt"]
""", "t-seq")
        self.assertEqual(run["status"], "success", run.get("message"))
        arts = repos().artifacts.list_by_run(run["id"])
        self.assertTrue(any("f.txt" in a["rel_path"] for a in arts))

    def test_task_when_skip_and_ignore_errors(self):
        run = _run("""
name: t-cond
trigger: auto
stages:
  - name: build
    steps:
      - name: s
        tasks:
          - {name: skipped, module: shell, args: {cmd: "echo NO"}, when: "false"}
          - {name: tolerate, module: shell, args: {cmd: "exit 3"}, ignore_errors: true}
          - {name: done, module: shell, args: {cmd: "echo OK"}}
""", "t-cond")
        self.assertEqual(run["status"], "success", run.get("message"))

    def test_task_failure_stops_step(self):
        run = _run("""
name: t-fail
trigger: auto
stages:
  - name: build
    steps:
      - name: s
        tasks:
          - {name: boom, module: shell, args: {cmd: "exit 1"}}
          - {name: never, module: shell, args: {cmd: "echo NEVER"}}
""", "t-fail")
        self.assertEqual(run["status"], "failed")
        # after the failure no further task runs: step.result_json.tasks only holds boom
        step = repos().steps.list_by_run(run["id"])[0]
        self.assertEqual(step["status"], "failed")
        tasks = (step.get("result") or {}).get("tasks")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["name"], "boom")

    def test_single_module_shorthand_register_compatible(self):
        run = _run("""
name: t-short
trigger: auto
stages:
  - name: build
    steps:
      - name: gen
        module: shell
        args: {cmd: "echo hello"}
        register: out
""", "t-short")
        self.assertEqual(run["status"], "success", run.get("message"))
        # single-module shorthand keeps register semantics: {{ out.stdout }} still works
        ctx = repos().contexts.tree(run["id"])
        self.assertIn("hello", str(ctx.get("steps", {}).get("gen", {}).get("stdout", "")))

    def test_multi_task_module_label(self):
        run = _run("""
name: t-label
trigger: auto
stages:
  - name: build
    steps:
      - name: s
        tasks:
          - {name: a1, module: shell, args: {cmd: "echo 1"}}
          - {name: b2, module: shell, args: {cmd: "echo 2"}}
""", "t-label")
        self.assertEqual(run["status"], "success")
        step = repos().steps.list_by_run(run["id"])[0]
        self.assertIn("+", step["module"])  # multi-task column joins task names with +

    def test_schema_tasks_conflict_with_module(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict({
                "name": "x", "stages": [{"name": "s", "steps": [
                    {"name": "a", "module": "shell",
                     "tasks": [{"module": "shell"}]}]}],
            })

    def test_schema_tasks_require_module_or_playbook(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict({
                "name": "x", "stages": [{"name": "s", "steps": [
                    {"name": "a", "tasks": [{"args": {"cmd": "x"}}]}]}],
            })


class TestChdirInjection(unittest.TestCase):
    """The ansible backend injects chdir=workspace for shell/command/raw/script, so relative
    paths line up across multiple tasks within one step."""

    def _inject(self, module, args, workspace="/ws/run1"):
        from clearflight.backend_ansible import _inject_chdir
        from clearflight.backend_local import ExecContext
        ctx = ExecContext(run_id="r1", workspace=workspace)
        d = dict(args)
        _inject_chdir(module, d, ctx)
        return d

    def test_injects_chdir_for_shell_modules(self):
        for mod in ("shell", "command", "raw", "script", "ansible.builtin.shell"):
            self.assertEqual(self._inject(mod, {"cmd": "echo hi"})["chdir"], "/ws/run1")

    def test_preserves_explicit_chdir(self):
        d = self._inject("shell", {"cmd": "echo hi", "chdir": "/elsewhere"})
        self.assertEqual(d["chdir"], "/elsewhere")

    def test_skips_non_chdir_modules(self):
        self.assertNotIn("chdir", self._inject("stat", {"path": "x"}))
        self.assertNotIn("chdir", self._inject("copy", {"dest": "x"}))

    def test_skips_when_no_workspace(self):
        self.assertNotIn("chdir", self._inject("shell", {"cmd": "echo hi"}, workspace=""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
