"""Smoke tests: schema validation / template rendering / built-in executor / engine state
machine / artifact collection.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import TMP, repos, write_workflow  # noqa: E402

from clearflight import artifacts as artifacts_mod  # noqa: E402
from clearflight import backend_local, logstore, templating  # noqa: E402
from clearflight.engine import Engine, topo_sort  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_dict, load_workflow_file  # noqa: E402


class TestSchema(unittest.TestCase):
    def test_valid(self):
        wf = load_workflow_dict({
            "name": "t", "stages": [
                {"name": "a", "steps": [{"name": "s1", "module": "command", "args": {"cmd": "echo"}}]},
                {"name": "b", "needs": ["a"], "steps": [{"name": "s2", "module": "debug"}]},
            ]
        })
        self.assertEqual(len(wf.stages), 2)
        self.assertEqual(wf.total_steps, 2)

    def test_duplicate_stage(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict({"name": "t", "stages": [
                {"name": "a", "steps": [{"name": "s", "module": "debug"}]},
                {"name": "a", "steps": [{"name": "s", "module": "debug"}]},
            ]})

    def test_cycle(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict({"name": "t", "stages": [
                {"name": "a", "needs": ["b"], "steps": [{"name": "s", "module": "debug"}]},
                {"name": "b", "needs": ["a"], "steps": [{"name": "s", "module": "debug"}]},
            ]})

    def test_module_or_playbook(self):
        with self.assertRaises(WorkflowError):
            load_workflow_dict({"name": "t", "stages": [
                {"name": "a", "steps": [{"name": "s"}]}]})

    def test_topo_sort(self):
        wf = load_workflow_dict({"name": "t", "stages": [
            {"name": "c", "needs": ["b"], "steps": [{"name": "s", "module": "debug"}]},
            {"name": "b", "needs": ["a"], "steps": [{"name": "s", "module": "debug"}]},
            {"name": "a", "steps": [{"name": "s", "module": "debug"}]},
        ]})
        self.assertEqual([s.name for s in topo_sort(wf)], ["a", "b", "c"])


class TestTemplating(unittest.TestCase):
    def test_nested_render(self):
        ctx = {"repo_url": "{{ install_home }}/examples", "install_home": "/opt/clearflight"}
        self.assertEqual(templating.render_value("{{ repo_url }}", ctx), "/opt/clearflight/examples")

    def test_condition(self):
        self.assertTrue(templating.render_condition("x == 1", {"x": 1}))
        self.assertFalse(templating.render_condition("x == 2", {"x": 1}))
        self.assertTrue(templating.render_condition("always()", {}))
        self.assertTrue(templating.render_condition("v is defined", {"v": 1}))
        self.assertFalse(templating.render_condition("v is defined", {}))

    def test_free_form_args(self):
        self.assertEqual(templating.to_module_args({"cmd": "echo hi"}, "command"), "echo hi")
        self.assertEqual(templating.to_module_args(
            {"cmd": "ls", "chdir": "/tmp"}, "command"), "ls chdir=/tmp")
        self.assertEqual(templating.to_module_args({"path": "/tmp"}, "stat"), "path=/tmp")

    def test_parse_kv(self):
        self.assertEqual(templating.parse_kv("echo hello"), {"_raw_params": "echo hello"})
        self.assertEqual(templating.parse_kv("a=1 b=2")["a"], 1)


class TestLocalBackend(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="af-ws-")
        self.ctx = backend_local.ExecContext(run_id="test-run", workspace=self.ws)

    def test_command(self):
        r = backend_local.execute("command", {"cmd": "echo hello"}, self.ctx)
        self.assertFalse(r.failed)
        self.assertIn("hello", r.stdout)

    def test_shell_pipeline(self):
        r = backend_local.execute("shell", {"cmd": "echo a && echo b"}, self.ctx)
        self.assertFalse(r.failed)
        self.assertEqual(r.stdout.strip(), "a\nb")

    def test_command_failure(self):
        r = backend_local.execute("command", {"cmd": "false"}, self.ctx)
        self.assertTrue(r.failed)
        self.assertEqual(r.rc, 1)

    def test_file_and_stat(self):
        backend_local.execute("file", {"path": "d1", "state": "directory"}, self.ctx)
        r = backend_local.execute("stat", {"path": "d1"}, self.ctx)
        self.assertTrue(r.data["stat"]["exists"])
        self.assertTrue(r.data["stat"]["isdir"])

    def test_copy_and_find(self):
        backend_local.execute("copy", {"dest": "d1/a.txt", "content": "hi"}, self.ctx)
        r = backend_local.execute("find", {"paths": "d1", "patterns": "*.txt"}, self.ctx)
        self.assertEqual(r.data["matched"], 1)

    def test_path_policy_blocks_outside_roots(self):
        """Module file paths must stay inside the allow-list: absolute paths / .. traversal
        are always rejected."""
        # absolute path out of bounds (read)
        r = backend_local.execute("stat", {"path": "/etc/passwd"}, self.ctx)
        self.assertTrue(r.failed)
        self.assertIn("Path traversal", r.msg)
        # absolute path out of bounds (write)
        r = backend_local.execute("copy", {"dest": "/af_denied_test.txt", "content": "x"}, self.ctx)
        self.assertTrue(r.failed)
        self.assertIn("Path traversal", r.msg)
        # escape the workspace via ../
        r = backend_local.execute("copy", {"dest": "../../af_denied_escape.txt", "content": "x"},
                                  self.ctx)
        self.assertTrue(r.failed)
        self.assertIn("Path traversal", r.msg)

    def test_set_fact_and_debug(self):
        r = backend_local.execute("set_fact", {"my_var": "abc"}, self.ctx)
        self.assertEqual(r.data["ansible_facts"]["my_var"], "abc")
        d = backend_local.execute("debug", {"msg": "printed"}, self.ctx)
        self.assertIn("printed", d.stdout)

    def test_unsupported_module(self):
        r = backend_local.execute("no_such_module", {}, self.ctx)
        self.assertTrue(r.failed)
        self.assertIn("does not support module", r.msg)


class TestEngine(unittest.TestCase):
    def _write(self, text: str) -> str:
        return write_workflow(text)

    def test_pipeline_status_and_artifacts(self):
        yml = """
