"""Labels (`tags:` on components, `tags_json` on releases) — one set of rules for both.

The two domains label different things (a component = "how this application releases"; a
release = "the night we hot-fixed that one") but a human reading a chip row cannot tell which
store it came from. So the limits and the normalisation live here: same 32 characters, same
"no spaces", same case-insensitive identity. Two copies would drift, and the first symptom
would be `prod` on a release not matching `Prod` on a component.
"""
from __future__ import annotations

from typing import List, Optional

from .errors import BadRequest

# A chip row longer than this stops being readable, and a pasted wall of text must not turn
# into 400 labels on one object.
MAX_LABELS = 20
MAX_LABEL_LEN = 32
MAX_BATCH = 200


def clean_labels(values: Optional[List[str]], *, kind: str = "add") -> List[str]:
    """Normalise labels: trim, drop a leading `#`, dedupe case-insensitively, keep the spelling.

    `prod` and `Prod` are the same label to a human, so they must be the same label in the row --
    otherwise the filter chips multiply and "show everything tagged prod" quietly misses half of
    them. Spaces are rejected instead of silently rewritten: `core api` becoming `coreapi` would
    be a different label than the user typed.
    """
    out: List[str] = []
    seen = set()
    for raw in values or []:
        text = str(raw or "").strip().lstrip("#").strip()
        if not text:
            raise BadRequest(f"A label cannot be empty ({kind})")
        if len(text) > MAX_LABEL_LEN:
            raise BadRequest(f"Label is too long (max {MAX_LABEL_LEN} characters): {text}")
        if any(c.isspace() for c in text) or any(ord(c) < 32 for c in text):
            raise BadRequest(f"Label cannot contain spaces: {text}")
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    if len(out) > MAX_LABELS:
        raise BadRequest(f"At most {MAX_LABELS} labels per request")
    return out


def merge_labels(before: List[str], add: List[str], remove: List[str]) -> List[str]:
    """Apply add/remove. Removal wins over addition of the same label in one request."""
    dropped = {t.casefold() for t in remove}
    after = [t for t in before if str(t).casefold() not in dropped]
    present = {t.casefold() for t in after}
    for tag in add:
        if tag.casefold() in dropped:
            continue
        if tag.casefold() not in present:
            after.append(tag)
            present.add(tag.casefold())
    return after


def parse_search(text: str) -> List[str]:
    """Split a search box value ("prod hotfix") into labels. Empty pieces are ignored.

    Not `clean_labels`: a search box is not a write, so a too-long or space-containing term
    must not 400 — it simply matches nothing. The caller lowercases for comparison.
    """
    out: List[str] = []
    for piece in str(text or "").replace("，", ",").replace(",", " ").split():
        label = piece.strip().lstrip("#").strip()
        if label and label.casefold() not in {x.casefold() for x in out}:
            out.append(label)
    return out
