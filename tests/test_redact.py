"""Runtime redaction capacity caps (N-03).

The registry must fail closed when a run registers more secret values than it can mask:
the overflow is loud (an ERROR log) and the run's persisted output is withheld, never
leaked in plaintext.
"""
from __future__ import annotations

import unittest

from clearflight import redact


class RedactBudgetTest(unittest.TestCase):
    def tearDown(self):
        # Leave the module-level registry as this test found it.
        for rid in list(redact._REG):
            redact.clear(rid)

    def _values(self, n: int) -> list:
        return [f"SECRET-{i:04d}" for i in range(n)]

    def test_within_budget_masks(self):
        rid = "r-within"
        redact.register(rid, self._values(50), force=True)
        self.assertNotIn(rid, redact._overflow)
        self.assertEqual(redact.mask_text(rid, "x SECRET-0049 y"), "x ******** y")

    def test_overflow_withholds_output(self):
        rid = "r-overflow"
        redact.register(rid, self._values(250), force=True)
        # Only the first MAX_VALUES_PER_RUN values are kept; the run is marked and its
        # output is withheld rather than leaked.
        self.assertIn(rid, redact._overflow)
        self.assertEqual(len(redact.values_of(rid)), redact.MAX_VALUES_PER_RUN)
        self.assertEqual(redact.mask_text(rid, "leak SECRET-0249"),
                         redact.OVERFLOW_SENTINEL)

    def test_clear_resets_overflow_flag(self):
        rid = "r-clear"
        redact.register(rid, self._values(250), force=True)
        self.assertIn(rid, redact._overflow)
        redact.clear(rid)
        self.assertNotIn(rid, redact._overflow)
        self.assertNotIn(rid, redact._REG)

    def test_oldest_run_evicted_beyond_max_runs(self):
        for i in range(redact.MAX_RUNS + 1):
            redact.register(f"r-evict-{i:04d}", [f"SECRET-{i:04d}"], force=True)
        self.assertLessEqual(len(redact._REG), redact.MAX_RUNS)
        self.assertNotIn("r-evict-0000", redact._REG)


if __name__ == "__main__":
    unittest.main()
