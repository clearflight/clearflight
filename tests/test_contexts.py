"""Run context tests: cross-stage read/write / layered view / failure writes / concurrency /
redaction / cascade.

Background: register results used to travel only through the in-memory variables and were
lost once the run ended. context persists them and additionally exposes structured `ctx.*`
access.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402

# cross stage: the version is computed in build and still used in release
CROSS_STAGE = """
name: ctx-cross
vars:
  app: demo
  base_version: "1.4.0"
stages:
  - name: build
    steps:
      - name: bump
        module: set_fact
        args: {next_version: "1.5.0"}
        register: ver
  - name: gate
    needs: [build]
    steps:
      - name: use_flat
        module: debug
        args: {msg: "{{ next_version }}"}
  - name: release
    needs: [gate]
    steps:
      # flat access via the facts variable, structured access via ctx.steps.<step>.status
      - name: use_ctx
        module: copy
        args: {dest: "out/v.txt", content: "{{ app }}={{ next_version }}|{{ ctx.steps.bump.status }}"}
        register: out
    artifacts: ["out/*.txt"]
"""

# structured vs flat: the same key written once per stage
SAME_KEY = """
name: ctx-same-key
stages:
  - name: a
    steps:
      - name: compile
        module: set_fact
        args: {marker: "from-a"}
        register: shared
  - name: b
    needs: [a]
    steps:
      - name: compile
        module: set_fact
        args: {marker: "from-b"}
        register: shared
"""

# a failed step goes into context too, and on_failure can consume it
FAILED = """
name: ctx-failed
on_failure: [alert]
stages:
  - name: build
    steps:
      - name: risky
        module: shell
        args: {cmd: "exit 3"}
        register: boom
  - name: alert
    steps:
      - name: dump
        module: debug
        args: {msg: "boom.failed={{ boom.failed }} st={{ ctx.steps.risky.status }}"}
"""

# failure ignored: status=ignored, the flow continues
IGNORED = """
name: ctx-ignored
stages:
  - name: build
    steps:
      - name: risky
        module: shell
        args: {cmd: "exit 3"}
        register: boom
        ignore_errors: true
      - name: after
        module: debug
        needs: [risky]
        args: {msg: "saw={{ boom.failed }} st={{ ctx.steps.risky.status }}"}
"""

# a step whose when does not hold still gets a status row
SKIPPED = """
name: ctx-skipped
stages:
  - name: build
    steps:
      - name: never
        module: debug
        args: {msg: nope}
        when: "1 == 2"
        register: gone
      - name: after
        module: debug
        needs: [never]
        args: {msg: "st={{ ctx.steps.never.status }}"}
"""

PARALLEL = """
name: ctx-parallel
stages:
  - name: build
    parallel: true
    steps:
      - {name: p1, module: set_fact, args: {v1: "A"}, register: r1}
      - {name: p2, module: set_fact, args: {v2: "B"}, register: r2}
      - {name: p3, module: set_fact, args: {v3: "C"}, register: r3}
      - {name: p4, module: set_fact, args: {v4: "D"}, register: r4}
      - {name: p5, module: set_fact, args: {v5: "E"}, register: r5}
  - name: check
    needs: [build]
    steps:
      - name: joined
        module: copy
        args: {dest: "out/j.txt", content: "{{ v1 }}{{ v2 }}{{ v3 }}{{ v4 }}{{ v5 }}"}
    artifacts: ["out/*.txt"]
