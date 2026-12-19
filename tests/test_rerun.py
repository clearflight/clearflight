"""Single-step rerun plus downstream cascade reset tests.

The hard part of a rerun is not "run it again" but **rebuilding the context**: once the first
execution ends, the in-memory variables / ctx_view / redact registry are all dropped with
`_forget`, so a rerun must restore them from the database -- otherwise the downstream still
sees the old inputs and the rerun is a sham.

So what follows verifies **values** rather than states: downstream steps must read the target
step's new output after the rerun.
"""
from __future__ import annotations

import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.engine import Engine, dependent_steps, get_engine  # noqa: E402
from clearflight.repositories import bootstrap  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.errors import Conflict, NotFound  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# Value chain: every bump execution does counter +1, and relay / final carry it along.
# After rerunning bump, final.txt must go from "1" to "2" -- state-only tests miss this.
CHAIN = """
name: rr-chain
stages:
  - name: build
    steps:
      - name: bump
        module: shell
        args:
          cmd: >-
            sleep 0.8; echo x >> counter.txt; n=$(wc -l < counter.txt | tr -d ' ');
            echo $n; echo $n > n.txt
        register: count
      - name: relay
        needs: [bump]
        module: shell
        args: {cmd: "cp n.txt out.txt"}
  - name: verify
    needs: [build]
    steps:
      - name: final
        module: shell
        args: {cmd: "cp out.txt final.txt"}
  - name: side
    steps:
      - name: untouched
        module: shell
        args: {cmd: "echo side > side.txt"}
"""

# Failing chain: boom always fails -> ship is skipped -> the on_failure notify runs
FAILING = """
name: rr-fail
on_failure: [notify]
stages:
  - name: build
    steps:
      - name: ok
        module: shell
        args: {cmd: "echo ok > ok.txt"}
      - name: boom
        needs: [ok]
        module: shell
        args: {cmd: "exit 7"}
  - name: ship
    needs: [build]
    steps:
      - name: deploy
        module: shell
        args: {cmd: "echo deployed > deployed.txt"}
  - name: notify
    steps:
      - name: alert
        module: shell
        args: {cmd: "echo alert >> alert.txt"}
"""

# The same workflow after the fix (same stage / step names, only boom now succeeds)
FIXED = FAILING.replace('cmd: "exit 7"', 'cmd: "echo fixed > fixed.txt"')

# Diamond dependencies plus cross-stage: both c and d depend on b, e depends on d
DIAMOND = """
name: rr-diamond
stages:
  - name: alpha
    steps:
      - {name: a, module: shell, args: {cmd: "echo a"}}
      - {name: b, needs: [a], module: shell, args: {cmd: "echo b"}}
      - {name: c, needs: [b], module: shell, args: {cmd: "echo c"}}
      - {name: d, needs: [b], module: shell, args: {cmd: "echo d"}}
      - {name: e, needs: [d], module: shell, args: {cmd: "echo e"}}
  - name: beta
    needs: [alpha]
    steps:
      - {name: f, module: shell, args: {cmd: "echo f"}}
      - {name: g, module: shell, args: {cmd: "echo g"}}
  - name: gamma
    steps:
      - {name: h, module: shell, args: {cmd: "echo h"}}
  - name: rescue
    steps:
      - {name: r, module: shell, args: {cmd: "echo r"}}
"""


# ---------------------------------------------------------------- dependent_steps pure function


