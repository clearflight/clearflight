"""User-controlled regexes must be bounded (N-06).

The standard `re` module has no timeout, so a catastrophic pattern such as `((a+)+)$`
stalls the worker that evaluates it. The policy layer rejects those shapes at save time and
fails safe at match time; the lineinfile module reports an invalid regexp as a clean failure
instead of raising.
"""
from __future__ import annotations

import unittest

from clearflight.services import policy


class PolicyRegexTest(unittest.TestCase):
    def test_nested_quantifier_rejected(self):
        for pat in ("((a+)+)$", "(.*)*", "(a|aa)+", r"(\w+)+\s*$",
                    # Shapes the old text-matching guard let through (R-01):
                    "((a)+)+b", "(a+){2,}$", "(a{1,3})+$", "(.*a){10}$"):
            with self.assertRaises(ValueError, msg=pat):
                policy._check_regex_safe(pat)

    def test_plain_group_quantifier_accepted(self):
        # A quantified group over a character class, e.g. (a|b)+, folds into a linear
        # character class and must not be refused by the structural walk.
        policy._check_regex_safe("(a|b)+")

    def test_overlong_pattern_rejected(self):
        with self.assertRaises(ValueError):
            policy._check_regex_safe("a" * (policy.MAX_REGEX_LEN + 1))

    def test_plain_pattern_accepted(self):
        policy._check_regex_safe(r"^build-.*$")
        policy._check_regex_safe(r"deploy|release")

    def test_match_text_fails_safe_on_dangerous_pattern(self):
        # A catastrophic pattern must return False quickly, not hang or raise.
        self.assertFalse(policy._match_text("a" * 30 + "b", "((a+)+)$", "regex"))
        # A normal pattern still matches.
        self.assertTrue(policy._match_text("build-web", r"^build-.*$", "regex"))

    def test_lint_rules_rejects_dangerous_regex(self):
        rules = [{"id": "r1", "type": "require_stage",
                  "name": "((a+)+)$", "match": "regex"}]
        errors = policy.lint_rules(rules)
        self.assertTrue(any("not a safe regex" in e for e in errors), errors)

    def test_lint_rules_accepts_plain_regex(self):
        rules = [{"id": "r1", "type": "require_stage",
                  "name": r"^build-.*$", "match": "regex"}]
        self.assertEqual(policy.lint_rules(rules), [])


if __name__ == "__main__":
    unittest.main()
