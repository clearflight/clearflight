"""Frontend entry coverage: every key used by `t('...')` in the source must exist in each locale dictionary.

Why this is worth a test: English is the source language now, so a copy change is
easy to only half-apply; a missing entry silently falls back to the English key --
a Chinese UI suddenly shows one English sentence, and only a human clicking
through the page would notice. Making it a test means drift fails right in
`pytest`.

Only **literal** `t('...')` / `t("...")` are scanned: dynamic keys like
`t(someVar)` should never enter the dictionary anyway (they usually come from a
constant table, covered separately).
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

WEB_JS = Path(__file__).resolve().parent.parent / "web" / "js"
DICT_DIR = WEB_JS / "i18n"
LOCALES = ("zh-CN", "zh-TW")

# JS string-literal escapes -> real characters. Dictionary keys and source keys must
# be unescaped with the same rules, otherwise a difference like `\\`` vs `\`` makes the
# same entry never match (this actually bit us once).
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "`": "`"}


def js_unescape(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append(_ESCAPES.get(text[i + 1], text[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


_KEY_LINE = re.compile(r"^  '((?:[^'\\]|\\.)*)':", re.M)
_HEX_LITERAL = re.compile(r"\bt\(\s*(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\")")


def dict_keys(locale: str) -> set[str]:
    path = DICT_DIR / f"{locale}.js"
    return {js_unescape(m.group(1)) for m in _KEY_LINE.finditer(path.read_text(encoding="utf-8"))}


def used_keys() -> set[str]:
    keys: set[str] = set()
    for path in WEB_JS.rglob("*.js"):
        if DICT_DIR in path.parents:
            continue
        text = path.read_text(encoding="utf-8")
        for m in _HEX_LITERAL.finditer(text):
            raw = m.group(1) if m.group(1) is not None else m.group(2)
            keys.add(js_unescape(raw))
    return keys


class TestI18nCoverage(unittest.TestCase):
    def test_no_missing_entries(self):
        used = used_keys()
        self.assertGreater(len(used), 500, "No entries scanned, check the extraction regex")
        for locale in LOCALES:
            have = dict_keys(locale)
            missing = sorted(used - have)
            self.assertEqual(
                missing, [],
                f"{locale}.js is missing {len(missing)} entries:\n"
                + "\n".join(f"  - {k}" for k in missing[:20]),
            )

    def test_dictionaries_have_same_size(self):
        """The two translated dictionaries should have a similar entry count.

        A big gap means only one side got new entries.
        """
        cn, tw = len(dict_keys("zh-CN")), len(dict_keys("zh-TW"))
        self.assertLessEqual(abs(cn - tw), 5, f"zh-CN={cn} / zh-TW={tw}")

    def test_no_empty_values(self):
        for locale in LOCALES:
            text = (DICT_DIR / f"{locale}.js").read_text(encoding="utf-8")
            empty = re.findall(r"^  '[^']+': '',$", text, re.M)
            self.assertEqual(empty, [], f"{locale}.js has empty translations: {empty[:5]}")


if __name__ == "__main__":
    unittest.main()
