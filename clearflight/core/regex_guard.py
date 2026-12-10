"""Shared guard for user-controlled regular expressions (R-01).

The standard ``re`` module has no timeout, so a catastrophic pattern stalls the worker
that evaluates it. The previous guard tried to catch that shape by matching a regex
against the *source text* of the pattern; that cannot see through nested groups, so
shapes like ``((a)+)+b`` and ``(a+){2,}$`` slipped through and backtracked exponentially.

This module walks the parsed AST (``sre_parse``) instead, so nesting is handled
structurally: a repeat whose body holds another repeat or an alternation is the
canonical exponential-backtracking shape and is refused. A plain ``(a|b)+`` is *not*
refused -- ``sre_parse`` folds it into a character class, which is linear -- so the
guard is both stricter and more precise than the text-matching version it replaces.
"""
from __future__ import annotations

import warnings
from typing import Any, List, Sequence, Tuple

with warnings.catch_warnings():
    # sre_parse is deprecated since 3.11 but remains the only stdlib way to inspect a
    # compiled pattern's structure without pulling in a third-party regex engine.
    warnings.simplefilter("ignore", DeprecationWarning)
    import sre_parse

#: A user-controlled regex must be bounded. The length cap plus the structural walk
#: below reject the shapes that explode exponentially.
MAX_REGEX_LEN = 200

#: Bound the haystack too: a pathological pattern combined with a very long line
#: multiplies the backtracking. `lineinfile` searches only this many characters of a
#: line (belt and braces on top of the pattern-shape guard).
MAX_LINE_LEN = 4096


class UnsafeRegexError(ValueError):
    """A user-controlled regex was refused as unsafe to evaluate."""


def _subpatterns_contain_repeat_or_branch(seq: Sequence[Tuple[Any, Any]]) -> bool:
    """True if `seq` holds a repeat or an alternation at any depth.

    Groups and lookarounds are transparent for this test: the point is whether a
    quantified body can, somewhere inside it, branch or quantify again.
    """
    for op, av in seq:
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT, sre_parse.BRANCH):
            return True
        if op is sre_parse.SUBPATTERN:
            if _subpatterns_contain_repeat_or_branch(av[-1]):
                return True
        if op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
            if _subpatterns_contain_repeat_or_branch(av[1]):
                return True
    return False


def _has_nested_repeat(seq: Sequence[Tuple[Any, Any]]) -> bool:
    """True if `seq` contains a repeat whose body holds another repeat or a branch."""
    for op, av in seq:
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            _min, _max, body = av
            if _subpatterns_contain_repeat_or_branch(body):
                return True
            if _has_nested_repeat(body):
                return True
        elif op is sre_parse.SUBPATTERN:
            if _has_nested_repeat(av[-1]):
                return True
        elif op is sre_parse.BRANCH:
            for sub in av[1]:
                if _has_nested_repeat(sub):
                    return True
        elif op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
            if _has_nested_repeat(av[1]):
                return True
    return False


def check_regex_safe(pattern: str) -> None:
    """Raise UnsafeRegexError on a regex that is too long or shaped to backtrack
    exponentially. A non-string pattern is also refused. A syntactically invalid pattern
    raises the underlying `re.error`, so callers can still tell "not a valid regex" apart
    from "valid but unsafe"."""
    if not isinstance(pattern, str):
        raise UnsafeRegexError("regex pattern must be a string")
    if len(pattern) > MAX_REGEX_LEN:
        raise UnsafeRegexError(f"regex pattern too long (max {MAX_REGEX_LEN} characters)")
    # `re.error` from a bad pattern propagates to the caller on purpose.
    parsed: List[Tuple[Any, Any]] = sre_parse.parse(pattern)
    if _has_nested_repeat(parsed):
        raise UnsafeRegexError(
            "regex pattern nests a quantifier or alternation inside a quantified group, "
            "e.g. (a+)+ or (a|aa)+, which can backtrack exponentially; rewrite it "
            "without nesting")
