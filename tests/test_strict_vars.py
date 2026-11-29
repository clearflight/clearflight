"""Strict variables: undefined names, shadowed inputs and templated `when` fail loudly.

The three cases share one property: before 2.15.3 they "worked" and produced the wrong value
(empty string, dropped write, inverted condition). A wrong value that looks like a right one
costs a debugging session; an error with the suggested fix costs a minute.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight import templating  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_file  # noqa: E402

CTX = {
    "app_name": "demo",
    "base_version": "1.4.0",
    "go_prod": "false",
    "ver": {"next_version": "1.5.0"},
}


class TestUndefinedIsAnError(unittest.TestCase):
    def test_message_names_the_closest_key(self):
        with self.assertRaises(templating.UndefinedVariableError) as caught:
            templating.render_value("{{ app_nmae }}", CTX)
        message = str(caught.exception)
        self.assertIn("app_nmae", message)
        self.assertIn("app_name", message)

    def test_nested_key_is_suggested_too(self):
        """`{{ ver.next_verison }}` is as much a typo as a top-level one."""
        with self.assertRaises(templating.UndefinedVariableError) as caught:
            templating.render_value("{{ ver.next_verison }}", CTX)
        self.assertIn("next_version", str(caught.exception))

    def test_default_is_the_explicit_way_to_ask_for_empty(self):
        self.assertEqual(templating.render_value("{{ nope | default('') }}", CTX), "")
        self.assertEqual(templating.render_value("{{ nope | default('x') }}", CTX), "x")

    def test_is_defined_still_works(self):
        self.assertIs(templating.render_value("{{ nope is defined }}", CTX), False)
        self.assertIs(templating.render_value("{{ app_name is defined }}", CTX), True)

    def test_boolean_use_stays_falsy(self):
        """`{% if optional %}` must not explode -- only *using the value* is an error."""
        self.assertEqual(templating.render_value("{{ 'a' if nope else 'b' }}", CTX), "b")

    def test_indirection_still_renders(self):
        ctx = dict(CTX, staging="deploy/staging", deploy_root="deploy")
        self.assertEqual(templating.render_value("{{ deploy_root }}/x", ctx), "deploy/x")

    def test_failure_carries_no_stale_partial_output(self):
        with self.assertRaises(templating.UndefinedVariableError):
            templating.render_args({"msg": "prefix {{ nope }}"}, CTX)


class TestWhenRejectsTemplates(unittest.TestCase):
    def test_braces_are_rejected_with_the_working_form(self):
        with self.assertRaises(ValueError) as caught:
            templating.render_condition("{{ ver.next_version is defined }}", CTX)
        message = str(caught.exception)
        self.assertIn("plain expression", message)
        self.assertIn('when: "ver.next_version is defined"', message)

    def test_partial_braces_are_rejected_too(self):
        with self.assertRaises(ValueError):
            templating.render_condition("{{ app_name }} == 'demo'", CTX)

    def test_plain_expression_is_unaffected(self):
        self.assertIs(templating.render_condition("app_name == 'demo'", CTX), True)
        self.assertIs(templating.render_condition("ver.next_version is defined", CTX), True)

    def test_string_false_is_still_false(self):
        """`go_prod` is the string "false" here: `when` must treat it as false, not as truthy."""
        self.assertIs(templating.render_condition("go_prod|bool", CTX), False)


class TestSchemaRejectsShadowing(unittest.TestCase):
    def _reject(self, text: str, name: str, *needles: str) -> None:
        with self.assertRaises(WorkflowError) as caught:
            load_workflow_file(write_workflow(text, name=name))
        message = str(caught.exception)
        for needle in needles:
            self.assertIn(needle, message)

    def test_register_may_not_take_a_builtin(self):
        self._reject("""
name: clash-builtin
stages:
  - name: a
    steps:
      - {name: s, module: shell, args: {cmd: "echo hi"}, register: workspace}
""", "clash-builtin", "workspace")

    def test_set_fact_may_not_take_a_workflow_var(self):
        self._reject("""
name: clash-var
vars:
  version: "1.0.0"
stages:
  - name: a
    steps:
      - {name: s, module: set_fact, args: {version: "2.0.0"}}
""", "clash-var", "set_fact `version`")

    def test_tasks_level_set_fact_is_checked(self):
        self._reject("""
name: clash-task
vars:
  version: "1.0.0"
stages:
  - name: a
    steps:
      - name: s
        tasks:
          - {name: t, module: set_fact, args: {version: "2.0.0"}}
""", "clash-task", "set_fact `version`")

    def test_all_clashes_are_listed_at_once(self):
        with self.assertRaises(WorkflowError) as caught:
            load_workflow_file(write_workflow("""
name: clash-many
vars:
  version: "1.0.0"
stages:
  - name: a
    steps:
      - {name: one, module: set_fact, args: {version: "2.0.0"}, register: run_id}
""", name="clash-many"))
        message = str(caught.exception)
        self.assertIn("set_fact `version`", message)
        self.assertIn("register `run_id`", message)

    def test_set_fact_with_a_fresh_name_loads(self):
        wf = load_workflow_file(write_workflow("""
name: clash-ok
vars:
  base_version: "1.0.0"
stages:
  - name: a
    steps:
      - {name: s, module: set_fact, args: {version: "{{ base_version }}"}}
""", name="clash-ok"))
        self.assertEqual(len(wf.stages), 1)


class TestCrashDoesNotStrandTheRun(unittest.TestCase):
    """A template error must fail the step, not leave the run at `running` forever."""

    def test_run_terminates(self):
        wf = load_workflow_file(write_workflow("""
name: strict-crash
stages:
  - name: a
    steps:
      - name: boom
        module: debug
        args: {msg: "{{ no_such_thing }}"}
""", name="strict-crash"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.addCleanup(engine.shutdown, False)
        run = engine.run_sync(wf)
        rid = run["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self.assertEqual(run["status"], "failed", run.get("message"))
        rows = {r["name"]: r for r in repos().steps.list_by_run(rid)}
        self.assertEqual(rows["boom"]["status"], "failed")
        self.assertIn("crashed", rows["boom"].get("message") or "")


if __name__ == "__main__":
    unittest.main()
