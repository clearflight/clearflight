"""Manual gates with inputs: once step.inputs are submitted they are persisted and the step
is released, and they can be referenced per step.

Three layers covered:
- schema layer: StepInput spec validation + type coercion and rejection in
  validate_input_values
- DAO layer: inputs are persisted per (stage, step); the same key on different steps does
  not collide
- engine layer: a step declaring inputs always waits for submission; after submit_inputs the
  step gets its own values and downstream steps reference them via `{{ inputs.* }}`
- end to end: two steps each have a `version` field and each resolves to its own
"""
from __future__ import annotations

import unittest

from clearflight.engine import Engine, InputError
from clearflight.repositories.contexts import input_slot
from clearflight.schema import (InputValidationError, Step, StepInput, Workflow,
                                coerce_input_value, find_step_by_name, find_step,
                                step_input_to_dict, validate_input_values)
from clearflight.schema import load_workflow_file

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402


# Two steps declare a field with the same name, version -- proving per-step isolation and
# that references do not leak across steps.
# Note the r""" raw string: the YAML must receive `^\d+\.\d+\.\d+$`. A non-raw string would
# fold \\ into \ first, leaving one extra escape layer inside the YAML single quotes, and the
# regex would end up matching a literal backslash.
ISO_WF = r"""
name: inputs-iso
stages:
  - name: deploy
    steps:
      - name: confirm-release
        inputs:
          - key: version
            label: release version
            type: string
            required: true
            pattern: '^\d+\.\d+\.\d+$'
          - key: env
            type: choice
            choices: [staging, prod]
            default: staging
        module: command
        args:
          cmd: >-
            echo release={{ inputs['deploy/confirm-release'].version }}
            env={{ inputs['deploy/confirm-release'].env }}
      - name: record-release
        needs: [confirm-release]
        module: command
        args: { cmd: "echo recorded={{ inputs['deploy/confirm-release'].version }}" }
      - name: confirm-hotfix
        needs: [record-release]
        inputs:
          - key: version
            label: hotfix version
            type: string
            required: true
        module: command
        args:
          cmd: >-
            echo hotfix={{ inputs['deploy/confirm-hotfix'].version }}
            release={{ inputs['deploy/confirm-release'].version }}
"""

# A manual step without inputs: trigger_step still works
PLAIN_WF = """
name: inputs-plain
stages:
  - name: build
    steps:
      - name: gate
        module: command
        args: { cmd: "echo gate" }
        trigger: manual
"""


def _steps(run_id: str):
    return repos().steps.list_by_run(run_id)


def _status(run_id: str, name: str):
    for r in _steps(run_id):
        if r["name"] == name:
            return r["status"]
    return None


def _step_row(run_id: str, name: str):
    for r in _steps(run_id):
        if r["name"] == name:
            return r
    return None


class TestStepInputSchema(unittest.TestCase):
    def test_fields_and_defaults(self):
        wi = Workflow.model_validate({
            "name": "w",
            "stages": [{
                "name": "s",
                "steps": [{"name": "a", "module": "command", "inputs": [
                    {"key": "version", "type": "string"},
                    {"key": "env", "type": "choice", "choices": ["a", "b"]},
                    {"key": "skip", "type": "bool"},
                    {"key": "n", "type": "number", "required": True},
                ]}],
            }],
        })
        step = wi.stages[0].steps[0]
        self.assertEqual([i.key for i in step.inputs],
                         ["version", "env", "skip", "n"])
        self.assertEqual(step.inputs[0].effective_label(), "version")
        self.assertEqual(step.inputs[1].effective_default(), "a")
        self.assertIs(step.inputs[2].effective_default(), False)

    def test_invalid_key_rejected(self):
        with self.assertRaises(ValueError):
            StepInput(key="bad-key")
        with self.assertRaises(ValueError):
            StepInput(key="")

    def test_duplicate_key_rejected(self):
        with self.assertRaises(ValueError):
            Step.model_validate({
                "name": "a", "module": "command",
                "inputs": [{"key": "x"}, {"key": "x"}],
            })

    def test_choice_requires_choices(self):
        with self.assertRaises(ValueError):
            StepInput(key="x", type="choice")

    def test_pattern_only_for_string(self):
        with self.assertRaises(ValueError):
            StepInput(key="x", type="number", pattern="\\d+")
        with self.assertRaises(ValueError):
            StepInput(key="x", type="string", pattern="(")

    def test_default_must_be_in_choices(self):
        with self.assertRaises(ValueError):
            StepInput(key="x", type="choice", choices=["a"], default="b")


