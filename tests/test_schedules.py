"""Schedules: cron semantics, triggering, no backfill after downtime, permissions.

The three most common scheduling bugs are all covered here:
- cron day-of-month / day-of-week combination semantics (`* * 1-5` treated as "every day")
- duplicate triggers (a tick colliding with a manual run)
- backfill after a restart (12 hours of downtime, 12 runs fired at boot)
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_component, write_workflow  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api import deps as api_deps  # noqa: E402
from clearflight.api.app import create_app  # noqa: E402
from clearflight.services import cron  # noqa: E402
from clearflight.services.errors import BadRequest, NotFound  # noqa: E402
from clearflight.services.schedules import ScheduleService  # noqa: E402

PASSWORD = "CorrectHorse9"

WORKFLOW = """
name: sch-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo sch"}}
"""

# A role-gated manual step: a schedule must not turn it into an unattended one (DEF-016)
ROLE_GATED = """
name: sch-role-gate
stages:
  - name: build
    steps:
      - name: sign-off
        module: shell
        args: {cmd: "echo approved"}
        trigger: manual
        roles: [qa]
"""

COMPONENT = """
name: sch-comp
display: schedule test
default_version: "1.0.0"
pipelines:
  - id: p1
    name: sch-wf
"""

ROLE_GATED_COMPONENT = """
name: sch-role-comp
display: role-gate schedule test
default_version: "1.0.0"
pipelines:
  - id: p1
    name: sch-role-gate
"""

# Declares vars, so "the task carries parameters" can be checked end to end: the values must
# survive create -> fire -> runs.params, not just sit in the schedule row.
PARAM_WORKFLOW = """
name: sch-params-wf
vars:
  sch_greeting: hello
  sch_count: 1
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo {{ sch_greeting }} {{ sch_count }}"}}
"""

PARAM_COMPONENT = """
name: sch-params-comp
display: params test
default_version: "1.0.0"
pipelines:
  - id: p1
    name: sch-params-wf
"""

# The same workflow bound twice: which binding a schedule points at decides its default
# parameters, so the list has to be able to tell them apart.
PARAM_COMPONENT_TWO = """
name: sch-params-two
display: dual-binding component
default_version: "1.0.0"
pipelines:
  - id: p1
    name: sch-params-wf
    env: staging
  - id: p2
    name: sch-params-wf
    env: prod
    display: production release
