"""DEF-025: a NUL byte in step output must not crash the step write.

A child printing `\\x00` is valid UTF-8, so the `errors="replace"` decoder lets it through;
PostgreSQL TEXT columns reject it, and the whole stdout/stderr write used to fail, taking the
lines printed before the NUL down with it. The fix replaces NUL with a visible literal at the
persistence boundary, keeps every other line, and the step succeeds.
"""

from __future__ import annotations

import unittest

from clearflight.engine import Engine
from clearflight.schema import load_workflow_file

from _harness import SETTINGS, repos, wait_until, write_workflow  # noqa: E402


NUL_WF = """
name: nul-out
stages:
  - name: emit
    steps:
      - name: out
        module: command
        args: { cmd: 'printf "line1\\nA\\0B\\nline2\\n"' }
"""


class TestOutputNul(unittest.TestCase):
    def test_nul_in_stdout_does_not_crash_and_keeps_other_lines(self):
        wf = load_workflow_file(write_workflow(NUL_WF, name="nul-out"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf)
        self.addCleanup(lambda: repos().runs.delete(run_id))

        wait_until(lambda: (repos().runs.get(run_id) or {}).get("status") == "success",
                   timeout=20)

        row = None
        for s in repos().steps.list_by_run(run_id):
            if s["name"] == "out":
                row = s
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "success")
        stdout = row["stdout"] or ""
        self.assertIn("line1", stdout)
        self.assertIn("line2", stdout)
        self.assertNotIn("\x00", stdout)
        # The NUL was replaced with a visible literal, not silently dropped
        self.assertIn("\\x00", stdout)


if __name__ == "__main__":
    unittest.main()
