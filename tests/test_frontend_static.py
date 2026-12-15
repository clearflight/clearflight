"""Frontend static checks: `t` must not be shadowed or used as a string.

In `web/js/**`, `t` is the i18n translation function
(`import { t } from '../i18n/index.js'`). As soon as one place rebinds that name to
something else (local variable, function parameter, catch parameter), `t('...')` in
that scope throws `t is not a function`.

This has actually happened four times:
  - `const t = new Date()` (date formatting)
  - `maybeJson()` with its parameter named `t` (the Context tab blew up on click)
  - `function TypeRow(t)` / `openTypeDetail(t)` / `askDeleteType(t)`
    (the credential page's "type" tab, detail and delete all blew up)

A check was added after the first two, but it only matched `const|let|var t =`,
**parameter-form shadowing was not covered at all**, so the third class slipped
through. Now all three binding forms are checked:

  1. declaration: `const t = ...`
  2. parameter: `function TypeRow(t)`, `(t) => ...`, `([v, t]) => ...`, `catch (t)`
  3. usage: passing the function off as a string, e.g. `t.startsWith(...)`

On false positives: `function EmptyState({ title = t('no data') })` **uses** t as a
default value rather than rebinding it, so parameter parsing must strip the
right-hand side of a top-level `=` first.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web" / "js"

# const/let/var t = …
DECL_RE = re.compile(r"\b(?:const|let|var)\s+t\s*=")

# These properties/methods only exist on strings; the i18n t is a function and has none of them
STR_METHOD_RE = re.compile(
    r"\bt\.(startsWith|endsWith|trim|trimStart|trimEnd|toLowerCase|toUpperCase|"
    r"slice|split|replace|replaceAll|includes|indexOf|padStart|padEnd)\b")

# Start of a function declaration's parameter list: function name( / function(
FUNC_HEAD_RE = re.compile(r"\bfunction\s*[\w$]*\s*\(")
# catch (e)
CATCH_RE = re.compile(r"\bcatch\s*\(")


def _sources():
    for path in sorted(WEB.rglob("*.js")):
        if "i18n" in path.parts:
            continue        # dictionaries are all strings, skip them
        yield path, _strip_comments(path.read_text(encoding="utf-8"))


def _strip_comments(src: str) -> str:
    """Strip comments while preserving line numbering.

    Works line by line rather than char by char: JS comments often contain English
    apostrophes (it's / user's), and a char-level state machine would take those as a
    string start, misclassifying the whole rest of the file as a string. Comments in
    this project are line-style, so line-level detection is enough and it does not
    mangle `https://`.
    """
    out = []
    in_block = False
    for line in src.splitlines():
        if in_block:
            if "*/" in line:
                in_block = False
                out.append(line.split("*/", 1)[1])
            else:
                out.append("")
            continue
        head = line.lstrip()
        if head.startswith("//"):
            out.append("")
            continue
        if head.startswith("/*"):
            if "*/" in line:
                out.append(line.split("*/", 1)[1])
            else:
                in_block = True
                out.append("")
            continue
        # Trailing comment: only ` // ` (spaces on both sides), so http:// is not cut off
        idx = line.find(" // ")
        if idx > 0 and "://" not in line[max(0, idx - 1):idx + 3]:
            line = line[:idx]
        out.append(line)
    return "\n".join(out)


def _slice_parens(src: str, open_pos: int) -> str:
    """Starting at `(`, take everything up to the matching `)` and return the inner text.

        Parentheses inside strings are skipped.
        """
    depth = 0
    quote = ""
    i = open_pos
    n = len(src)
    while i < n:
        ch = src[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return src[open_pos + 1:i]
        i += 1
    return src[open_pos + 1:]


def _split_top(text: str) -> list:
    """Split arguments on top-level commas (ignoring commas inside parens/brackets/braces and in strings)."""
    parts, buf, depth, quote = [], [], 0, ""
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'`":
            quote = ch
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


def _bound_names(pattern: str) -> list:
    """Which names a parameter pattern binds.

    - `t`             -> ['t']
    - `t = 2`         -> ['t']          (the right side of a default does not count)
    - `{ a, b = 1 }`  -> ['a', 'b']
    - `[v, t]`        -> ['v', 't']
    - `{ title = t('x') }` -> ['title'] (`t(...)` is a usage, not a binding)
    - `...rest`       -> ['rest']
    """
    text = pattern.strip()
    if not text:
        return []
    if text.startswith("..."):
        text = text[3:].strip()

    # Top-level `=`: left side is the binding, right side is the default
    depth, quote, cut = 0, "", len(text)
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'`":
            quote = ch
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "=" and depth == 0:
            cut = i
            break
    text = text[:cut].strip()

    # Destructuring: unwrap braces / brackets and recurse over the members
    if text[:1] in ("{", "[") and text[-1:] in ("}", "]"):
        return [n for part in _split_top(text[1:-1]) for n in _bound_names(part)]

    # Plain identifier (`ts`, `item.x` and the like do not count)
    return [text] if re.fullmatch(r"[A-Za-z_$][\w$]*", text) else []


def _param_bindings(src: str) -> list:
    """Every place where `t` is used as a parameter name, as (line number, context)."""
    hits = []
    for regex in (FUNC_HEAD_RE, CATCH_RE):
        for m in regex.finditer(src):
            params = _slice_parens(src, m.end() - 1)
            if "t" in _bound_names_any(params):
                hits.append((src.count("\n", 0, m.start()) + 1, m.group(0).strip()))

    # Arrow functions: the parameter list may or may not be parenthesised
    for m in re.finditer(r"\(([^()]*)\)\s*=>", src):
        if "t" in _bound_names_any(m.group(1)):
            hits.append((src.count("\n", 0, m.start()) + 1, m.group(0)[:50]))
    for m in re.finditer(r"(?<![\w.$])t\s*=>", src):
        hits.append((src.count("\n", 0, m.start()) + 1, "t =>"))
    return hits


def _bound_names_any(params: str) -> set:
    names = set()
    for part in _split_top(params):
        names.update(_bound_names(part))
    return names


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


class TestNoShadowingOfT(unittest.TestCase):
    def test_no_local_variable_named_t(self):
        bad = []
        for path, src in _sources():
            for m in DECL_RE.finditer(src):
                bad.append(f"{path.relative_to(ROOT)}:{_line_of(src, m.start())}")
        self.assertEqual(
            bad, [], "A local variable must not be named t (it shadows the i18n t()):\n" + "\n".join(bad))

    def test_no_parameter_named_t(self):
        """Parameter shadowing is the subtlest kind.

        Nothing looks wrong at the definition site; it only blows up when that line
        renders.
        """
        bad = []
        for path, src in _sources():
            for line, ctx in _param_bindings(src):
                bad.append(f"{path.relative_to(ROOT)}:{line}: {ctx}")
        self.assertEqual(
            bad, [],
            "A parameter must not be named t (inside the scope t('...') becomes "
            "calling a non-function):\n" + "\n".join(bad))

    def test_t_is_never_used_as_string(self):
        bad = []
        for path, src in _sources():
            for m in STR_METHOD_RE.finditer(src):
                bad.append(f"{path.relative_to(ROOT)}:{_line_of(src, m.start())}: {m.group(0)}")
        self.assertEqual(bad, [],
                         "t is a function, string methods cannot be called on it:\n"
                         + "\n".join(bad))


class TestDownloadLinksAreBuiltByTheApiHelper(unittest.TestCase):
    """An `<a href>` cannot send headers, so download URLs carry `application_id` (and the
    application secret when one is set) in the query string. `api.downloadUrl()` adds it;
    a hand-built URL does not, and 404s for every run outside the default application.

    This is a regression test: the Artifacts tab hand-built its link while the Overview
    chips used the helper, so one download worked and the other returned 404.
    """

    DOWNLOAD_RE = re.compile(r"artifacts/download")

    def test_no_page_hand_builds_an_artifact_download_url(self):
        bad = []
        for path in sorted(WEB.rglob("*.js")):
            if "i18n" in path.parts or path.name == "api.js":
                continue
            src = _strip_comments(path.read_text(encoding="utf-8"))
            for m in self.DOWNLOAD_RE.finditer(src):
                bad.append(f"{path.relative_to(ROOT)}:{_line_of(src, m.start())}")
        self.assertEqual(
            bad, [],
            "Build artifact download links with api.downloadUrl() so the tenant query is attached:\n"
            + "\n".join(bad))


class TestDetectorItself(unittest.TestCase):
    """The detector itself must be tested too.

        Otherwise nobody notices if it silently degrades into always passing.
        """

    def test_flags_real_shadowing(self):
        cases = [
            "function TypeRow(t) { return t('x'); }",
            "const f = (t) => t.name;",
            "const f = ([v, t]) => t;",
            "const f = t => t;",
            "try {} catch (t) {}",
            "function g({ a }, t) {}",
            "const f = ({ t }) => t;",
        ]
        for src in cases:
            with self.subTest(src=src):
                self.assertTrue(_param_bindings(_strip_comments(src)) or DECL_RE.search(src),
                                f"Should have been flagged: {src}")

    def test_does_not_flag_legit_usage(self):
        cases = [
            "function EmptyState({ icon = 'folder', title = t('No data') }) {}",
            "const f = (ts) => ts.name;",
            "const o = { t: 1 };",
            "const s = t('x');",
            "x.map((item) => t('{p0}', { p0: item }));",
        ]
        for src in cases:
            with self.subTest(src=src):
                self.assertEqual(_param_bindings(_strip_comments(src)), [],
                                 f"Should not have been flagged: {src}")


if __name__ == "__main__":
    unittest.main()
