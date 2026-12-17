"""Rerun scope: the whole downstream chain (default) or just the one step.

Rerunning a step used to have exactly one meaning: the step and everything that consumed its
output. That is the safe default — downstream must not read a half-new, half-old workspace —
but it is not always what the operator wants. When the downstream results are already good
and only one step needs another try, re-running the whole chain throws away work.

`mode="all"` keeps the old behaviour and stays the default; `mode="only"` resets the target
alone and deliberately leaves downstream results *and their approvals* as they are.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402

from clearflight.api.schemas.runs import RerunIn  # noqa: E402
from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import load_workflow_file  # noqa: E402
from clearflight.services.errors import BadRequest  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

SCOPE = """
name: rr-scope
stages:
  - name: s1
    steps:
      - {name: a, module: shell, args: {cmd: "echo a >> {log}"}}
      - {name: b, needs: [a], module: shell, args: {cmd: "echo b >> {log}"}}
      - {name: c, needs: [b], module: shell, args: {cmd: "echo c >> {log}"}}
"""

GATES = """
name: rr-scope-gates
stages:
  - name: s
    steps:
      - name: first
        module: shell
        args: {cmd: "echo first"}
        trigger: manual
      - name: second
        needs: [first]
        module: shell
        args: {cmd: "echo second"}
        trigger: manual
"""


def _fill(text: str, **kw) -> str:
    """Replace placeholders such as `{log}` (not str.format: flow-style YAML has braces)."""
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def _tmp(name: str) -> Path:
    p = Path(SETTINGS.data_dir) / "tmp-tests" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        p.unlink()
    return p


class _Case(unittest.TestCase):
    def setUp(self):
        from clearflight import engine as engine_mod

        self.engine = Engine(settings=SETTINGS, repos=repos())
        self._prev_engine = engine_mod._ENGINE
        engine_mod._ENGINE = self.engine
        self.svc = RunService(settings=SETTINGS, repos=repos())
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            for _ in range(400):
                if not self.engine.is_active(rid):
                    break
                time.sleep(0.02)
            try:
                repos().runs.delete(rid)
            except Exception:
                pass
        from clearflight import engine as engine_mod

        engine_mod._ENGINE = self._prev_engine

    def _run(self, text: str, name: str):
        wf = load_workflow_file(write_workflow(text, name=name))
        run = self.engine.run_sync(wf)
        self._runs.append(run["id"])
        return run["id"], wf

    def _wait(self, rid: str, timeout: float = 20.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if not self.engine.is_active(rid):
                return
            time.sleep(0.03)
        self.fail("rerun did not finish before the timeout")

    @staticmethod
    def _step(rid: str, name: str):
        for row in repos().steps.list_by_run(rid):
            if row["name"] == name:
                return row
        return None

    def _status(self, rid: str, name: str) -> str:
        row = self._step(rid, name)
        return row["status"] if row else "-"


class TestRerunScope(_Case):
    def test_only_reruns_the_target_and_leaves_downstream_results(self):
        log = _tmp("scope-only.log")
        rid, wf = self._run(_fill(SCOPE, log=log), "rr-scope-only")
        self.assertEqual(log.read_text().split(), ["a", "b", "c"])

        self.assertTrue(self.engine.submit_rerun(wf, rid, "s1", "b", include_downstream=False))
        self._wait(rid)

        # Only `b` ran again: `c` did not append a line, and it keeps its success.
        self.assertEqual(log.read_text().split(), ["a", "b", "c", "b"])
        self.assertEqual(self._status(rid, "c"), "success")
        self.assertEqual(repos().runs.get(rid)["status"], "success")

    def test_default_reruns_the_downstream_chain(self):
        log = _tmp("scope-all.log")
        rid, wf = self._run(_fill(SCOPE, log=log), "rr-scope-all")
        self.assertEqual(log.read_text().split(), ["a", "b", "c"])

        self.assertTrue(self.engine.submit_rerun(wf, rid, "s1", "b"))
        self._wait(rid)

        self.assertEqual(log.read_text().split(), ["a", "b", "c", "b", "c"])

    def test_only_keeps_downstream_approval(self):
        wf = load_workflow_file(write_workflow(GATES, name="rr-scope-gates"))
        run_id = self.engine.submit(wf)
        self._runs.append(run_id)
        wait_until(lambda: self._status(run_id, "first") == "waiting", timeout=20)
        self.engine.trigger_step(run_id, "s", "first")
        wait_until(lambda: self._status(run_id, "second") == "waiting", timeout=20)
        self.engine.trigger_step(run_id, "s", "second")
        self._wait(run_id)
        self.assertTrue(self._step(run_id, "second")["approved_at"])

        # Rerun `first` alone: it goes back to waiting for a person, `second` and the fact
        # that a person approved it are left alone.
        self.assertTrue(self.engine.submit_rerun(
            wf, run_id, "s", "first", include_downstream=False))
        wait_until(lambda: self._status(run_id, "first") == "waiting", timeout=20)

        self.assertEqual(self._status(run_id, "second"), "success")
        self.assertTrue(self._step(run_id, "second")["approved_at"])
        self.assertFalse(self._step(run_id, "first")["approved_at"])

        # Release the gate so tearDown does not wait on an active run.
        self.engine.trigger_step(run_id, "s", "first")
        self._wait(run_id)


class TestRerunModeValidation(unittest.TestCase):
    def test_schema_rejects_an_unknown_mode(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            RerunIn(stage="s", step="b", mode="sometimes")

    def test_service_rejects_an_unknown_mode(self):
        with self.assertRaises(BadRequest):
            RunService(settings=SETTINGS, repos=repos()).rerun(
                "000000000000", "s", "b", mode="sometimes")


if __name__ == "__main__":
    unittest.main()