name: mini
vars: {who: world}
stages:
  - name: build
    steps:
      - name: make
        module: copy
        args: {dest: "out/hello.txt", content: "hello {{ who }}"}
        register: made
      - name: check
        module: stat
        needs: [make]
        args: {path: "out/hello.txt"}
    artifacts: ["out/*.txt"]
  - name: test
    needs: [build]
    when: "build_status == 'success'"
    steps:
      - name: grep
        module: command
        args: {cmd: "grep -q hello out/hello.txt"}
  - name: never
    needs: [test]
    when: "false"
    steps:
      - {name: nope, module: debug, args: {msg: x}}
"""
        wf = load_workflow_file(self._write(yml))
        engine = Engine(backend="local")
        run = engine.run_sync(wf, {})
        self.assertEqual(run["status"], "success")

        stages = {s["name"]: s for s in repos().stages.list_by_run(run["id"])}
        self.assertEqual(stages["build"]["status"], "success")
        self.assertEqual(stages["test"]["status"], "success")
        self.assertEqual(stages["never"]["status"], "skipped")

        names = [a["name"] for a in repos().artifacts.list_by_run(run["id"])]
        self.assertIn("out/hello.txt", names)
        self.assertTrue(logstore.read_all(run["id"]))

    def test_failure_cascade(self):
        yml = """
name: mini-fail
on_failure: [notify]
stages:
  - name: build
    steps:
      - {name: boom, module: command, args: {cmd: "false"}}
      - {name: after, module: debug, needs: [boom], args: {msg: hi}}
  - name: deploy
    needs: [build]
    steps:
      - {name: d, module: debug, args: {msg: hi}}
  - name: notify
    steps:
      - {name: alert, module: debug, args: {msg: "alerted"}}
"""
        wf = load_workflow_file(self._write(yml))
        engine = Engine(backend="local")
        run = engine.run_sync(wf, {})
        self.assertEqual(run["status"], "failed")
        stages = {s["name"]: s for s in repos().stages.list_by_run(run["id"])}
        for s in stages.values():
            s["steps"] = repos().steps.list_by_stage(s["id"])
        self.assertEqual(stages["build"]["status"], "failed")
        self.assertEqual(stages["deploy"]["status"], "skipped")
        self.assertEqual(stages["notify"]["status"], "success")
        steps = {s["name"]: s["status"] for s in stages["build"]["steps"]}
        self.assertEqual(steps["boom"], "failed")
        self.assertEqual(steps["after"], "skipped")

    def test_retry_then_success(self):
        marker = Path(TMP) / "flaky-marker"
        if marker.exists():
            marker.unlink()
        yml = f"""
name: retry
stages:
  - name: build
    steps:
      - name: flaky
        module: shell
        args:
          cmd: "test -f {marker} || (touch {marker} && exit 1)"
        retries: 3
        retry_delay: 0
"""
        wf = load_workflow_file(self._write(yml))
        engine = Engine(backend="local")
        run = engine.run_sync(wf, {})
        self.assertEqual(run["status"], "success")
        step = repos().steps.list_by_stage(repos().stages.list_by_run(run["id"])[0]["id"])[0]
        self.assertEqual(step["attempt"], 2)


class TestArtifacts(unittest.TestCase):
    def test_collect_and_path_safety(self):
        ws = Path(tempfile.mkdtemp(prefix="af-ws-"))
        (ws / "dist").mkdir()
        (ws / "dist" / "a.txt").write_text("x" * 10, encoding="utf-8")
        run_id = "art-test"
        repos().runs.create(run_id, "art", "", {}, "local")
        repos().stages.create("s1", run_id, "build", "Build", 0)
        repos().steps.create("st1", run_id, "s1", "make", "debug", {}, 0)
        saved = artifacts_mod.collect(run_id, "s1", "st1", ["dist/*.txt"], str(ws), "s1/st1")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["name"], "dist/a.txt")
        f = artifacts_mod.artifact_file(run_id, saved[0]["rel_path"])
        self.assertTrue(f.exists())
        with self.assertRaises(Exception):
            artifacts_mod.artifact_file(run_id, "../../etc/passwd")


if __name__ == "__main__":
    unittest.main(verbosity=2)
