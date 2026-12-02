"""`tools:` in a workflow: what it declares, where it lands, and how it fails.

Four layers are pinned here, because each one can be wrong on its own:

* the schema rejects a name that cannot be referenced (`{{ tools.my-tool }}` is a subtraction)
  and a path that is not absolute (a relative path resolves against the run workspace);
* resolution renders `{{ var }}/bin/tool` and checks the result as the **step** user;
* the tool's directory is prepended to PATH, which is what makes `npm ci` able to spawn
  `node` -- substituting `{{ tools.npm }}` alone does not;
* a declared-but-missing tool fails the run at preflight, before any stage runs.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yaml  # noqa: E402

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.core import toolchain  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_dict  # noqa: E402


def _load(yaml_text: str):
    return load_workflow_dict(yaml.safe_load(yaml_text), source_path="inline.yml")


def _run_workflow(yaml_text: str) -> str:
    engine = Engine(settings=SETTINGS, repos=repos())
    wf = _load(yaml_text)
    return engine.run_sync(wf, {})["id"]


class TestDeclaration(unittest.TestCase):
    """Load-time shape checks: the ones that can be made without a variable table."""

    def test_absolute_path_is_accepted(self):
        wf = _load("""
name: t
tools:
  npm: /usr/local/node20/bin/npm
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertEqual(wf.tools, {"npm": "/usr/local/node20/bin/npm"})

    def test_relative_path_is_rejected_with_the_reason(self):
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: t
tools: {java: user/bin/java}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        message = str(ctx.exception)
        self.assertIn("absolute path", message)
        self.assertIn("working directory", message)

    def test_dashed_name_is_rejected(self):
        """Jinja reads `tools.my-tool` as `tools.my - tool`; refusing the name is kinder."""
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: t
tools: {my-tool: /usr/bin/npm}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertIn("must match", str(ctx.exception))

    def test_reserved_name_is_rejected(self):
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: t
tools: {path: /usr/bin/npm}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertIn("reserved", str(ctx.exception))

    def test_tilde_home_is_rejected(self):
        """A step's HOME is the run workspace, so `~/...` would point somewhere else."""
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: t
tools: {npm: "~/node/bin/npm"}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertIn("HOME", str(ctx.exception))

    def test_template_value_is_allowed_until_run_time(self):
        wf = _load("""
name: t
vars: {node_home: /usr/local/node20}
tools: {npm: "{{ node_home }}/bin/npm"}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertEqual(wf.tools["npm"], "{{ node_home }}/bin/npm")

    def test_a_var_named_tools_is_rejected(self):
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: t
vars: {tools: anything}
stages:
  - name: s
    steps: [{name: a, module: shell, args: {cmd: "true"}}]
""")
        self.assertIn("reserved", str(ctx.exception))


class TestHelpers(unittest.TestCase):
    def test_prepend_keeps_declaration_order_and_drops_duplicates(self):
        path = toolchain.prepend_path("/usr/bin:/bin", ["/opt/a/bin", "/opt/b/bin", "/usr/bin"])
        self.assertEqual(path, "/opt/a/bin:/opt/b/bin:/usr/bin:/bin")

    def test_prepend_survives_an_empty_base(self):
        self.assertEqual(toolchain.prepend_path("", ["/opt/a/bin"]), "/opt/a/bin")

    def test_tool_dirs_are_deduplicated(self):
        dirs = toolchain.tool_dirs({"node": "/opt/n/bin/node", "npm": "/opt/n/bin/npm",
                                    "java": "/opt/j/bin/java"})
        self.assertEqual(dirs, ["/opt/n/bin", "/opt/j/bin"])

    def test_check_executable_reports_a_missing_file(self):
        self.assertIn("does not exist", toolchain.check_executable("/nonexistent/nope"))

    def test_check_executable_reports_a_directory(self):
        self.assertIn("directory", toolchain.check_executable("/tmp"))

    def test_which_returns_an_absolute_path(self):
        path = toolchain.which("sh")
        self.assertTrue(path.startswith("/"), path)

    def test_probe_entries_carry_absolute_paths(self):
        for item in toolchain.probe():
            self.assertTrue(item["path"].startswith("/"), item)


class TestRunTime(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                repos().runs.delete(rid)
            except Exception:
                pass

    def _run(self, yaml_text: str) -> str:
        rid = self.engine.run_sync(_load(yaml_text), {})["id"]
        self._runs.append(rid)
        return rid

    def _stdout(self, rid: str, step: str = "show") -> str:
        tree = repos().contexts.tree(rid)
        return (tree["steps"][step].get("stdout") or "").strip()

    def test_template_renders_the_declared_path(self):
        rid = self._run("""
name: tools-render
tools: {sh: /bin/sh}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo "{{ tools.sh }}"'}
        register: out
""")
        self.assertEqual(self._stdout(rid), "/bin/sh")

    def test_tool_directory_is_prepended_to_path(self):
        rid = self._run("""
name: tools-path
tools: {sh: /bin/sh}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo "$PATH"'}
        register: out
""")
        self.assertTrue(self._stdout(rid).startswith("/bin:"), self._stdout(rid))

    def test_a_step_that_replaces_path_still_gets_the_tool_directory(self):
        """`PATH: /opt/foo/bin` assigns, it does not append -- the declaration survives anyway."""
        rid = self._run("""
name: tools-path-override
tools: {sh: /bin/sh}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        env: {PATH: /nonexistent}
        args: {cmd: 'echo "$PATH"'}
        register: out
""")
        self.assertEqual(self._stdout(rid), "/bin:/nonexistent")

    def test_a_template_valued_tool_resolves_from_vars(self):
        rid = self._run("""
name: tools-template
vars: {sh_dir: /bin}
tools: {sh: "{{ sh_dir }}/sh"}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo "{{ tools.sh }}"'}
        register: out
""")
        self.assertEqual(self._stdout(rid), "/bin/sh")

    def test_a_missing_tool_fails_the_run_before_any_step(self):
        rid = self._run("""
name: tools-missing
tools: {nope: /nonexistent/nope}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo reached'}
        register: out
""")
        run = repos().runs.get(rid)
        self.assertEqual(run["status"], "failed")
        self.assertIn("tool preflight failed", run["message"])
        self.assertIn("/nonexistent/nope", run["message"])
        tree = repos().contexts.tree(rid)
        self.assertFalse((tree["steps"].get("show") or {}).get("stdout"))

    def test_without_tools_the_behaviour_is_unchanged(self):
        rid = self._run("""
name: tools-absent
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo ok'}
        register: out
""")
        self.assertEqual(self._stdout(rid), "ok")

    def test_a_step_cannot_publish_a_tools_variable(self):
        """`tools` is resolved by the run; a step publishing it is refused at load time."""
        with self.assertRaises(WorkflowError) as ctx:
            _load("""
name: tools-protected
tools: {sh: /bin/sh}
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args: {cmd: 'echo hi'}
        outputs: {tools: hijacked}
        register: out
""")
        self.assertIn("outputs `tools`", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
