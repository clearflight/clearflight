"""P1-3: retry backoff (fixed/exponential + max_delay + jitter) and workflow-level timeout."""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, wait_until  # noqa: E402

from clearflight.engine import Engine, _retry_delay_for  # noqa: E402
from clearflight.schema import Step, load_workflow_dict  # noqa: E402


def _step(**kw) -> Step:
    base = {"name": "s", "module": "command", "args": {"cmd": "true"}}
    base.update(kw)
    return Step(**base)


class RetryBackoffTestCase(unittest.TestCase):
    def test_fixed_default(self):
        st = _step(retries=3, retry_delay=2.0)
        self.assertEqual(st.retry_backoff, "fixed")
        self.assertEqual([_retry_delay_for(st, i) for i in (1, 2, 3)], [2.0, 2.0, 2.0])

    def test_exponential(self):
        st = _step(retries=4, retry_delay=1.0, retry_backoff="exponential")
        self.assertEqual([_retry_delay_for(st, i) for i in (1, 2, 3, 4)],
                         [1.0, 2.0, 4.0, 8.0])

    def test_exponential_capped_by_max_delay(self):
        st = _step(retries=5, retry_delay=1.0, retry_backoff="exponential",
                   retry_max_delay=3.0)
        self.assertEqual([_retry_delay_for(st, i) for i in (1, 2, 3, 4)],
                         [1.0, 2.0, 3.0, 3.0])

    def test_jitter_within_bounds(self):
        st = _step(retries=1, retry_delay=10.0, retry_jitter=0.5)
        for _ in range(30):
            d = _retry_delay_for(st, 1)
            self.assertGreaterEqual(d, 5.0)
            self.assertLessEqual(d, 15.0)

    def test_schema_rejects_bad_values(self):
        with self.assertRaises(Exception):
            _step(retry_jitter=1.5)
        with self.assertRaises(Exception):
            _step(retry_backoff="linear")   # not in the enum
        with self.assertRaises(Exception):
            _step(retries=-1)


class WorkflowTimeoutTestCase(unittest.TestCase):
    def _engine(self):
        return Engine(settings=SETTINGS)

    def test_workflow_timeout_marks_timed_out(self):
        wf = load_workflow_dict({
            "name": "wf-timeout", "timeout": 2,
            "stages": [{"name": "s", "steps": [
                {"name": "nap", "module": "shell", "args": {"cmd": "sleep 30"}}]}],
        })
        t0 = time.time()
        run = self._engine().run_sync(wf)
        elapsed = time.time() - t0
        self.assertEqual(run["status"], "timed_out")
        self.assertIn("timed out", run["message"])
        self.assertLess(elapsed, 15)  # far less than sleep 30

    def test_no_timeout_runs_normal(self):
        wf = load_workflow_dict({
            "name": "wf-fast",
            "stages": [{"name": "s", "steps": [
                {"name": "echo", "module": "command", "args": {"cmd": "echo hi"}}]}],
        })
        run = self._engine().run_sync(wf)
        self.assertEqual(run["status"], "success")

    def test_schema_rejects_non_positive_timeout(self):
        with self.assertRaises(Exception):
            load_workflow_dict({"name": "x", "timeout": 0,
                                "stages": [{"name": "s", "steps": [
                                    {"name": "a", "module": "command",
                                     "args": {"cmd": "true"}}]}]})

    def test_retry_actually_retries_then_succeeds(self):
        """Fails twice then succeeds: verify retries really run the configured number of times
        and the backoff can be interrupted by cancel."""
        marker = SETTINGS.workspace_dir("p13-retry-marker")
        Path(marker).mkdir(parents=True, exist_ok=True)
        flag = Path(marker) / "attempts"
        if flag.exists():
            flag.unlink()
        wf = load_workflow_dict({
            "name": "wf-retry",
            "stages": [{"name": "s", "steps": [{
                "name": "flaky", "module": "shell",
                "args": {"cmd": f"""
c=$(cat {flag} 2>/dev/null || echo 0); c=$((c+1)); echo $c > {flag}
if [ "$c" -lt 3 ]; then exit 1; fi
"""},
                "retries": 3, "retry_delay": 0.1,
                "retry_backoff": "exponential", "retry_max_delay": 0.3,
            }]}],
        })
        run = self._engine().run_sync(wf)
        self.assertEqual(run["status"], "success")
        self.assertEqual(int(flag.read_text().strip()), 3)

    def test_cancel_during_backoff_stops_promptly(self):
        """Cancel during the backoff wait: it must not sleep through retry_delay but stop
        quickly."""
        eng = self._engine()
        wf = load_workflow_dict({
            "name": "wf-cancel-backoff",
            "stages": [{"name": "s", "steps": [{
                "name": "always-fail", "module": "command",
                "args": {"cmd": "exit 1"},
                "retries": 5, "retry_delay": 20.0,
            }]}],
        })
        run_id_holder = {}

        def _submit():
            run_id_holder["id"] = eng.submit(wf)

        _submit()
        run_id = run_id_holder["id"]
        time.sleep(0.8)          # let it enter the first retry backoff
        t0 = time.time()
        eng.cancel(run_id)
        wait_until(lambda: (eng.repos.runs.get(run_id) or {}).get("status")
                   in ("canceled", "failed"), timeout=10)
        self.assertLess(time.time() - t0, 5)   # not stuck on the 20s backoff
        self.assertEqual(eng.repos.runs.get(run_id)["status"], "canceled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