class TestDependentSteps(unittest.TestCase):
    def setUp(self):
        self.wf = load_workflow_file(write_workflow(DIAMOND, name="rr-diamond"))

    def test_chain_and_diamond_within_stage(self):
        # Downstream of b: c and d depending on b directly, plus e one hop away
        inner = {x for x in dependent_steps(self.wf, "alpha", "b") if x[0] == "alpha"}
        self.assertEqual(inner, {("alpha", "c"), ("alpha", "d"), ("alpha", "e")})

    def test_cross_stage_takes_all_steps(self):
        # beta depends on alpha, so any step change inside alpha reruns all of beta's steps
        out = dependent_steps(self.wf, "alpha", "b")
        self.assertIn(("beta", "f"), out)
        self.assertIn(("beta", "g"), out)

    def test_leaf_step_only_triggers_cross_stage(self):
        # e is a leaf inside alpha but still belongs to alpha, so all of beta follows
        self.assertEqual(dependent_steps(self.wf, "alpha", "e"),
                         {("beta", "f"), ("beta", "g")})

    def test_head_step_covers_everything_downstream(self):
        self.assertEqual(
            dependent_steps(self.wf, "alpha", "a"),
            {("alpha", "b"), ("alpha", "c"), ("alpha", "d"), ("alpha", "e"),
             ("beta", "f"), ("beta", "g")})

    def test_independent_stage_untouched(self):
        # gamma has no needs: it is neither downstream of alpha nor depended on by it
        out = dependent_steps(self.wf, "alpha", "b")
        self.assertNotIn(("gamma", "h"), out)
        self.assertEqual(dependent_steps(self.wf, "gamma", "h"), set())

    def test_target_never_in_its_own_result(self):
        self.assertNotIn(("alpha", "b"), dependent_steps(self.wf, "alpha", "b"))

    def test_unknown_stage_returns_empty(self):
        self.assertEqual(dependent_steps(self.wf, "nope", "b"), set())


class TestDependentStepsOnFailure(unittest.TestCase):
    def test_on_failure_stage_excluded(self):
        wf = load_workflow_file(write_workflow(FAILING, name="rr-fail-dep"))
        out = dependent_steps(wf, "build", "ok")
        # build/boom are step-level downstream; ship is a whole cross-stage; notify is
        # on_failure and not part of the set
        self.assertEqual(out, {("build", "boom"), ("ship", "deploy")})


# ---------------------------------------------------------------- engine rerun


class _EngineCase(unittest.TestCase):
    def _run_workflow(self, text: str, name: str = ""):
        """Run once synchronously, returning (run_id, workflow)."""
        path = write_workflow(text, name=name)
        wf = load_workflow_file(path)
        engine = Engine(settings=SETTINGS, repos=repos())
        run = engine.run_sync(wf)
        return run["id"], wf

    def _rerun(self, run_id: str, wf, stage: str, step: str) -> Engine:
        """Submit a rerun and wait until it really finishes.

        Do not rely on `runs.status`: at the moment of submission the row still holds the
        previous terminal state (success), so polling immediately mistakes it for "finished".
        The engine's `_cancels` is the accurate active flag.
        """
        engine = Engine(settings=SETTINGS, repos=repos())
        self.assertTrue(engine.submit_rerun(wf, run_id, stage, step),
                        "a terminal run should accept a rerun")
        wait_until(lambda: not engine.is_active(run_id))
        return engine

    @staticmethod
    def _step(run_id: str, stage: str, name: str) -> dict:
        for row in repos().steps.list_by_run(run_id):
            if row["name"] == name and row["stage_id"].endswith(f"-{stage}"):
                return row
        raise AssertionError(f"step {stage}/{name} not found")

    @staticmethod
    def _ws_file(run_id: str, rel: str) -> str:
        p = Path(SETTINGS.workspace_dir(run_id)) / rel
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""


