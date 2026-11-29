"""Engine tests: cancel semantics / step timeout / parallel variable isolation /
concurrent runs / quota / stuck-run convergence."""
from __future__ import annotations

import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.core.config import Settings  # noqa: E402
from clearflight.core.security import Quota  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.runs import reap_stale_runs  # noqa: E402

SLOW = """
name: eng-slow
on_failure: [notify]
stages:
  - name: build
    steps:
      - {name: nap, module: shell, args: {cmd: "sleep 30"}}
      - {name: after, module: debug, needs: [nap], args: {msg: unreachable}}
  - name: deploy
    needs: [build]
    steps:
      - {name: d, module: debug, args: {msg: hi}}
  - name: notify
    steps:
      - {name: alert, module: debug, args: {msg: alerted}}
"""

TIMEOUT = """
name: eng-timeout
stages:
  - name: build
    steps:
      - name: nap
        module: shell
        args: {cmd: "sleep 30"}
        timeout: 1
"""

#: An on_failure stage that runs and skips itself: the finalize loop used to re-open it forever.
ONFAIL_SELF_SKIP = """
name: eng-onfail-skip
on_failure: [notify]
stages:
  - name: build
    steps:
      - {name: boom, module: shell, args: {cmd: "exit 7"}}
  - name: notify
    steps:
      - {name: alert, module: debug, when: "false", args: {msg: never}}
"""

#: The failing stage and the rollback both have work, and build finishes in the same advance
#: that parks the on_failure stages -- the case where the stale stage snapshot skipped rollback.
ONFAIL_ROLLBACK = """
name: eng-onfail-rollback
on_failure: [rollback, notify]
stages:
  - name: build
    steps:
      - {name: boom, module: shell, args: {cmd: "exit 7"}}
  - name: rollback
    steps:
      - {name: stop, module: shell, args: {cmd: "echo stopped"}}
      - {name: mark, module: copy, needs: [stop], args: {dest: "R.md", content: "rollback"}}
  - name: notify
    when: "failed()"
    steps:
      - {name: alert, module: debug, args: {msg: alerted}}
"""

PARALLEL = """
name: eng-parallel
stages:
  - name: build
    parallel: true
    steps:
      - {name: a, module: set_fact, args: {v_a: "A"}, register: ra}
      - {name: b, module: set_fact, args: {v_b: "B"}, register: rb}
      - {name: c, module: set_fact, args: {v_c: "C"}, register: rc}
  - name: check
    needs: [build]
    steps:
      - name: dump
        module: copy
        args: {dest: "out/joined.txt", content: "{{ v_a }}{{ v_b }}{{ v_c }}"}
        register: joined
    artifacts: ["out/*.txt"]
"""

FAST = """
name: eng-fast
stages:
  - name: build
    steps:
      - {name: echo, module: command, args: {cmd: "echo fast"}}
"""

PATH_ESCAPE = """
name: eng-path-escape
stages:
  - name: s1
    steps:
      - name: escape
        module: copy
        args: {dest: "/etc/af_denied_engine.txt", content: "PWNED"}
"""


def _terminal(run_id: str):
    def _check():
        run = repos().runs.get(run_id)
        return run["status"] if run and run["status"] not in ("pending", "running") else None
    return _check