"""

# A Saturday, pinned to an explicit offset: `astimezone()` on a naive datetime
# would attach the *host's* zone and make the isoformat assertion below depend
# on where the suite happens to run (CI runners are UTC).
BASE = datetime(2026, 10, 24, 14, 41, tzinfo=timezone(timedelta(hours=8)))


class TestCron(unittest.TestCase):
    def test_next_daily(self):
        spec = cron.parse("0 2 * * *")
        self.assertEqual(cron.next_after(spec, BASE).isoformat(),
                         "2026-10-25T02:00:00+08:00")

    def test_weekday_only_skips_weekend(self):
        spec = cron.parse("30 9 * * 1-5")
        nxt = cron.next_after(spec, BASE)
        self.assertEqual(nxt.isoweekday(), 1, "the next weekday after Saturday should be Monday")
        self.assertEqual((nxt.hour, nxt.minute), (9, 30))

    def test_dom_and_dow_are_ored(self):
        # the 1st of each month OR every Monday: 10-26 is a Monday
        spec = cron.parse("0 0 1 * 1")
        self.assertEqual(cron.next_after(spec, BASE).date().isoformat(), "2026-10-26")

    def test_leap_day(self):
        spec = cron.parse("0 0 29 2 *")
        self.assertEqual(cron.next_after(spec, BASE).year, 2028)

    def test_step(self):
        spec = cron.parse("*/15 * * * *")
        self.assertEqual(cron.next_after(spec, BASE).minute, 45)

    def test_invalid_expressions(self):
        for bad in ("", "* * *", "60 * * * *", "*/0 * * * *", "0 0 31 2 *", "x * * * *"):
            with self.assertRaises(cron.CronError, msg=bad):
                cron.parse(bad)

    def test_describe(self):
        # cron.describe() renders English display text served to the schedule page.
        self.assertEqual(cron.describe("0 2 * * *"), "Every day at 02:00")
        self.assertIn("Mon", cron.describe("30 9 * * 1-5"))


class TestScheduleService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WORKFLOW, name="sch-wf")
        write_component(COMPONENT, name="sch-comp")

    def setUp(self):
        self.svc = ScheduleService(repos=repos(), settings=SETTINGS,
                                   application_id="default")
        self._ids = []

    def tearDown(self):
        for sid in self._ids:
            try:
                repos().schedules.delete(sid)
            except Exception:
                pass

    def _create(self, **kw):
        params = {"name": "nightly", "cron": "0 2 * * *",
                  "kind": "release", "component": "sch-comp"}
        params.update(kw)
        item = self.svc.create(**params)
        self._ids.append(item["id"])
        return item

    # ---------------------------------------------------------------- validation

    def test_create_computes_next_run(self):
        item = self._create()
        self.assertTrue(item["next_run_at"])
        self.assertTrue(item["enabled"])
        self.assertIn("02:00", item["cron_text"])

    def test_invalid_cron_rejected(self):
        with self.assertRaises(BadRequest):
            self._create(cron="0 25 * * *")

    def test_missing_component_rejected(self):
        with self.assertRaises(NotFound):
            self._create(component="no-such-comp")

    def test_unknown_pipeline_rejected(self):
        with self.assertRaises(BadRequest):
            self._create(pipeline="no-such-wf")

    def test_run_kind_requires_workflow(self):
        with self.assertRaises(NotFound):
            self._create(kind="run", component="", workflow="nope")

    def test_fixed_mode_requires_version(self):
        item = self._create(version_mode="fixed", version="")
        run_id, error, status = self.svc._fire(
            repos().schedules.get(item["id"]), "test")
        self.assertEqual(status, "error")
        self.assertIn("requires a version", error)

    # ---------------------------------------------------------------- triggering

    def test_tick_fires_due_schedule(self):
        item = self._create(cron="* * * * *")
        # push it into the past to simulate "the time has come"
        past = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat()
        repos().schedules.update(item["id"], next_run_at=past)

        fired = self.svc.tick()
        self.assertTrue(any(f["schedule_id"] == item["id"] for f in fired), fired)

        row = repos().schedules.get(item["id"])
        self.assertTrue(row["last_run_id"], "the run_id should be recorded")
        self.assertEqual(row["last_status"], "fired")
        # next_run_at must have advanced, otherwise it would fire over and over
        self.assertGreater(row["next_run_at"], past)

        wait_until(lambda: repos().runs.get(row["last_run_id"])["status"]
                   in ("success", "failed"), timeout=30)

    def test_disabled_schedule_never_fires(self):
        item = self._create(cron="* * * * *")
        self.svc.set_enabled(item["id"], False)
        past = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat()
        repos().schedules.update(item["id"], next_run_at=past)

        fired = self.svc.tick()
        self.assertFalse(any(f["schedule_id"] == item["id"] for f in fired))

    def test_tick_is_idempotent_per_due_time(self):
        """Each due time can only be claimed once (CAS)."""
        item = self._create(cron="* * * * *")
        past = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat()
        repos().schedules.update(item["id"], next_run_at=past)

        first = self.svc.tick()
        second = self.svc.tick()
        self.assertTrue(any(f["schedule_id"] == item["id"] for f in first))
        self.assertFalse(any(f["schedule_id"] == item["id"] for f in second))

    def test_resync_does_not_backfill(self):
        """Times missed during downtime are simply rescheduled, not backfilled."""
        item = self._create(cron="0 2 * * *")
        long_ago = (datetime.now().astimezone() - timedelta(days=1)).isoformat()
        repos().schedules.update(item["id"], next_run_at=long_ago)

        moved = self.svc.resync()
        self.assertGreaterEqual(moved, 1)
        row = repos().schedules.get(item["id"])
        self.assertEqual(row["last_run_id"], "", "rescheduling must not create a run")
        self.assertGreater(row["next_run_at"], long_ago)

    def test_overlap_skipped(self):
        item = self._create(cron="* * * * *")

        # first create a "still running" record and attach it as last_run_id
        run_id = "run-overlap-1"
        repos().runs.create(run_id, "sch-wf", "", {}, "local")
        repos().runs.update(run_id, status="running")
        repos().schedules.update(item["id"], last_run_id=run_id)

        run_id, error, status = self.svc._fire(repos().schedules.get(item["id"]), "test")
        self.assertEqual(status, "skipped")
        self.assertEqual(run_id, "")
        self.assertIn("still in progress", error)
        repos().runs.delete(run_id)

    def test_manual_run_keeps_schedule(self):
        item = self._create()
        before = repos().schedules.get(item["id"])["next_run_at"]
        out = self.svc.run_now(item["id"], actor="tester")
        self.assertTrue(out["run_id"])
        self.assertEqual(repos().schedules.get(item["id"])["next_run_at"], before,
                         "a manual run must not change the schedule cadence")

    def test_update_recomputes_next(self):
        item = self._create(cron="0 2 * * *")
        before = repos().schedules.get(item["id"])["next_run_at"]
        self.svc.update(item["id"], cron="0 4 * * *")
        after = repos().schedules.get(item["id"])["next_run_at"]
        self.assertNotEqual(before, after)
        self.assertIn("04:00", after)

    def test_delete(self):
        item = self._create()
        self.svc.delete(item["id"])
        self.assertIsNone(repos().schedules.get(item["id"]))


class TestScheduleParams(unittest.TestCase):
    """A schedule must carry the pipeline's input parameters, not only its target.

    Before this the "new schedule" dialog had no parameter fields: a task that needed a value
    (region, feature flag, target version) silently ran on the workflow defaults, and the only
    way to change that was editing the yml by hand.
    """

    @classmethod
    def setUpClass(cls):
        write_workflow(PARAM_WORKFLOW, name="sch-params-wf")
        write_component(PARAM_COMPONENT, name="sch-params-comp")

    def setUp(self):
        self.svc = ScheduleService(repos=repos(), settings=SETTINGS,
                                   application_id="default")
        self._ids = []

    def tearDown(self):
        for sid in self._ids:
            try:
                repos().schedules.delete(sid)
            except Exception:      # noqa: BLE001 - cleanup must not mask the assertion
                pass

    def _create(self, **kw):
        base = {"name": "sch-params", "cron": "0 3 * * *", "kind": "run",
                "workflow": "sch-params-wf"}
        base.update(kw)
        item = self.svc.create(**base)
        self._ids.append(item["id"])
        return item

    def test_params_are_stored_and_returned(self):
        item = self._create(params={"sch_greeting": "hello", "sch_count": 3})
        self.assertEqual(item["params"], {"sch_greeting": "hello", "sch_count": 3})
        # a re-read must agree: the list page and the edit dialog both show this
        self.assertEqual(self.svc.get(item["id"])["params"],
                         {"sch_greeting": "hello", "sch_count": 3})

    def test_params_reach_the_run(self):
        item = self._create(params={"sch_greeting": "hi", "sch_count": 2})
        run_id, error, status = self.svc._fire(repos().schedules.get(item["id"]), "test")
        self.assertEqual(status, "fired", error)
        params = repos().runs.get(run_id)["params"]
        self.assertEqual(params.get("sch_greeting"), "hi")
        self.assertEqual(params.get("sch_count"), 2)

    def test_params_reach_a_release(self):
        # The release path merges the pipeline preset first and the schedule's values last
        item = self._create(kind="release", component="sch-params-comp", workflow="",
                            params={"sch_greeting": "release"})
        run_id, error, status = self.svc._fire(repos().schedules.get(item["id"]), "test")
        self.assertEqual(status, "fired", error)
        self.assertEqual(repos().runs.get(run_id)["params"].get("sch_greeting"), "release")

    def test_update_replaces_params_without_touching_the_rest(self):
        item = self._create(params={"sch_greeting": "a"})
        out = self.svc.update(item["id"], params={"sch_greeting": "b", "sch_extra": "kept"})
        self.assertEqual(out["params"], {"sch_greeting": "b", "sch_extra": "kept"})
        self.assertEqual(out["cron"], "0 3 * * *", "saving parameters must not move the schedule")

    def test_empty_object_clears_them(self):
        item = self._create(params={"sch_greeting": "a"})
        out = self.svc.update(item["id"], params={})
        self.assertEqual(out["params"], {}, "clearing the fields must clear the stored overrides")

    def test_non_object_rejected(self):
        with self.assertRaises(BadRequest):
            self._create(params="not-an-object")      # type: ignore[arg-type]

    def test_pipeline_label_names_the_binding(self):
        """Two schedules running the same workflow against different bindings must not look
        identical in the list: the label is the only clue about which defaults apply."""
        write_component(PARAM_COMPONENT_TWO, name="sch-params-two")
        default = self._create(kind="release", component="sch-params-two", workflow="")
        self.assertEqual(default["pipeline_label"], "sch-params-wf · staging",
                         "no explicit binding = the default one, shown as such")

        prod = self._create(name="sch-params-prod", kind="release",
                            component="sch-params-two", workflow="", pipeline_id="p2")
        self.assertEqual(prod["pipeline_label"], "production release",
                         "an explicit binding is shown by its display name")

        # An unknown binding is rejected at create time, so a stored schedule can only point at
        # a binding that existed then; a later removal shows up as invalid_reason instead.
        with self.assertRaises(BadRequest):
            self._create(name="sch-params-gone", kind="release",
                         component="sch-params-two", workflow="", pipeline_id="p9")


class TestScheduleApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for u in repos().users.list():
            repos().users.delete(u["id"])
        for limiter in (api_deps._LOGIN_LIMITER, api_deps._LOGIN_USER_LIMITER,
                        api_deps._RUN_LIMITER, api_deps._WRITE_LIMITER):
            limiter.reset()
        write_workflow(WORKFLOW, name="sch-wf")
        write_component(COMPONENT, name="sch-comp")
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "sch-admin", "password": PASSWORD})
        cls.admin = {"Authorization": f"Bearer {r.json()['token']}"}
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "sch-dev", "password": PASSWORD})
        cls.dev = {"Authorization": f"Bearer {r.json()['token']}"}
        cls.created = []

    @classmethod
    def tearDownClass(cls):
        try:
            for sid in cls.created:
                cls.client.delete(f"/api/v1/schedules/{sid}", headers=cls.admin)
            cls.client.__exit__(None, None, None)
        finally:
            for u in repos().users.list():
                repos().users.delete(u["id"])
            # This file starts a batch of runs and the bucket is process-wide -- reset it,
            # otherwise later test files hit 429 after accumulating 30/min (this really happened)
            for limiter in (api_deps._RUN_LIMITER, api_deps._WRITE_LIMITER):
                limiter.reset()

    def _create(self, who=None, **kw):
        body = {"name": "api-job", "cron": "0 3 * * *",
                "kind": "release", "component": "sch-comp"}
        body.update(kw)
        r = self.client.post("/api/v1/schedules", headers=who or self.admin, json=body)
        if r.status_code == 201:
            self.created.append(r.json()["id"])
        return r

    def test_admin_can_create(self):
        r = self._create()
        self.assertEqual(r.status_code, 201, r.text)

    def test_developer_cannot_create(self):
        r = self._create(who=self.dev)
        self.assertEqual(r.status_code, 403, r.text)

    def test_developer_can_list(self):
        self._create()
        r = self.client.get("/api/v1/schedules", headers=self.dev)
        self.assertEqual(r.status_code, 200, r.text)

    def test_pause_resume(self):
        sid = self._create().json()["id"]
        r = self.client.post(f"/api/v1/schedules/{sid}/pause", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["enabled"])
        self.assertEqual(r.json()["next_run_at"], "")
        r = self.client.post(f"/api/v1/schedules/{sid}/resume", headers=self.admin)
        self.assertTrue(r.json()["enabled"])
        self.assertTrue(r.json()["next_run_at"])

    def test_run_now(self):
        sid = self._create(cron="0 3 * * *").json()["id"]
        r = self.client.post(f"/api/v1/schedules/{sid}/run", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        run_id = r.json()["run_id"]
        self.assertTrue(run_id)
        # wait for it to finish before exiting: closing the TestClient resets the connection
        # pool, and the background engine would then raise "engine error" while still writing
        # to the database, turning the test output red
        wait_until(lambda: (repos().runs.get(run_id) or {}).get("status")
                   in ("success", "failed", "canceled"), timeout=30)

    def test_scheduled_run_parks_at_a_role_gate(self):
        """DEF-016: a `kind: run` schedule used to fire with the auto-approve default, so a
        `roles: [qa]` step ran unattended. It must park in `manual` until QA releases it."""
        write_workflow(ROLE_GATED, name="sch-role-gate")
        r = self._create(kind="run", component="", workflow="sch-role-gate")
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["id"]

        r = self.client.post(f"/api/v1/schedules/{sid}/run", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        run_id = r.json()["run_id"]
        self.assertTrue(run_id)
        wait_until(lambda: any(row["name"] == "sign-off" and row["status"] == "waiting"
                               for row in repos().steps.list_by_run(run_id)), timeout=20)
        # A parked run is not terminal: cancel it so it does not hold the active-run quota and
        # does not leak into later cases
        self.client.post(f"/api/v1/runs/{run_id}/cancel", headers=self.admin)

    def test_scheduled_release_parks_at_a_role_gate(self):
        """DEF-016 (kind: release): ReleaseService delegates to RunService, so the role gate
        holds for the release-schedule path too — not only `kind: run`."""
        write_workflow(ROLE_GATED, name="sch-role-gate")
        write_component(ROLE_GATED_COMPONENT, name="sch-role-comp")
        r = self._create(component="sch-role-comp")
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["id"]

        r = self.client.post(f"/api/v1/schedules/{sid}/run", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        run_id = r.json()["run_id"]
        self.assertTrue(run_id)
        wait_until(lambda: any(row["name"] == "sign-off" and row["status"] == "waiting"
                               for row in repos().steps.list_by_run(run_id)), timeout=20)
        self.client.post(f"/api/v1/runs/{run_id}/cancel", headers=self.admin)

    def test_bad_cron_returns_400(self):
        r = self._create(cron="99 * * * *")
        self.assertEqual(r.status_code, 400, r.text)

    def test_worker_status(self):
        r = self.client.get("/api/v1/schedules/worker", headers=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("running", r.json())


if __name__ == "__main__":
    unittest.main()
