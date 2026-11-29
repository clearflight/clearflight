"""Phase-7 audit fixes: the three defects that could lose data or misreport state.

Covered here:
1. A corrupt `secret.key` is refused instead of being overwritten (which would make every
   stored credential undecryptable).
2. The release ledger shares the run terminal-state list, so a timed-out run can no longer
   leave its release pending forever.
3. `cron.describe()` reports the weekday constraint together with the month, and says
   `hour 02` rather than `hours 02-02` for a single hour.
4. The traditional-Chinese dictionary has no entries left holding English text.
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clearflight.core import crypto  # noqa: E402
from clearflight.core.config import Settings, get_settings  # noqa: E402
from clearflight.repositories.releases import TERMINAL  # noqa: E402
from clearflight.repositories.runs import TERMINAL_STATUSES  # noqa: E402
from clearflight.services import cron  # noqa: E402

WEB_JS = Path(__file__).resolve().parent.parent / "web" / "js"


class TestCorruptKeyFileIsRefused(unittest.TestCase):
    """A key file that cannot be read must stop startup, never be replaced."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "secret.key"
        self._orig_secret = get_settings().secret_key
        self._orig_data_dir = get_settings().data_dir
        crypto.reset_cache()
        self.addCleanup(crypto.reset_cache)
        self.addCleanup(setattr, get_settings(), "data_dir", self._orig_data_dir)

    def _settings(self) -> Settings:
        s = get_settings()
        s.secret_key = ""                      # force the file branch
        s.data_dir = Path(self._tmp.name)
        self.addCleanup(lambda: setattr(s, "secret_key", self._orig_secret))
        return s

    def test_invalid_content_raises_and_keeps_the_file(self):
        self.path.write_text("this is not a fernet key\n", encoding="utf-8")
        s = self._settings()
        with self.assertRaises(crypto.CredentialCryptoError):
            crypto.verify_key_file(s)
        # The file must be untouched: overwriting it silently would destroy the key
        self.assertEqual(self.path.read_text(encoding="utf-8"), "this is not a fernet key\n")

    def test_load_key_refuses_instead_of_generating(self):
        self.path.write_text("garbage\n", encoding="utf-8")
        s = self._settings()
        with self.assertRaises(crypto.CredentialCryptoError):
            crypto._load_key(s)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "garbage\n")

    def test_status_reports_the_problem_without_crashing(self):
        """`/system/health` must answer with the problem spelled out, not 500."""
        self.path.write_text("garbage\n", encoding="utf-8")
        self._settings()
        crypto.reset_cache()
        st = crypto.status()
        self.assertEqual(st["mode"], "error")
        self.assertFalse(st["enabled"])
        self.assertIn("valid Fernet key", st["reason"])

    def test_missing_file_is_fine(self):
        s = self._settings()
        crypto.verify_key_file(s)     # no file -> nothing to verify


class TestReleaseTerminalStates(unittest.TestCase):
    def test_shares_the_run_terminal_list(self):
        self.assertIs(TERMINAL, TERMINAL_STATUSES)

    def test_timed_out_and_skipped_are_terminal(self):
        for state in ("timed_out", "skipped"):
            self.assertIn(state, TERMINAL,
                          f"{state} runs must write back to the release ledger")


class TestCronDescribeAccuracy(unittest.TestCase):
    def test_month_with_weekday_keeps_the_weekday(self):
        text = cron.describe("0 0 * 6 1")          # every Monday in June
        self.assertIn("Mon", text)
        self.assertIn("Jun", text)
        self.assertNotIn("Every year in Jun", text,
                         "dropping the weekday makes it read as every day in June")

    def test_month_with_weekday_range(self):
        text = cron.describe("0 9 * 1-3 1-5")      # weekdays in Jan-Mar
        for day in ("Mon", "Fri"):
            self.assertIn(day, text)
        self.assertIn("Jan", text)

    def test_single_hour_is_not_a_range(self):
        self.assertNotIn("02–02", cron.describe("* 2 * * *"))
        self.assertIn("hour 02", cron.describe("* 2 * * *"))

    def test_all_seven_weekdays_reads_as_every_day(self):
        self.assertEqual(cron.describe("0 0 * * 0-7"), "Every day at 00:00")

    def test_weekday_range_orders_monday_first(self):
        self.assertEqual(cron.describe("0 0 * * 5-7"), "Every Fri, Sat, Sun at 00:00")


class TestTraditionalDictionaryComplete(unittest.TestCase):
    def test_no_entry_left_in_english(self):
        path = WEB_JS / "i18n" / "zh-TW.js"
        body = path.read_text(encoding="utf-8")
        pairs = re.findall(r"^  '((?:\\.|[^'\\])*)': '((?:\\.|[^'\\])*)',$", body, re.M)
        self.assertGreater(len(pairs), 900)
        untranslated = [k for k, v in pairs
                        if not re.search(r"[\u4e00-\u9fff]", v)
                        and re.search(r"[A-Za-z]{3}", k)]
        self.assertEqual(untranslated, [],
                         f"{len(untranslated)} zh-TW entries still hold English text")


if __name__ == "__main__":
    unittest.main()
