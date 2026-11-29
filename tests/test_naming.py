"""Naming invariants: the product, its interfaces and its module ids are all `clearflight`.

Three renames are covered here, because each of them is exactly the kind of change that half-lands:
`ansible-flow` → `lockflight` (2.8.1), the removal of the `af` short names (2.9.0), and
`lockflight` → `clearflight` (3.0.0). One `AF_` or `LOCKFLIGHT_` left in a code path means an
environment variable that silently stops being read; one `lockflight_session` left in a cookie name
means every browser is logged out on upgrade. These tests scan the tree instead of trusting a grep
during review.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402
from clearflight.core.db import ConnectionPool  # noqa: E402
from clearflight.script_context import _service_paths  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


#: Directories that hold history, generated output or third-party sources: not ours to police.
#: `docs/` is here because the upgrade notes have to keep naming what older versions produced.
_SKIP_DIRS = frozenset({
    ".git", "var", "logs", "docs", "design-preview", "node_modules",
    "__pycache__", ".pytest_cache", ".venv", "target",
})

#: Binary / non-source extensions. A stray `AF_` inside a PNG is not a contract.
_SKIP_SUFFIX = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".zip", ".gz", ".tgz",
    ".jar", ".class", ".db", ".woff", ".woff2", ".ttf", ".eot", ".map", ".so", ".pyc",
})

#: This file names every forbidden token, so it can never be its own witness.
_SELF = "tests/test_naming.py"

#: `af` may appear as a substring of a real word (`after`, `default`); these are the shapes that
#: actually mattered and that the rename is expected to have removed.
FORBIDDEN_AF = (
    "AF_",              # environment variables / credential-file names
    "af_session",       # browser session cookie
    "af_csrf",          # CSRF cookie
    "X-Af-",            # request headers
    "afc1.",            # application client token prefix
    "af.ui.prefs",      # localStorage key
    "af.appSecrets",    # sessionStorage key
    "af.boot.retry",    # localStorage key
    "{{ af.",           # credential template namespace
    "x-af-context",     # module contract flag
    "af_home",          # built-in template variable
    "af_examples",      # built-in template variable
    ".af-scripts",      # python_script dependency directory in the workspace
    ".af-tmp",          # python_script scratch directory in the workspace
    "af-sandbox",       # mount-namespace label in the python_script sandbox
)

#: The generation replaced in 3.0.0. Matched as plain substrings, so the lowercase form also catches
#: `lockflight_session`, `lockflight-runner`, `X-Lockflight-Token` and every path under the package.
FORBIDDEN_LOCKFLIGHT = (
    "lockflight",
    "Lockflight",
    "LockFlight",
    "LOCKFLIGHT",
    "lfc1",
)

#: Files allowed to name an old token on purpose. Each entry is a claim that the token is *data*
#: there, never an interface: the upgrade path has to name the thing it is looking for, the
#: README explains why the rename happened, and docs/CONVENTIONS.md states the rule by naming it.
ALLOWED = {
    "clearflight/core/config.py": {"AF_", "ansible-flow"},   # names the legacy db / prefix
    "tests/test_config_file.py": {"AF_", "ansible-flow"},  # builds that legacy data dir
    "deploy/install.sh": {"AF_", "ansible-flow"},
    # Seeds those keys on purpose, then asserts the app removed them. Shipping code spells out no
    # old name at all — `web/js/store.js` sweeps by key suffix instead — so a fixture is the only
    # place left that has to write one down.
    "tests/test_ui_smoke.py": {"af.ui.prefs", "af.appSecrets",
                               "lockflight.ui.prefs", "lockflight.appSecrets"},
    "README.md": {"ansible-flow", "Ansible Flow", "LockFlight"},
    "docs/CONVENTIONS.md": {"ansible-flow", "Ansible Flow", "AF_", "af_session", "afc1.", "{{ af.",
                            "lockflight", "LockFlight", "LOCKFLIGHT", "lfc1", "lfc1."},
}


def _unallowed(text: str, tokens, allowed) -> list:
    """Tokens present in `text` and not excused by `allowed`.

    An allowed string accounts for its own bytes first: excusing `lockflight.ui.prefs` (a
    localStorage key a fixture has to spell out) must not require excusing the bare product name
    as well — otherwise one legacy key in a file turns the whole file invisible to the scan.
    """
    for token in sorted(allowed, key=len, reverse=True):
        text = text.replace(token, "")
    return [token for token in tokens if token in text]


def _iter_source():
    """Every text file in the tree, minus history and generated output.

    This used to be a whitelist of four globs (`clearflight/**/*.py`, `modules/*.py`,
    `web/**/*.js`, `web/**/*.html`), and that is exactly why `deploy/nginx.conf.example` kept a
    `$af_*` variable for a whole release: a directory nobody remembered to add is invisible to a
    whitelist. Scanning everything and skipping only what cannot be ours fails in the safe
    direction.
    """
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() in _SKIP_SUFFIX:
            continue
        name = str(rel).replace("\\", "/")
        if name == _SELF:
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        yield name, path


class TestServiceCodeStaysProtected(unittest.TestCase):
    def test_protected_paths_follow_the_real_package_directory(self):
        # Derived from __file__, not a literal: a rename must not quietly drop this entry.
        settings = type("S", (), {"root": str(ROOT), "secret_key_path": None})()
        paths = [Path(p).name for p in _service_paths(settings)]
        self.assertIn("clearflight", paths)
        self.assertIn("modules", paths)
        self.assertIn("web", paths)
        self.assertNotIn("af", paths)
        self.assertNotIn("lockflight", paths)


class TestOldBrandIsGone(unittest.TestCase):
    def test_no_old_brand_outside_the_upgrade_notes(self):
        suspects = []
        for name, path in _iter_source():
            text = path.read_text(encoding="utf-8", errors="replace")
            hits = _unallowed(text, ("ansible-flow", "Ansible Flow"), ALLOWED.get(name, ()))
            if hits:
                suspects.append((name, hits))
        self.assertEqual(suspects, [], f"old brand still present: {suspects}")


class TestNoAfShortNamesRemain(unittest.TestCase):
    """The interfaces that used to keep the `af` name: env prefix, cookie, token, template."""

    def test_no_af_interface_survives_in_code(self):
        suspects = []
        for name, path in _iter_source():
            text = path.read_text(encoding="utf-8", errors="replace")
            hits = _unallowed(text, FORBIDDEN_AF, ALLOWED.get(name, ()))
            if hits:
                suspects.append((name, hits))
        self.assertEqual(suspects, [], f"`af` interfaces still present: {suspects}")

    def test_env_prefix_is_read_from_config(self):
        """`config.py` may *name* the old prefix (to warn), but must never *read* it."""
        src = (ROOT / "clearflight/core/config.py").read_text(encoding="utf-8")
        self.assertIn("CLEARFLIGHT_", src)
        for legacy in ("AF_DATA_DIR", "AF_SECRET_KEY", "AF_AUTH_TOKEN", "AF_HOST", "AF_PORT"):
            self.assertNotIn(f'"{legacy}"', src,
                             f"{legacy} is still read as a setting; it must only be detected")

    def test_the_brand_mark_is_not_the_old_initials(self):
        """The sidebar tile and the favicon showed `AF`, then `LF`, long after everything else was
        renamed — two pixels of text that no grep for `AF_` or `LOCKFLIGHT_` would ever find."""
        for name in ("web/index.html", "web/js/app.js", "web/js/pages/login.js"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for mark in ("'AF'", ">AF<", "'LF'", ">LF<"):
                self.assertNotIn(mark, text, f"{name} still shows the {mark} mark")
            self.assertTrue("'CF'" in text or ">CF<" in text, f"{name} does not show the CF mark")


class TestNoLockflightNamesRemain(unittest.TestCase):
    """3.0.0 renamed the product, package, env prefix, module ids and wire names to `clearflight`.

    A partial rename is worse than none: a `LOCKFLIGHT_DB_URL` that is no longer read looks like
    "the setting is ignored", and a `lockflight_python_script` module id that no longer resolves
    looks like "the module is broken". Both are caught here, not in review.
    """

    def test_no_lockflight_token_survives_in_code(self):
        suspects = []
        for name, path in _iter_source():
            text = path.read_text(encoding="utf-8", errors="replace")
            hits = _unallowed(text, FORBIDDEN_LOCKFLIGHT, ALLOWED.get(name, ()))
            if hits:
                suspects.append((name, hits))
        self.assertEqual(suspects, [], f"`lockflight` names still present: {suspects}")

    def test_the_package_directory_is_the_product_name(self):
        self.assertTrue((ROOT / "clearflight/__init__.py").is_file())
        self.assertFalse((ROOT / "lockflight").exists())
        for module in ("python_script", "hello", "http_check", "sonar_scan", "sonar_gate",
                       "version_bump", "docker_build"):
            self.assertTrue((ROOT / f"modules/clearflight_{module}.py").is_file(), module)

    def test_the_version_moved_past_the_rename(self):
        """The package version is a release number, not a leftover of the internal series.

        The public release renumbered the pre-release 3.4.4 series to `1.0.0-beta`, so the guard
        no longer looks for a leading `3.` — it requires an explicit semver with an optional
        pre-release suffix, which is also what `/health`, the `x-clearflight-version` header and
        the UI chip all report verbatim.
        """
        src = (ROOT / "clearflight/__init__.py").read_text(encoding="utf-8")
        self.assertRegex(src, r'__version__ = "\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?"')

    def test_the_ui_names_the_product(self):
        app = (ROOT / "web/js/app.js").read_text(encoding="utf-8")
        self.assertIn("'ClearFlight'", app)
        self.assertIn("ClearFlight · YAML CI/CD pipelines", app)
        for pack, welcome in (("zh-CN", "欢迎使用 ClearFlight"), ("zh-TW", "歡迎使用 ClearFlight")):
            text = (ROOT / f"web/js/i18n/{pack}.js").read_text(encoding="utf-8")
            self.assertIn("'ClearFlight · YAML CI/CD pipelines'", text, pack)
            self.assertIn(welcome, text, pack)


class TestDatabaseIsPostgres(unittest.TestCase):
    """The store is a PostgreSQL database, not a file next to the data directory."""

    def test_pool_connects_to_the_configured_database(self):
        url = create_database("cf_naming")
        pool = ConnectionPool(url)
        try:
            with pool.acquire() as conn:          # the pool connects lazily
                row = conn.execute("SELECT current_database() AS db").fetchone()
            from psycopg.conninfo import conninfo_to_dict

            self.assertEqual(row["db"], conninfo_to_dict(url)["dbname"])
        finally:
            pool.close()


if __name__ == "__main__":
    unittest.main()
