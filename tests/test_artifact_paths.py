"""An artifact prefix that escapes the run's artifacts dir is refused before anything is
written.

`prefix` is a stage name, and `artifacts/<run>/../../x` used to be a valid destination:
`mkdir(parents=True)` created it and `copy2` filled it, with the rejection only arriving
later when the row was inserted -- a file outside the run, pointed at by nothing. The fix
has two layers: the schema refuses such a stage name at load time, and `collect` refuses
the prefix before its first `mkdir` (that layer also covers callers and old files).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight import artifacts as artifacts_mod  # noqa: E402
from clearflight.schema import Stage, Step, load_workflow_file  # noqa: E402

RUN = "run-artifact-prefix"


def _ws() -> Path:
    ws = Path(SETTINGS.workspace_dir(RUN))
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "out.txt").write_text("hello", encoding="utf-8")
    return ws


class TestCollectPrefixGuard(unittest.TestCase):
    def setUp(self):
        self.ws = _ws()
        # The successful cases insert an `artifacts` row, which has a run foreign key; the
        # rejection cases bail out before that, so this row is only needed for the happy path.
        repos().runs.create(RUN, "artifact-prefix", "", {}, "local")
        self.root = Path(SETTINGS.artifacts_dir(RUN))
        self.outside = self.root.parent.parent / "evil-escape"
        shutil.rmtree(self.outside, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.outside, ignore_errors=True)
        shutil.rmtree(self.ws, ignore_errors=True)
        try:
            repos().runs.delete(RUN)
        except Exception:  # noqa: BLE001 - cleanup must not mask a failure
            pass

    def _collect(self, prefix):
        # No step id: the successful cases would need a `step_runs` row for the foreign key,
        # and the prefix guard does not depend on either id.
        return artifacts_mod.collect(RUN, None, None, ["out.txt"], str(self.ws),
                                     prefix=prefix, repos=repos(), settings=SETTINGS)

    def test_traversal_prefix_is_refused(self):
        with self.assertRaises(artifacts_mod.ArtifactPathError):
            self._collect("../../evil-escape")

    def test_nothing_is_created_outside_the_artifacts_root(self):
        """The whole point: refusal happens before mkdir + copy, so the batch leaves nothing."""
        with self.assertRaises(artifacts_mod.ArtifactPathError):
            self._collect("../../evil-escape")
        self.assertFalse(self.outside.exists(), f"{self.outside} was created")
        self.assertFalse((self.root / ".." / "evil-escape").exists())

    def test_nested_traversal_is_refused(self):
        with self.assertRaises(artifacts_mod.ArtifactPathError):
            self._collect("a/../../evil-escape")

    def test_absolute_prefix_is_refused(self):
        with self.assertRaises(artifacts_mod.ArtifactPathError):
            self._collect(str(self.outside))

    def test_a_plain_prefix_still_collects(self):
        """The guard must not cost the normal case: a stage name is a plain directory."""
        rows = self._collect("build")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "build/out.txt")
        self.assertTrue((self.root / "build" / "out.txt").is_file())

    def test_empty_prefix_collects_at_the_root(self):
        rows = self._collect("")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "out.txt")


BAD_NAMES = ["../../evil-escape", "a/b", "/abs", "..", ".", "", " build", "build ", "a\\b",
             "a\x00b"]


class TestStageNameValidation(unittest.TestCase):
    def test_path_like_names_are_rejected_at_load_time(self):
        for name in BAD_NAMES:
            with self.subTest(name=name):
                with self.assertRaises(Exception) as ctx:
                    Stage(name=name, steps=[{"name": "s", "module": "debug",
                                             "args": {"msg": "x"}}])
                self.assertIn("plain identifier", str(ctx.exception))

    def test_plain_names_still_load(self):
        for name in ("build", "build-2", "ünïcode-stage", "a_b.c"):
            with self.subTest(name=name):
                stage = Stage(name=name, steps=[{"name": "s", "module": "debug",
                                                 "args": {"msg": "x"}}])
                self.assertEqual(stage.name, name)

    def test_display_is_free_form(self):
        """`display` is what a human reads and never becomes a path -- it stays unrestricted."""
        stage = Stage(name="build", display="../../ünïcode / ünïcode",
                      steps=[{"name": "s", "module": "debug", "args": {"msg": "x"}}])
        self.assertEqual(stage.display, "../../ünïcode / ünïcode")

    def test_workflow_file_with_a_traversing_stage_never_loads(self):
        text = """
name: evil
stages:
  - name: ../../evil-escape
    steps:
      - {name: s, module: debug, args: {msg: x}}
"""
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(text)
            path = fh.name
        try:
            with self.assertRaises(Exception) as ctx:
                load_workflow_file(path)
            self.assertIn("plain identifier", str(ctx.exception))
        finally:
            Path(path).unlink(missing_ok=True)


class TestStepNameValidation(unittest.TestCase):
    """The same rule as stages: a step name is half of every `stage/step` key.

    3.2.0 shipped the stage half only, so `steps: [{name: ../../pwn}]` still reported
    `valid: true` -- the review called it out as one missing call site.
    """

    def test_path_like_step_names_are_rejected_at_load_time(self):
        for name in BAD_NAMES:
            with self.subTest(name=name):
                with self.assertRaises(Exception) as ctx:
                    Step(name=name, module="debug", args={"msg": "x"})
                self.assertIn("plain identifier", str(ctx.exception))
                self.assertIn("Step name", str(ctx.exception))

    def test_plain_step_names_still_load(self):
        for name in ("compile", "run-tests", "构建", "a_b.c", "build the app"):
            with self.subTest(name=name):
                self.assertEqual(Step(name=name, module="debug").name, name)

    def test_a_workflow_with_a_traversing_step_name_never_loads(self):
        text = """
name: evil-step
stages:
  - name: build
    steps:
      - {name: ../../pwn, module: debug, args: {msg: x}}
"""
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(text)
            path = fh.name
        try:
            with self.assertRaises(Exception) as ctx:
                load_workflow_file(path)
            self.assertIn("Step name", str(ctx.exception))
        finally:
            Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