"""


def _run(text: str, name: str) -> tuple[Engine, dict]:
    wf = load_workflow_file(write_workflow(text, name=name))
    engine = Engine(backend="local", settings=SETTINGS, repos=repos())
    return engine, engine.run_sync(wf)


class TestContextInit(unittest.TestCase):
    def test_init_persisted(self):
        """Initial variables (vars / params / built-ins) are stored with scope=var."""
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        rid = run["id"]
        rows = {r["key"]: r for r in repos().contexts.list_by_run(rid, scope="var")}
        self.assertIn("app", rows)
        self.assertIn("base_version", rows)
        self.assertEqual(rows["app"]["value"], "demo")
        for builtin in ("run_id", "workflow", "workspace", "artifacts_dir", "now"):
            self.assertIn(builtin, rows, f"built-in variable {builtin} should be stored")

    def test_seq_not_shared_between_var_and_step(self):
        """var and step must share one continuous seq.

        Otherwise flat()'s "take the max" gets the override order wrong.
        """
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        rows = repos().contexts.list_by_run(run["id"])
        var_seqs = sorted(r["seq"] for r in rows if r["scope"] == "var")
        step_seqs = sorted(r["seq"] for r in rows if r["scope"] == "step")
        self.assertTrue(var_seqs and step_seqs)
        self.assertLess(max(var_seqs), min(step_seqs),
                        "step seqs must all be greater than var seqs, otherwise a "
                        "same-named key looks like var overriding step")


class TestCrossStage(unittest.TestCase):
    def test_register_cross_stage(self):
        """A variable registered in build is still usable two stages later."""
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        self.assertEqual(run["status"], "success", run.get("message"))
        rid = run["id"]

        # stored in the database
        row = repos().contexts.get(rid, "ver")
        self.assertIsNotNone(row, "A registered key must be stored")
        self.assertEqual(row["value"]["ansible_facts"]["next_version"], "1.5.0")

        # downstream really used it: the artifact body is "demo=1.5.0|success"
        arts = repos().artifacts.list_by_run(rid)
        body = (SETTINGS.artifacts_dir(rid) / arts[0]["rel_path"]).read_text()
        self.assertEqual(body, "demo=1.5.0|success")

    def test_flat_and_tree_agree(self):
        """ansible_facts must reach context too, otherwise set_fact results stay buried."""
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        rid = run["id"]
        ctxs = repos().contexts
        self.assertEqual(ctxs.flat(rid)["next_version"], "1.5.0")
        self.assertEqual(ctxs.tree(rid)["steps"]["next_version"], "1.5.0")
        self.assertEqual(ctxs.tree(rid)["stages"]["build"]["bump"]["status"], "success")


class TestCtxNamespace(unittest.TestCase):
    def test_ctx_namespace_accessible(self):
        """ctx.steps / ctx.stages / ctx.vars / ctx.env all work."""
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        tree = repos().contexts.tree(run["id"])
        self.assertIn("bump", tree["steps"])
        self.assertIn("build", tree["stages"])
        self.assertIn("bump", tree["stages"]["build"])
        self.assertEqual(tree["vars"]["app"], "demo")
        self.assertEqual(tree["env"]["run_id"], run["id"])

    def test_ctx_does_not_shadow_stage_status(self):
        """The stages entry of results_context (stage status) must not be broken by ctx.

        {{ stages.<name>.status }} is an existing capability and must keep working after
        ctx was added.
        """
        wf = load_workflow_file(write_workflow("""
name: ctx-shadow
stages:
  - name: build
    steps:
      - {name: ok, module: debug, args: {msg: hi}}
  - name: gate
    needs: [build]
    when: "stages.build.status == 'success'"
    steps:
      - {name: g, module: debug, args: {msg: gated}}