class TestStepInputRender(unittest.TestCase):
    """`step_input_to_dict` renders a string default against the run context.

    This is what pre-fills an approval form with a value computed earlier in the run; a
    literal default stays a literal, and a template that cannot be rendered degrades to
    "no default" so the gate never blocks on a missing value.
    """

    CTX = {
        "ctx": {
            "vars": {"app": "sample-app", "base_version": "2.1.0"},
            "steps": {"bump": {"next_version": "2.1.0", "status": "success"}},
        },
        "ver": {"next_version": "2.1.0"},
        "base_version": "2.1.0",
    }

    def test_literal_default_untouched(self):
        spec = step_input_to_dict(StepInput(key="env", type="choice",
                                            choices=["a", "b"], default="a"))
        self.assertEqual(spec["value"], "a")
        self.assertEqual(spec["default"], "a")

    def test_string_default_rendered_from_ctx_steps(self):
        spec = step_input_to_dict(StepInput(
            key="version", type="string", default="{{ ctx.steps.bump.next_version }}"),
            self.CTX)
        self.assertEqual(spec["value"], "2.1.0")
        self.assertEqual(spec["default"], "2.1.0")

    def test_string_default_rendered_from_flat_register(self):
        spec = step_input_to_dict(StepInput(
            key="version", type="string", default="{{ ver.next_version }}"), self.CTX)
        self.assertEqual(spec["value"], "2.1.0")

    def test_string_default_rendered_from_ctx_vars(self):
        spec = step_input_to_dict(StepInput(
            key="app", type="string", default="{{ ctx.vars.app }}"), self.CTX)
        self.assertEqual(spec["value"], "sample-app")

    def test_string_default_rendered_from_flat_var(self):
        spec = step_input_to_dict(StepInput(
            key="version", type="string", default="{{ base_version }}"), self.CTX)
        self.assertEqual(spec["value"], "2.1.0")

    def test_undefined_variable_degrades_to_no_default(self):
        spec = step_input_to_dict(StepInput(
            key="version", type="string", default="{{ missing }}"), self.CTX)
        self.assertIsNone(spec["default"])
        self.assertEqual(spec["value"], "")

    def test_without_ctx_template_stays_literal(self):
        spec = step_input_to_dict(StepInput(
            key="version", type="string", default="{{ ver.next_version }}"))
        self.assertEqual(spec["value"], "{{ ver.next_version }}")

    def test_non_string_defaults_untouched(self):
        spec = step_input_to_dict(StepInput(key="skip", type="bool", default=False))
        self.assertIs(spec["value"], False)
        spec = step_input_to_dict(StepInput(key="n", type="number", default=5))
        self.assertEqual(spec["value"], 5)


class TestInputValidation(unittest.TestCase):
    SPECS = [
        StepInput(key="version", type="string", required=True,
                  pattern=r"^\d+\.\d+\.\d+$"),
        StepInput(key="replicas", type="number"),
        StepInput(key="dry_run", type="bool", default=True),
        StepInput(key="env", type="choice", choices=["staging", "prod"]),
    ]

    def test_coerce_types(self):
        out = validate_input_values(self.SPECS, {
            "version": "1.2.3", "replicas": "5", "dry_run": "false", "env": "prod"})
        self.assertEqual(out["version"], "1.2.3")
        self.assertEqual(out["replicas"], 5)
        self.assertIsInstance(out["replicas"], int)
        self.assertIs(out["dry_run"], False)
        self.assertEqual(out["env"], "prod")

    def test_defaults_filled(self):
        out = validate_input_values(self.SPECS, {"version": "1.0.0"})
        self.assertIs(out["dry_run"], True)   # explicit default
        self.assertEqual(out["env"], "staging")  # choice takes the first entry
        self.assertIsNone(out["replicas"])    # number without default -> None

    def test_required_missing(self):
        with self.assertRaises(InputValidationError) as cm:
            validate_input_values(self.SPECS, {})
        self.assertIn("version", cm.exception.errors)

    def test_pattern_rejected(self):
        with self.assertRaises(InputValidationError) as cm:
            validate_input_values(self.SPECS, {"version": "abc"})
        self.assertIn("version", cm.exception.errors)

    def test_choice_rejected(self):
        with self.assertRaises(InputValidationError) as cm:
            validate_input_values(self.SPECS, {"version": "1.0.0", "env": "nope"})
        self.assertIn("env", cm.exception.errors)

    def test_unknown_key_rejected(self):
        with self.assertRaises(InputValidationError) as cm:
            validate_input_values(self.SPECS, {"version": "1.0.0", "zzz": "x"})
        self.assertIn("zzz", cm.exception.errors)

    def test_number_integer_stays_int(self):
        self.assertEqual(coerce_input_value(
            StepInput(key="n", type="number"), "7"), 7)
        self.assertEqual(coerce_input_value(
            StepInput(key="n", type="number"), "7.5"), 7.5)