class TestRerunChain(_EngineCase):
    """Rerun the target step: downstream must read the new value, unrelated steps must stay
    untouched."""

    def test_downstream_reads_new_value(self):
        run_id, wf = self._run_workflow(CHAIN, name="rr-chain")
        self.assertEqual(self._ws_file(run_id, "final.txt"), "1")

        before_side = self._step(run_id, "side", "untouched")

        self._rerun(run_id, wf, "build", "bump")

        # Value level: the counter goes up by one more and is carried all the way downstream
        self.assertEqual(self._ws_file(run_id, "final.txt"), "2")
        self.assertEqual(repos().runs.get(run_id)["status"], "success")

        # Everything in the affected set was rerun and succeeded
        for stage, name in (("build", "bump"), ("build", "relay"), ("verify", "final")):
            self.assertEqual(self._step(run_id, stage, name)["status"], "success",
                             f"{stage}/{name} should have been rerun and succeeded")

        # Unrelated step: never touched at all (not even finished_at changed)
        after_side = self._step(run_id, "side", "untouched")
        self.assertEqual(after_side["finished_at"], before_side["finished_at"])
        self.assertEqual(after_side["attempt"], 1)

    def test_downstream_reset_to_pending_first(self):
        """Cascade reset: right after submission the target and downstream are back to
        pending."""
        run_id, wf = self._run_workflow(CHAIN, name="rr-chain")
        engine = Engine(settings=SETTINGS, repos=repos())
        engine.submit_rerun(wf, run_id, "build", "bump")
        try:
            def _pending():
                row = self._step(run_id, "verify", "final")
                return row if row["status"] == "pending" else None

            seen = wait_until(_pending)
            self.assertEqual(seen["finished_at"], None)
            self.assertEqual(seen["stdout"], "")
            self.assertIsNone(seen["result"])
            self.assertEqual(self._step(run_id, "build", "bump")["attempt"], 1)
        finally:
            wait_until(lambda: not engine.is_active(run_id))

    def test_context_new_seq_wins(self):
        """The newly written context row's seq must exceed the old one -- otherwise flat()
        still returns the old value."""
        run_id, wf = self._run_workflow(CHAIN, name="rr-chain")
        before = repos().contexts.get(run_id, "count", stage="build",
                                      step="bump", scope="step")
        before_max = repos().contexts.max_seq(run_id)
        self.assertEqual(repos().contexts.flat(run_id)["count"]["stdout"].strip(), "1")

        self._rerun(run_id, wf, "build", "bump")

        after = repos().contexts.get(run_id, "count", stage="build",
                                     step="bump", scope="step")
        self.assertIsNotNone(before)
        self.assertGreater(after["seq"], before["seq"])
        self.assertGreater(repos().contexts.max_seq(run_id), before_max)
        # Value level: flat() must return the new output from the rerun
        self.assertEqual(repos().contexts.flat(run_id)["count"]["stdout"].strip(), "2")


class TestRerunFailure(_EngineCase):
    """A failed rerun: downstream skipped, run back to failed, on_failure rerun once."""

    def test_downstream_skipped_and_on_failure_reruns(self):
        run_id, wf = self._run_workflow(FAILING, name="rr-fail")
        self.assertEqual(repos().runs.get(run_id)["status"], "failed")
        self.assertEqual(self._ws_file(run_id, "alert.txt").count("alert"), 1)

        self._rerun(run_id, wf, "build", "ok")

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "failed")
        # ship is downstream of build: after the failed rerun it should be skipped, leaving no
        # illusion of a successful deploy
        self.assertEqual(self._step(run_id, "ship", "deploy")["status"], "skipped")
        self.assertEqual(self._ws_file(run_id, "deployed.txt"), "")
        # on_failure was rerun: alert now has two lines
        self.assertEqual(self._ws_file(run_id, "alert.txt").count("alert"), 2)

    def test_fix_then_rerun_success_resets_on_failure(self):
        """Rerun after fixing the workflow: the run goes back to success and the notify left
        over from the last failure must be cleared back to skipped."""
        path = write_workflow(FAILING, name="rr-fix")
        wf = load_workflow_file(path)
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.run_sync(wf)["id"]
        self.assertEqual(repos().runs.get(run_id)["status"], "failed")

        Path(path).write_text(FIXED, encoding="utf-8")   # overwrite in place with the fixed version
        wf_fixed = load_workflow_file(path)
        self._rerun(run_id, wf_fixed, "build", "ok")

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success")
        self.assertEqual(self._step(run_id, "build", "boom")["status"], "success")
        self.assertEqual(self._step(run_id, "ship", "deploy")["status"], "success")
        # That notify came from "the last failure" and its meaning has expired -> clear back to
        # skipped
        notify = next(s for s in repos().stages.list_by_run(run_id) if s["name"] == "notify")
        self.assertEqual(notify["status"], "skipped")


# ---------------------------------------------------------------- service layer validation