""", name="ctx-shadow"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        run = engine.run_sync(wf)
        engine.shutdown()
        self.assertEqual(run["status"], "success")
        stages = {s["name"]: s["status"] for s in repos().stages.list_by_run(run["id"])}
        self.assertEqual(stages["gate"], "success", "stages.*.status must keep working")


class TestFailedSteps(unittest.TestCase):
    def test_failed_step_written(self):
        """A failed step goes into context too (with failed=True) and on_failure can consume it."""
        engine, run = _run(FAILED, "ctx-failed")
        engine.shutdown()
        rid = run["id"]
        self.assertEqual(run["status"], "failed")

        row = repos().contexts.get(rid, "boom")
        self.assertIsNotNone(row)
        self.assertTrue(row["value"].get("failed"), "A failed result must carry failed=True")

        state = repos().contexts.tree(rid)["stages"]["build"]["risky"]
        self.assertEqual(state["status"], "failed")
        self.assertTrue(state["failed"])

        # the on_failure stage really read it (debug's msg ends up in result_json)
        stages = {s["name"]: s for s in repos().stages.list_by_run(rid)}
        alert = repos().steps.list_by_stage(stages["alert"]["id"])[0]
        self.assertEqual(alert["status"], "success")
        # debug puts the rendered result in stdout (msg in to_dict is the module msg field, empty)
        self.assertEqual(alert["result"]["stdout"], "boom.failed=True st=failed")

    def test_ignored_step_status(self):
        """An ignore_errors step: the flow continues but context marks it ignored.

        `after` declares needs, so this case locks two things at once:
        1. an ignored step does not block (downstream runs as usual)
        2. downstream really read the upstream context (it did not pass by rendering empty)
        """
        engine, run = _run(IGNORED, "ctx-ignored")
        engine.shutdown()
        self.assertEqual(run["status"], "success", run.get("message"))
        tree = repos().contexts.tree(run["id"])
        state = tree["stages"]["build"]["risky"]
        self.assertEqual(state["status"], "ignored")
        self.assertTrue(state["failed"], "An ignored step essentially did not run")

        # The run_contexts.status column must match the status in the value: the engine sets
        # StepResult.status to success to keep the flow going, and reusing that when storing
        # would record success, contradicting the ignored in the value (queries by column
        # would miss it downstream)
        rows = [r for r in repos().contexts.list_by_run(run["id"])
                if r["stage"] == "build" and r["step"] == "risky"]
        self.assertTrue(rows, "An ignored step should have a context row")
        self.assertEqual({r["status"] for r in rows}, {"ignored"},
                         "The status column of the context row must be ignored")

        stages = {s["name"]: s for s in repos().stages.list_by_run(run["id"])}
        after = {s["name"]: s for s in
                 repos().steps.list_by_stage(stages["build"]["id"])}["after"]
        self.assertEqual(after["status"], "success", "ignored must not block downstream")
        self.assertEqual(after["result"]["stdout"], "saw=True st=ignored")

    def test_skipped_step_status(self):
        """A step whose when does not hold still keeps a status row; dependents skip along with it."""
        engine, run = _run(SKIPPED, "ctx-skipped")
        engine.shutdown()
        self.assertEqual(run["status"], "success", run.get("message"))
        tree = repos().contexts.tree(run["id"])
        self.assertEqual(tree["stages"]["build"]["never"]["status"], "skipped")

        stages = {s["name"]: s for s in repos().stages.list_by_run(run["id"])}
        by_name = {s["name"]: s for s in repos().steps.list_by_stage(stages["build"]["id"])}
        # an upstream skip propagates to downstream steps that declared a dependency
        self.assertEqual(by_name["after"]["status"], "skipped")
        self.assertIn("Dependency step did not succeed", by_name["after"]["message"])


class TestSameKey(unittest.TestCase):
    def test_layered_view_keeps_both(self):
        """Two stages register the same name.

        The layered view keeps both correct, which is the core value of this design.
        """
        engine, run = _run(SAME_KEY, "ctx-same-key")
        engine.shutdown()
        rid = run["id"]
        tree = repos().contexts.tree(rid)
        self.assertEqual(tree["stages"]["a"]["marker"], "from-a")
        self.assertEqual(tree["stages"]["b"]["marker"], "from-b")
        # the step-name index is independent too
        self.assertEqual(tree["steps"]["compile"]["ansible_facts"]["marker"], "from-b")

    def test_flat_view_takes_latest(self):
        """The flat view takes the highest seq — the same semantics as "last write wins" in memory."""
        engine, run = _run(SAME_KEY, "ctx-same-key")
        engine.shutdown()
        flat = repos().contexts.flat(run["id"])
        self.assertEqual(flat["marker"], "from-b")
        self.assertEqual(flat["shared"]["ansible_facts"]["marker"], "from-b")


class TestParallel(unittest.TestCase):
    def test_parallel_no_loss(self):
        """No step register may be lost in a parallel stage, and all of them merge downstream."""
        wf = load_workflow_file(write_workflow(PARALLEL, name="ctx-parallel"))
        engine = Engine(backend="local", settings=SETTINGS, repos=repos())
        for _ in range(3):  # run it a few times to shake out races
            run = engine.run_sync(wf)
            self.assertEqual(run["status"], "success", run.get("message"))
            rid = run["id"]
            tree = repos().contexts.tree(rid)
            for i in range(1, 6):
                self.assertIn(f"p{i}", tree["steps"], f"context for p{i} was lost")
            arts = repos().artifacts.list_by_run(rid)
            body = (SETTINGS.artifacts_dir(rid) / arts[0]["rel_path"]).read_text()
            self.assertEqual(body, "ABCDE")
        engine.shutdown()


class TestCleanup(unittest.TestCase):
    def test_cascade_delete(self):
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        rid = run["id"]
        self.assertGreater(repos().contexts.count(rid), 0)
        repos().runs.delete(rid)
        self.assertEqual(repos().contexts.count(rid), 0, "Deleting a run must cascade to its context")
        # PostgreSQL enforces foreign keys on every write, so "no orphans" is not a separate
        # check any more -- but the child rows of the deleted run still have to be gone.
        with repos().pool.acquire() as conn:
            for table in ("stage_runs", "step_runs", "artifacts", "run_contexts"):
                left = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE run_id=%s", (rid,)).fetchone()["n"]
                self.assertEqual(left, 0, f"{table} still references the deleted run")

    def test_seq_counter_released(self):
        """The seq counter must be released when the run ends, otherwise a long-lived process leaks memory."""
        engine, run = _run(CROSS_STAGE, "ctx-cross")
        rid = run["id"]
        self.assertGreater(repos().contexts.count(rid), 0, "context should be stored (proving seq was used)")
        # run_sync cleans up in finally, no counter for this run should remain
        self.assertNotIn(rid, engine._ctx_seq)
        engine.shutdown()


class TestRedaction(unittest.TestCase):
    def test_ctx_payload_masks_secrets(self):
        """Context must be masked before it is stored.

        It stays in the database for a long time, which is more dangerous than logs.
        """
        from clearflight import redact
        from clearflight.backend_local import ModuleResult
        from clearflight.schema import Step

        run_id = "abcdef123456"
        secret = "super-secret-token-12345"
        redact.register(run_id, [secret])
        try:
            engine = Engine(backend="local", settings=SETTINGS, repos=repos())
            step = Step(name="leaky", module="debug", register="out")
            res = ModuleResult(stdout=f"token={secret}", data={"tok": secret})
            entries = engine._ctx_payload(step, "success", res, run_id)
            blob = json.dumps(entries, ensure_ascii=False)
            self.assertNotIn(secret, blob, "credential plaintext appeared in context")
            self.assertIn(redact.MASK, blob)
            engine.shutdown()
        finally:
            redact.clear(run_id)


class TestApi(unittest.TestCase):
    #: The harness database is shared by the whole process, so "no users yet" -- the zero-config
    #: anonymous admin -- cannot be assumed by the time this class runs. An operator token is the
    #: stable way in; the cases here are about the context payload, not about authentication.
    TOKEN = "ctx-api-operator-token"

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        from clearflight.api.app import create_app

        cls._saved_token = SETTINGS.auth_token
        SETTINGS.auth_token = cls.TOKEN
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app, headers={"Authorization": f"Bearer {cls.TOKEN}"})
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        from _harness import bootstrap

        try:
            cls.client.__exit__(None, None, None)
        finally:
            SETTINGS.auth_token = cls._saved_token
            bootstrap(SETTINGS)

    def test_context_endpoints(self):
        engine, run = _run(CROSS_STAGE, "ctx-cross-api")
        engine.shutdown()
        rid = run["id"]

        r = self.client.get(f"/api/v1/runs/{rid}/context")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["run_id"], rid)
        self.assertIn("next_version", data["flat"])
        self.assertIn("build", data["tree"]["stages"])
        self.assertTrue(data["items"])

        # single-key endpoint
        r = self.client.get(f"/api/v1/runs/{rid}/context/next_version")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["value"], "1.5.0")

        # filtering and pagination
        r = self.client.get(f"/api/v1/runs/{rid}/context",
                            params={"stage": "build", "limit": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["items"]), 1)
        self.assertEqual(r.json()["items"][0]["stage"], "build")

        # unknown key -> 404
        self.assertEqual(
            self.client.get(f"/api/v1/runs/{rid}/context/nope-nope").status_code, 404)

    def test_detail_has_context_summary(self):
        engine, run = _run(CROSS_STAGE, "ctx-cross-api2")
        engine.shutdown()
        r = self.client.get(f"/api/v1/runs/{run['id']}")
        self.assertEqual(r.status_code, 200, r.text)
        summary = r.json().get("context_summary")
        self.assertIsNotNone(summary, "The run detail should carry a context summary")
        self.assertIn("next_version", summary["keys"])


class TestService(unittest.TestCase):
    def test_service_context_and_key(self):
        from clearflight.services.runs import RunService

        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        svc = RunService(repos=repos(), settings=SETTINGS)
        data = svc.context(run["id"])
        self.assertEqual(data["run_id"], run["id"])
        self.assertGreater(data["count"], 0)
        self.assertIn("ver", data["flat"])
        row = svc.context_key(run["id"], "next_version")
        self.assertEqual(row["value"], "1.5.0")
        self.assertEqual(svc.context_key(run["id"], "ver")["value"]["ansible_facts"]["next_version"],
                         "1.5.0")

    def test_detail_has_summary_only(self):
        """detail only carries the summary, do not stuff the whole context into the run detail."""
        from clearflight.services.runs import RunService

        engine, run = _run(CROSS_STAGE, "ctx-cross")
        engine.shutdown()
        svc = RunService(repos=repos(), settings=SETTINGS)
        detail = svc.detail(run["id"])
        self.assertIn("context_summary", detail)
        self.assertIn("ver", detail["context_summary"]["keys"])
        self.assertNotIn("flat", detail)


if __name__ == "__main__":
    unittest.main()
