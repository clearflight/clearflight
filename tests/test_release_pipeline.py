"""Guard tests for the standard release pipeline.

`examples/ci.release-pipeline.yml` is the default release skeleton used by components, and the
frontend table also lays out its headers by the build -> deployment -> test -> release ->
post-release stage names. If someone renames a stage or reshuffles the order, this must fail
immediately instead of waiting for empty columns to show up in the UI.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

from clearflight.components import load_component_dict  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

#: Stage order of the standard release pipeline (deploy before verify: deploy to the target
#: environment first, then accept it)
STANDARD_STAGES = ["build", "deployment", "test", "release", "post-release"]

WF_PATH = ROOT / "examples" / "ci.release-pipeline.yml"

#: The sample component the docs describe: one workflow bound twice by env label. It used to be
#: `components/sample-app.yml`; no example components are shipped any more, so the yml lives with
#: the test that guards its shape rather than on disk.
SAMPLE_APP_YML = """\
name: sample-app
display: Sample application
description: The standard release flow build -> deploy -> verify -> release -> after release
repo: https://example.com/git/sample-app.git
owner: platform
tags: [demo, service]
default_version: "1.0.0"

pipelines:
  - name: release-pipeline
    env: staging
    display: Staging release
    params:
      deploy_target: staging
  - name: release-pipeline
    env: prod
    display: Production release
    params:
      deploy_target: prod
"""


def _workflow_names() -> set:
    """Every loadable workflow name under examples/ (what the workflows page lists)."""
    names = set()
    for p in sorted((ROOT / "examples").glob("*.yml")):
        try:
            names.add(load_workflow_file(p).name)
        except Exception:  # skip yml files that are not workflow definitions
            continue
    return names


class TestStandardReleaseWorkflow(unittest.TestCase):
    """The workflow itself: all stages present, order correct, dependencies chained."""

    @classmethod
    def setUpClass(cls):
        cls.wf = load_workflow_file(WF_PATH)

    def test_workflow_name(self):
        self.assertEqual(self.wf.name, "release-pipeline")

    def test_has_all_stages(self):
        names = [s.name for s in self.wf.stages]
        for want in STANDARD_STAGES:
            self.assertIn(want, names, f"missing stage: {want}")

    def test_stage_order(self):
        """The five standard stages appear in declaration order (the engine runs by topology;
declaration order is the reading order)."""
        names = [s.name for s in self.wf.stages if s.name in STANDARD_STAGES]
        self.assertEqual(names, STANDARD_STAGES)

    def test_stage_chain(self):
        """Each stage depends on the previous one: build -> deployment -> test -> release ->
post-release."""
        by_name = {s.name: s for s in self.wf.stages}
        for prev, cur in zip(STANDARD_STAGES, STANDARD_STAGES[1:]):
            self.assertIn(prev, by_name[cur].needs,
                          f"stage[{cur}] should depend on stage[{prev}]")

    def test_first_stage_has_no_dependency(self):
        by_name = {s.name: s for s in self.wf.stages}
        self.assertEqual(by_name["build"].needs, [])

    def test_on_failure_is_rollback(self):
        """A failure goes to rollback, and rollback must not be attached to the normal chain."""
        self.assertEqual(self.wf.on_failure, ["rollback"])
        by_name = {s.name: s for s in self.wf.stages}
        self.assertEqual(by_name["rollback"].needs, [])

    def test_rollback_step_names_stable(self):
        by_name = {s.name: s for s in self.wf.stages}
        steps = {s.name for s in by_name["rollback"].steps}
        self.assertTrue({"mark-rollback", "stop-service", "alert"} <= steps)

    def test_post_release_runs_after_release(self):
        by_name = {s.name: s for s in self.wf.stages}
        self.assertIn("release", by_name["post-release"].needs)

    def test_every_stage_has_steps(self):
        for st in self.wf.stages:
            self.assertTrue(st.steps, f"stage[{st.name}] has no step")


class TestSampleAppBindsStandardPipeline(unittest.TestCase):
    """The documented sample component: both environments point at the standard release pipeline."""

    @classmethod
    def setUpClass(cls):
        cls.comp = load_component_dict(yaml.safe_load(SAMPLE_APP_YML))

    def test_pipelines_use_release_pipeline(self):
        self.assertEqual([p.name for p in self.comp.pipelines],
                         ["release-pipeline", "release-pipeline"])

    def test_environments(self):
        self.assertEqual([p.env for p in self.comp.pipelines], ["staging", "prod"])

    def test_deploy_target_matches_env(self):
        for p in self.comp.pipelines:
            self.assertEqual((p.params or {}).get("deploy_target"), p.env)

    def test_pipeline_name_is_a_real_workflow(self):
        """The name written in the component must resolve to a workflow under examples/."""
        known = _workflow_names()
        self.assertIn("release-pipeline", known)
        for p in self.comp.pipelines:
            self.assertIn(p.name, known,
                          f"the component binds a workflow that does not exist: {p.name}")


if __name__ == "__main__":
    unittest.main()