class TestInputSlot(unittest.TestCase):
    def test_slot_name(self):
        self.assertEqual(input_slot("deploy", "confirm"), "deploy/confirm")
        self.assertEqual(input_slot("", "confirm"), "confirm")


class TestInputIsolationDao(unittest.TestCase):
    """The same key on two steps must never overwrite each other (core user requirement)."""

    def test_same_key_different_steps_isolated(self):
        ctx = repos().contexts
        run_id = "r-inputs-iso-1"
        repos().runs.create(run_id, "w", "/w.yml", {}, "local")

        ctx.save_inputs(run_id, "deploy", "confirm-release",
                        {"version": "1.2.3", "env": "prod"}, ctx.max_seq(run_id) + 1)
        ctx.save_inputs(run_id, "deploy", "confirm-hotfix",
                        {"version": "9.9.9"}, ctx.max_seq(run_id) + 1)

        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-release"),
                         {"version": "1.2.3", "env": "prod"})
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-hotfix"),
                         {"version": "9.9.9"})

        view = ctx.inputs_view(run_id)
        self.assertEqual(view["deploy/confirm-release"]["version"], "1.2.3")
        self.assertEqual(view["deploy/confirm-hotfix"]["version"], "9.9.9")
        self.assertEqual(view["confirm-release"]["version"], "1.2.3")
        self.assertEqual(view["confirm-hotfix"]["version"], "9.9.9")

    def test_resubmit_overwrites_in_place(self):
        ctx = repos().contexts
        run_id = "r-inputs-resubmit"
        repos().runs.create(run_id, "w", "/w.yml", {}, "local")
        ctx.save_inputs(run_id, "s", "a", {"v": "1"}, ctx.max_seq(run_id) + 1)
        ctx.save_inputs(run_id, "s", "a", {"v": "2"}, ctx.max_seq(run_id) + 1)
        self.assertEqual(ctx.inputs_by_step(run_id, "s", "a"), {"v": "2"})

    def test_flat_view_excludes_inputs(self):
        """Input values must not leak into the flat `{{ key }}` view (otherwise another step
        could pick them up by accident)."""
        ctx = repos().contexts
        run_id = "r-inputs-flat"
        repos().runs.create(run_id, "w", "/w.yml", {}, "local")
        ctx.init(run_id, {"version": "0.0.1"}, seq0=0)
        ctx.save_inputs(run_id, "s", "a", {"version": "1.2.3"}, ctx.max_seq(run_id) + 1)
        self.assertEqual(ctx.flat(run_id).get("version"), "0.0.1")
        self.assertEqual(ctx.tree(run_id)["inputs"]["a"]["version"], "1.2.3")

    def test_same_stage_required(self):
        from clearflight.repositories.contexts import ContextError
        ctx = repos().contexts
        with self.assertRaises(ContextError):
            ctx.save_inputs("r-x", "", "a", {"v": "1"}, 0)


class TestFindStep(unittest.TestCase):
    def test_find_step_unique(self):
        wf = load_workflow_file(write_workflow(ISO_WF, name="ifs"))
        self.assertIsNotNone(find_step(wf, "deploy", "confirm-release"))
        self.assertIsNone(find_step(wf, "deploy", "nope"))
        self.assertIsNone(find_step(wf, "nope", "confirm-release"))

    def test_find_by_name_ambiguous(self):
        wf = Workflow.model_validate({
            "name": "w",
            "stages": [
                {"name": "s1", "steps": [{"name": "dup", "module": "command"}]},
                {"name": "s2", "steps": [{"name": "dup", "module": "command"}]},
            ],
        })
        self.assertIsNone(find_step_by_name(wf, "dup"))  # ambiguous -> None