class TestRerunService(_EngineCase):
    def setUp(self):
        self.svc = RunService(repos=repos(), settings=SETTINGS)

    def test_plan_lists_downstream(self):
        run_id, wf = self._run_workflow(CHAIN, name="rr-chain")
        plan = self.svc.rerun_plan(run_id, "build", "bump")
        self.assertEqual(plan["count"], 2)
        self.assertEqual(plan["target"], {"stage": "build", "step": "bump"})
        self.assertIn({"stage": "build", "step": "relay"}, plan["downstream"])
        self.assertIn({"stage": "verify", "step": "final"}, plan["downstream"])
        # side does not depend on build and must not appear in the impact set
        self.assertNotIn({"stage": "side", "step": "untouched"}, plan["downstream"])

    def test_unknown_step_is_404(self):
        run_id, _wf = self._run_workflow(CHAIN, name="rr-chain")
        with self.assertRaises(NotFound):
            self.svc.rerun_plan(run_id, "build", "nonexistent")

    def test_running_run_is_409(self):
        run_id, _wf = self._run_workflow(CHAIN, name="rr-chain")
        repos().runs.update(run_id, status="running")
        try:
            with self.assertRaises(Conflict):
                self.svc.rerun_plan(run_id, "build", "bump")
        finally:
            repos().runs.update(run_id, status="success")

    def test_missing_workspace_is_recreated_on_rerun(self):
        run_id, _wf = self._run_workflow(CHAIN, name="rr-chain")
        ws = Path(SETTINGS.workspace_dir(run_id))
        shutil.rmtree(ws, ignore_errors=True)
        # Planning no longer rejects a missing local workspace: another instance may have
        # run the original attempt and the engine restores artifacts from the store.
        plan = self.svc.rerun_plan(run_id, "build", "bump")
        self.assertEqual(plan["count"], 2)
        out = self.svc.rerun(run_id, "build", "bump")
        self.assertTrue(out["accepted"])
        wait_until(lambda: not get_engine().is_active(run_id))
        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        self.assertTrue(ws.is_dir())

    def test_rerun_records_audit(self):
        run_id, wf = self._run_workflow(CHAIN, name="rr-chain")
        out = self.svc.rerun(run_id, "build", "bump", actor="tester")
        self.assertTrue(out["accepted"])
        self.assertEqual(out["count"], 2)
        wait_until(lambda: not get_engine().is_active(run_id))
        rows = repos().audit.page(limit=10, action="run.rerun")["items"]
        self.assertTrue(rows, "a rerun should leave an audit entry")
        self.assertEqual(rows[0]["actor"], "tester")
        self.assertEqual(rows[0]["details"]["stage"], "build")


# ---------------------------------------------------------------- API


class TestRerunApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(CHAIN.replace("name: rr-chain", "name: rr-api"), name="rr-api")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()      # trigger lifespan (includes bootstrap)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            bootstrap(SETTINGS)     # lifespan calls reset_repositories(); rebuild here

    def _start(self) -> str:
        r = self.client.post("/api/v1/runs", json={"workflow": "rr-api", "params": {}})
        self.assertEqual(r.status_code, 201, r.text)
        run_id = r.json()["id"]
        wait_until(lambda: (repos().runs.get(run_id) or {}).get("status")
                   not in (None, "pending", "running"))
        return run_id

    def test_plan_endpoint(self):
        run_id = self._start()
        r = self.client.get(f"/api/v1/runs/{run_id}/rerun-plan",
                            params={"stage": "build", "step": "bump"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["target"], {"stage": "build", "step": "bump"})

    def test_rerun_endpoint_returns_202_and_reruns(self):
        run_id = self._start()
        r = self.client.post(f"/api/v1/runs/{run_id}/rerun",
                             json={"stage": "build", "step": "bump"})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertTrue(r.json()["accepted"])
        wait_until(lambda: not get_engine().is_active(run_id))
        self.assertEqual(repos().runs.get(run_id)["status"], "success")
        final = Path(SETTINGS.workspace_dir(run_id)) / "final.txt"
        self.assertEqual(final.read_text(encoding="utf-8").strip(), "2")

    def test_unknown_step_is_404(self):
        run_id = self._start()
        r = self.client.post(f"/api/v1/runs/{run_id}/rerun",
                             json={"stage": "build", "step": "nope"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "not_found")

    def test_missing_stage_field_is_422(self):
        run_id = self._start()
        r = self.client.post(f"/api/v1/runs/{run_id}/rerun", json={"stage": "build"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
