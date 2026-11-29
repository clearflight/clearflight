"""Text helpers for persistence boundaries.

One place for the transformations that must happen before text reaches a PostgreSQL TEXT
column or a log line, but never before the process itself sees it: NUL bytes are valid UTF-8
(U+0000), so `errors="replace"` on decode does not touch them, yet PostgreSQL rejects them in
TEXT columns. A single `\\x00` in a child's stdout used to abort the whole step write, taking
every line printed before it down with it (DEF-025).
"""

from __future__ import annotations

from typing import Any

#: What a NUL is replaced with. Escaped as the literal four characters so the reader can tell
#: it was an actual NUL byte and not a zero digit; JSON keeps it as-is.
NUL_MARK = "\\x00"


def strip_nul(text: Any) -> Any:
    """Replace every NUL byte in a string, returning non-strings untouched.

    Callers persist the returned value; the child process (and everything upstream of the
    write boundary) must keep the real bytes, so this is applied at the sink, not the source.
    """
    if not isinstance(text, str) or "\x00" not in text:
        return text
    return text.replace("\x00", NUL_MARK)


def strip_nul_deep(value: Any) -> Any:
    """Recursively strip NUL from strings inside dicts / lists / tuples.

    PostgreSQL's jsonb type rejects U+0000 even in its escaped `\\u0000` form, so a single
    NUL anywhere inside a `result_json` payload (e.g. `stdout_lines`) aborts the whole write.
    Serializing first and cleaning the text would miss the escape sequence, so the tree has to
    be cleaned before it is serialized.
    """
    if isinstance(value, str):
        return strip_nul(value)
    if isinstance(value, dict):
        return {k: strip_nul_deep(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [strip_nul_deep(v) for v in value]
    return value