class TestCancel(unittest.TestCase):
    def test_cancel_stops_pipeline_and_skips_downstream(self):
        wf = load_workflow_file(write_workflow(SLOW, name="eng-slow"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())

        run_id = engine.submit(wf)
        wait_until(lambda: repos().runs.get(run_id)["status"] == "running", timeout=20)
        self.assertTrue(engine.is_active(run_id))

        self.assertTrue(engine.cancel(run_id))
        status = wait_until(_terminal(run_id), timeout=30)
        self.assertEqual(status, "canceled")

        stages = {s["name"]: s for s in repos().stages.list_by_run(run_id)}
        self.assertEqual(stages["build"]["status"], "canceled")
        self.assertEqual(stages["deploy"]["status"], "skipped")
        # Cancel is not failure: the on_failure notify must not fire
        self.assertEqual(stages["notify"]["status"], "skipped")

        steps = {s["name"]: s["status"] for s in repos().steps.list_by_stage(stages["build"]["id"])}
        self.assertEqual(steps["nap"], "canceled")
        self.assertIn(steps["after"], ("canceled", "skipped"))

        run = repos().runs.get(run_id)
        self.assertIn("canceled", run["message"] or "")
        engine.shutdown()

    def test_cancel_unknown_run(self):
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.assertFalse(engine.cancel("ffffffffffff"))
        engine.shutdown()


class TestPathPolicy(unittest.TestCase):
    def test_module_path_outside_roots_fails(self):
        """Engine-level path allowlist: an absolute path escaping the roots in a
                declarative module must be rejected, with nothing written."""
        wf = load_workflow_file(write_workflow(PATH_ESCAPE, name="eng-path-escape"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        run = engine.run_sync(wf)
        self.assertEqual(run["status"], "failed", run.get("message"))
        stage = repos().stages.list_by_run(run["id"])[0]
        step = repos().steps.list_by_stage(stage["id"])[0]
        self.assertEqual(step["status"], "failed")
        self.assertIn("Path traversal", step["message"] or "")
        self.assertFalse(Path("/etc/af_denied_engine.txt").exists())
        engine.shutdown()


class TestTimeout(unittest.TestCase):
    def test_step_timeout_marks_failed(self):
        wf = load_workflow_file(write_workflow(TIMEOUT, name="eng-timeout"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        run = engine.run_sync(wf)
        self.assertEqual(run["status"], "failed")

        stage = repos().stages.list_by_run(run["id"])[0]
        step = repos().steps.list_by_stage(stage["id"])[0]
        self.assertEqual(step["status"], "failed")
        self.assertIn("timed out", step["message"] or "")
        engine.shutdown()


class TestOnFailureStageThatSkipsItself(unittest.TestCase):
    """An `on_failure` stage that runs and then settles `skipped` must stay closed.

    The finalizing loop re-opens a skipped on_failure stage because the main flow parks it with
    `skipped` before it ever runs. Before the guard, "skipped" could not tell the two apart, so a
    stage whose `when` is false (or whose steps all skip) was re-opened on every advance: stage
    start -> skipped -> re-open -> start ... and the run never reached a verdict.
    """

    def test_run_still_reaches_a_verdict(self):
        wf = load_workflow_file(write_workflow(ONFAIL_SELF_SKIP, name="eng-onfail-skip"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.addCleanup(engine.shutdown)
        run_id = engine.submit(wf, {})

        status = wait_until(lambda: (repos().runs.get(run_id) or {}).get("status") in
                            ("success", "failed", "canceled", "timed_out"), timeout=60)
        self.assertTrue(status)
        self.assertEqual((repos().runs.get(run_id) or {}).get("status"), "failed")

        stages = {s["name"]: s for s in repos().stages.list_by_run(run_id)}
        self.assertEqual(stages["build"]["status"], "failed")
        self.assertEqual(stages["notify"]["status"], "skipped")
        steps = {s["name"]: s for s in repos().steps.list_by_stage(stages["notify"]["id"])}
        self.assertEqual(steps["alert"]["status"], "skipped")

    def test_rollback_runs_when_the_failure_lands_in_the_same_advance(self):
        """The parked snapshot must be refreshed, otherwise rollback settles `0/2 steps ok`."""
        wf = load_workflow_file(write_workflow(ONFAIL_ROLLBACK, name="eng-onfail-rollback"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        self.addCleanup(engine.shutdown)
        run_id = engine.submit(wf, {})

        wait_until(lambda: (repos().runs.get(run_id) or {}).get("status") in
                   ("success", "failed", "canceled", "timed_out"), timeout=60)
        stages = {s["name"]: s for s in repos().stages.list_by_run(run_id)}
        self.assertEqual(stages["rollback"]["status"], "success",
                         stages["rollback"].get("message"))
        steps = {s["name"]: s for s in repos().steps.list_by_stage(stages["rollback"]["id"])}
        self.assertEqual(steps["stop"]["status"], "success")
        self.assertEqual(steps["mark"]["status"], "success")
        self.assertEqual(stages["notify"]["status"], "success")


class TestParallelVariables(unittest.TestCase):
    def test_parallel_set_fact_not_lost(self):
        """Variables registered by parallel steps must not overwrite each other (snapshot + delta merge)."""
        wf = load_workflow_file(write_workflow(PARALLEL, name="eng-parallel"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        for _ in range(3):  # a race needs several runs to show up
            run = engine.run_sync(wf)
            self.assertEqual(run["status"], "success", run.get("message"))
            arts = repos().artifacts.list_by_run(run["id"])
            self.assertTrue(arts)
            body = (SETTINGS.artifacts_dir(run["id"]) / arts[0]["rel_path"]).read_text()
            self.assertEqual(body, "ABC")
        engine.shutdown()


class TestConcurrentRuns(unittest.TestCase):
    def test_three_runs_in_parallel(self):
        """Several runs writing to the DB at once: no lock errors or lost data under connection pool + WAL."""
        wf = load_workflow_file(write_workflow(FAST, name="eng-fast"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        ids = [engine.submit(wf) for _ in range(3)]

        deadline = time.time() + 40
        for rid in ids:
            status = wait_until(_terminal(rid), timeout=40)
            self.assertEqual(status, "success")
        self.assertLess(time.time(), deadline)

        for rid in ids:
            self.assertTrue(repos().stages.list_by_run(rid))
        engine.shutdown()


class TestQuota(unittest.TestCase):
    def test_active_quota(self):
        s = Settings(data_dir=SETTINGS.data_dir, max_active_runs=2, queue_max=1)
        q = Quota(s)
        q.check_new_run(1)
        with self.assertRaises(Exception):
            q.check_new_run(2)
        q.check_queue(0)
        with self.assertRaises(Exception):
            q.check_queue(1)


class TestReapStale(unittest.TestCase):
    def test_stale_running_marked_canceled(self):
        rid = "abcdef123456"
        repos().runs.create(rid, "stale", "", {}, "local")
        repos().runs.update(rid, status="running",
                            created_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
        n = reap_stale_runs(repos(), SETTINGS, older_than=timedelta(minutes=5))
        self.assertGreaterEqual(n, 1)
        self.assertEqual(repos().runs.get(rid)["status"], "canceled")
        repos().runs.delete(rid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
