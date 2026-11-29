"""Small semantic-version helpers: they only answer "what should the next version be".

Principle: **never raise**. Version inference only prefills a default value for the
frontend input box; when it cannot infer anything it returns the input unchanged and
lets the user fill it in.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

# v1.0.0 / 1.0.0-rc1 / 1.0.0+build5 / 1.2 / 2 / 2024.06.01
_VER_RE = re.compile(r"^(?P<prefix>[vV]?)(?P<nums>\d+(?:\.\d+)*)(?:[-+].*)?$")

DEFAULT_VERSION = "0.1.0"


def parse_version(text: Optional[str]) -> Tuple[List[int], str, bool]:
    """Split into (numeric segments, prefix, parseable flag)."""
    raw = (text or "").strip()
    m = _VER_RE.match(raw)
    if not m:
        return [], "", False
    nums = [int(x) for x in m.group("nums").split(".")]
    return nums, m.group("prefix"), True


def bump_patch(version: Optional[str]) -> str:
    """Bump the last segment: 1.0.0 -> 1.0.1, 1.2 -> 1.2.1, 2 -> 2.0.1."""
    nums, prefix, ok = parse_version(version)
    if not ok:
        return (version or "").strip()
    while len(nums) < 3:
        nums.append(0)
    nums = nums[:3]
    nums[2] += 1
    return prefix + ".".join(str(n) for n in nums)


def next_version(current: Optional[str], fallback: str = DEFAULT_VERSION) -> str:
    """Suggested version for the next release.

    - No history (first release) -> use the component's declared default_version (or
      fallback), and **do not +1**
    - Parseable -> bump patch (keep the v prefix, drop the -rc/+build suffix)
    - Not parseable (rel-2024 / latest) -> return as-is and let the user fill it in
    """
    raw = (current or "").strip()
    if not raw:
        return (fallback or DEFAULT_VERSION).strip() or DEFAULT_VERSION
    return bump_patch(raw)
