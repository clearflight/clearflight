"""Cron edge cases, schedule state and component drift.

Six cases, each one a schedule state that used to be reachable and wrong.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _harness import SETTINGS, repos, write_component, write_workflow  # noqa: E402

from clearflight.services import cron  # noqa: E402
from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.schedules import ScheduleService  # noqa: E402

WF = """
name: p4-test
stages:
  - name: s
    steps:
      - name: x
        module: shell
        args: {cmd: "echo p4"}
"""

COMP = """
name: p4-test-comp
display: P4 test component
pipelines:
  - id: p1
    name: p4-test
    env: default
"""


def _past(now: datetime, minutes: int = 10) -> str:
    return (now - timedelta(minutes=minutes)).replace(microsecond=0).isoformat()


class TestCronWeekday(unittest.TestCase):
    """#1: the weekday field must not normalize 7 into 0 too early."""

    def test_full_range_means_every_day(self):
        spec = cron.parse("0 0 * * 0-7")
        self.assertEqual(spec.weekdays, set(range(7)), "0-7 should equal every day")

    def test_weekend_range(self):
        spec = cron.parse("0 0 * * 5-7")
        self.assertEqual(spec.weekdays, {5, 6, 0}, "5-7 = Friday, Saturday, Sunday")

    def test_one_to_seven(self):
        spec = cron.parse("0 0 * * 1-7")
        self.assertEqual(spec.weekdays, set(range(7)))

    def test_sunday_aliases(self):
        self.assertEqual(cron.parse("0 0 * * 7").weekdays, {0})
        self.assertEqual(cron.parse("0 0 * * 0").weekdays, {0})
        self.assertEqual(cron.parse("0 0 * * 7-7").weekdays, {0})

    def test_step_over_sunday_range(self):
        self.assertEqual(cron.parse("0 0 * * 0-7/2").weekdays, {0, 2, 4, 6})

    def test_describe_marks_every_weekday(self):
        text = cron.describe("0 0 * * 0,6")
        self.assertIn("Sat", text, f"must not render as 'Sunday, six': {text}")


class TestScheduleState(unittest.TestCase):
    """#2 / #3: a skip must not clear last_run_id, a deferral must not clear last_run_at."""

    def setUp(self):
        write_workflow(WF, name="p4-test")
        self.svc = ScheduleService(repos(), SETTINGS, application_id="default")
        self.now = datetime.now().astimezone()
        self.ids = []

    def tearDown(self):
        for sid in self.ids:
            try:
                repos().schedules.delete(sid)
            except Exception:  # noqa: BLE001
                pass
        try:
            repos().runs.delete("p4-running-test")
        except Exception:  # noqa: BLE001
            pass

    def _new(self, name: str) -> str:
        out = self.svc.create(name=name, cron="*/5 * * * *", kind="run",
                              workflow="p4-test", enabled=True)
        self.ids.append(out["id"])
        return out["id"]

    def test_skip_keeps_last_run_id(self):
        sid = self._new("p4-skip")
        rid = "p4-running-test"
        repos().runs.create(rid, "p4-test", "", {}, "local")
        repos().runs.update(rid, status="running")
        repos().schedules.update(sid, last_run_id=rid, next_run_at=_past(self.now))

        fired = [f for f in self.svc.tick(now=self.now) if f["schedule_id"] == sid]
        self.assertTrue(fired and fired[0]["status"] == "skipped", f"should have skipped: {fired}")
        self.assertEqual(repos().schedules.get(sid)["last_run_id"], rid,
                         "a skip must not clear last_run_id, otherwise overlap protection "
                         "only works once")

        # On the second due time the previous one is still running -> must skip again
        repos().schedules.update(sid, next_run_at=_past(self.now))
        again = [f for f in self.svc.tick(now=self.now) if f["schedule_id"] == sid]
        self.assertTrue(again and again[0]["status"] == "skipped",
                        f"the second tick must skip too (otherwise two concurrent releases): "
                        f"{again}")

    def test_resync_keeps_last_run_at(self):
        sid = self._new("p4-resync")
        keep = "2026-10-01T00:00:00+08:00"
        repos().schedules.update(sid, next_run_at=_past(self.now, 120), last_run_at=keep)
        self.svc.resync(now=self.now)
        row = repos().schedules.get(sid)
        self.assertEqual(row["last_run_at"], keep, "deferral must not touch last_run_at")
        self.assertTrue(row["updated_at"], "deferral must not set updated_at to an empty string")
        self.assertGreater(row["next_run_at"], _past(self.now, 60))


class TestComponentDrift(unittest.TestCase):
    """#4 / #5: a bad definition is rejected at the door; a missing component must be flagged
    on the schedule."""

    def setUp(self):
        write_workflow(WF, name="p4-test")
        self.ids = []

    def tearDown(self):
        for sid in self.ids:
            try:
                repos().schedules.delete(sid)
            except Exception:  # noqa: BLE001
                pass

    def test_malformed_definition_is_rejected_at_the_door(self):
        """Using `workflow` where `name` belongs is refused when the component is created.

        It used to be dropped by the file scanner, which meant the component silently vanished
        from the list; a create request now fails instead, so nothing half-built is stored.
        """
        from clearflight.components import ComponentError

        with self.assertRaises(ComponentError):
            write_component("""
name: p4-bad-comp
display: broken component
pipelines:
  - workflow: p4-test
""")
        svc = ComponentService(SETTINGS, repos(), application_id="default")
        self.assertNotIn("p4-bad-comp", [c["name"] for c in svc.list()])

    def test_invalid_reason_when_component_removed(self):
        write_component(COMP, name="p4-test-comp")
        svc = ScheduleService(repos(), SETTINGS, application_id="default")
        out = svc.create(name="p4-drift", cron="*/5 * * * *", kind="release",
                         component="p4-test-comp", pipeline="p4-test", enabled=True)
        self.ids.append(out["id"])
        self.assertEqual(svc.get(out["id"])["invalid_reason"], "",
                         "no warning while the component still exists")

        # Deleting the component is what breaks the schedule
        repos().components.delete("default", "p4-test-comp")
        reason = svc.get(out["id"])["invalid_reason"]
        self.assertIn("no longer exists", reason,
                      f"a deleted component must be flagged: {reason}")

        now = datetime.now().astimezone()
        repos().schedules.update(out["id"], next_run_at=_past(now))
        fired = [f for f in svc.tick(now=now) if f["schedule_id"] == out["id"]]
        self.assertTrue(fired, "it should try once when due")
        self.assertIn("[Configuration is no longer valid]", fired[0]["error"],
                      f"the error must show at a glance that this is a config problem: "
                      f"{fired[0]['error']}")


if __name__ == "__main__":
    unittest.main()