class TestInputsEngine(unittest.TestCase):
    def test_inputs_steps_run_without_gate_when_autofilled(self):
        """A step declaring inputs waits for submission even when nothing else is declared.

        The sibling steps declare no trigger and run straight away; the form gate is the only
        thing that stops the run, which is exactly what the declaration asks for.
        """
        wf = load_workflow_file(write_workflow(ISO_WF, name="inp-eng"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)

        wait_until(lambda: _status(run_id, "confirm-release") == "waiting", timeout=20)
        # downstream must not run before submission
        self.assertNotEqual(_status(run_id, "record-release"), "success")

        engine.submit_inputs(run_id, "deploy", "confirm-release",
                             {"version": "1.2.3", "env": "prod"})
        wait_until(lambda: _status(run_id, "confirm-hotfix") == "waiting", timeout=20)
        self.assertEqual(_status(run_id, "confirm-release"), "success")
        self.assertEqual(_status(run_id, "record-release"), "success")

        engine.submit_inputs(run_id, "deploy", "confirm-hotfix",
                             {"version": "9.9.9"})
        wait_until(lambda: not engine.is_active(run_id), timeout=30)

        self.assertEqual(repos().runs.get(run_id)["status"], "success")
        for name in ("confirm-release", "record-release", "confirm-hotfix"):
            self.assertEqual(_status(run_id, name), "success")

        # each step's version is persisted independently, not overwritten by the other
        ctx = repos().contexts
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-release"),
                         {"version": "1.2.3", "env": "prod"})
        self.assertEqual(ctx.inputs_by_step(run_id, "deploy", "confirm-hotfix"),
                         {"version": "9.9.9"})

        # the reference really rendered into args (the actual command shows up in args)
        release_row = _step_row(run_id, "confirm-release")
        self.assertIn("release=1.2.3", str(release_row["args"] or ""))
        self.assertIn("env=prod", str(release_row["args"] or ""))
        hotfix_row = _step_row(run_id, "confirm-hotfix")
        # the hotfix step references its own value (9.9.9) and the release version of the
        # previous step (1.2.3)
        self.assertIn("hotfix=9.9.9", str(hotfix_row["args"] or ""))
        self.assertIn("release=1.2.3", str(hotfix_row["args"] or ""))

    def test_trigger_rejected_for_step_with_inputs(self):
        wf = load_workflow_file(write_workflow(ISO_WF, name="inp-reject"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "confirm-release") == "waiting", timeout=20)
        # a step with inputs cannot be released by trigger alone without values
        self.assertFalse(engine.trigger_step(run_id, "deploy", "confirm-release"))
        engine.cancel(run_id)
        wait_until(lambda: not engine.is_active(run_id), timeout=30)

    def test_submit_invalid_values_rejected(self):
        wf = load_workflow_file(write_workflow(ISO_WF, name="inp-invalid"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "confirm-release") == "waiting", timeout=20)

        with self.assertRaises(InputError) as cm:
            engine.submit_inputs(run_id, "deploy", "confirm-release",
                                 {"version": "not-semver"})
        self.assertEqual(cm.exception.code, "invalid_values")
        self.assertIn("version", cm.exception.errors)
        # still not released after the rejection
        self.assertEqual(_status(run_id, "confirm-release"), "waiting")
        engine.cancel(run_id)
        wait_until(lambda: not engine.is_active(run_id), timeout=30)

    def test_submit_unknown_step(self):
        wf = load_workflow_file(write_workflow(ISO_WF, name="inp-nostep"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "confirm-release") == "waiting", timeout=20)
        with self.assertRaises(InputError) as cm:
            engine.submit_inputs(run_id, "deploy", "nope", {"version": "1.0.0"})
        self.assertEqual(cm.exception.code, "step_not_found")
        engine.cancel(run_id)
        wait_until(lambda: not engine.is_active(run_id), timeout=30)

    def test_no_inputs_step_rejects_submit(self):
        wf = load_workflow_file(write_workflow(PLAIN_WF, name="inp-plain"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "gate") == "waiting", timeout=20)
        with self.assertRaises(InputError) as cm:
            engine.submit_inputs(run_id, "build", "gate", {"x": "1"})
        self.assertEqual(cm.exception.code, "no_inputs")
        # an ordinary manual step is still released via trigger_step
        self.assertTrue(engine.trigger_step(run_id, "build", "gate"))
        wait_until(lambda: not engine.is_active(run_id), timeout=30)
        self.assertEqual(_status(run_id, "gate"), "success")

    def test_defaults_applied_on_submit(self):
        """Optional fields not submitted are filled with defaults, so the keys downstream
        references always exist."""
        wf = load_workflow_file(write_workflow(ISO_WF, name="inp-defaults"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        wait_until(lambda: _status(run_id, "confirm-release") == "waiting", timeout=20)
        out = engine.submit_inputs(run_id, "deploy", "confirm-release",
                                   {"version": "2.0.0"})
        self.assertEqual(out, {"version": "2.0.0", "env": "staging"})
        engine.cancel(run_id)
        wait_until(lambda: not engine.is_active(run_id), timeout=30)


if __name__ == "__main__":
    unittest.main()
