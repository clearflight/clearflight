"""Shared test fixture: one temp data directory / settings / repositories for everything.

Every test module takes SETTINGS / REPOS from here, so nobody bootstraps on its own and
closes another module's connection pool.
`unittest discover` only collects test*.py, so this file is never treated as a test case.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _pg import create_database  # noqa: E402

TMP = os.environ.get("CLEARFLIGHT_TEST_TMP") or tempfile.mkdtemp(prefix="cf-test-")
WF_DIR = Path(TMP) / "wf"
MODULE_DIR = Path(TMP) / "modules"
WF_DIR.mkdir(parents=True, exist_ok=True)
MODULE_DIR.mkdir(parents=True, exist_ok=True)

os.environ["CLEARFLIGHT_TEST_TMP"] = TMP
os.environ["CLEARFLIGHT_DATA_DIR"] = str(Path(TMP) / "var")
# One throwaway PostgreSQL database for the whole process; the modules that need isolation
# create their own (see tests/_pg.py). Set CLEARFLIGHT_TEST_DB_URL to reuse an existing one
# (CI service container) instead of creating and dropping databases.
os.environ["CLEARFLIGHT_DB_URL"] = (os.environ.get("CLEARFLIGHT_TEST_DB_URL")
                                    or create_database("cf_harness"))
os.environ["CLEARFLIGHT_BACKEND"] = "local"
os.environ["CLEARFLIGHT_WORKFLOW_DIRS"] = str(WF_DIR)
os.environ["CLEARFLIGHT_MODULE_DIRS"] = str(MODULE_DIR)
os.environ["CLEARFLIGHT_LOG_DIR"] = str(Path(TMP) / "logs")
os.environ["CLEARFLIGHT_CLEANUP_ENABLED"] = "0"
# All tests in the process share one database: pending/running runs left behind by earlier
# files eat the concurrency quota and make later files fail with a mysterious 429
# (quota_exceeded). Raise the quotas so tests do not interfere with each other.
os.environ["CLEARFLIGHT_MAX_ACTIVE_RUNS"] = "500"
os.environ["CLEARFLIGHT_QUEUE_MAX"] = "2000"
# Privilege drop: always disabled in tests (stay root) to avoid useradd side effects and
# behaviour changes in existing cases; the dedicated privilege-drop tests (test_runuser.py)
# build their own Settings override.
os.environ["CLEARFLIGHT_DEMOTE"] = "false"

from clearflight.core.config import reload_settings  # noqa: E402

SETTINGS = reload_settings()
SETTINGS.ensure_dirs()

# Thousands of requests hit the API from the same IP inside one test process, and the real
# run limiter (30/min) turns healthy cases into 429s -- with the failure showing up in a
# totally unrelated file (this really happened: add a test case, another test file starts
# returning 429). Rate limiting has its own dedicated cases that build their own limiter, so
# release the run/write buckets here; read endpoints are not limited anyway.
from clearflight.api import deps as _api_deps  # noqa: E402

# Replace them with no-ops: the test process shares one client key, so the real threshold
# (30 runs/min) makes cases in unrelated files 429. Rate limiting has dedicated cases that
# build their own limiter.
_api_deps.rate_limit_run = lambda key: None
_api_deps.rate_limit_write = lambda key: None

from clearflight.repositories import bootstrap, get_repositories  # noqa: E402

REPOS = bootstrap(SETTINGS)

_seq = [0]


def repos():
    """Return the currently active repositories.

    Some cases (API lifecycle tests) close and rebuild the connection pool, so never hold
    on to the object returned by bootstrap at module level.
    """
    try:
        return get_repositories()
    except Exception:  # pool was closed, rebuild it
        return bootstrap(SETTINGS)


def write_workflow(text: str, name: str = "") -> str:
    """Write a temp workflow YAML into the workflow directory under test, return its path."""
    _seq[0] += 1
    fname = f"{name or 'wf'}-{_seq[0]}.yml"
    path = WF_DIR / fname
    path.write_text(text, encoding="utf-8")
    return str(path)


def write_module(text: str, name: str = "") -> str:
    """Write a temp custom module into the module directory under test, return its path.

    With `name` the file is written under that name (overwriting, handy for testing
    "the file changed, it must be detected"); without it an auto-incrementing name is used
    so cases do not pollute each other.
    """
    _seq[0] += 1
    fname = f"{name}.py" if name else f"mod-{_seq[0]}.py"
    path = MODULE_DIR / fname
    path.write_text(text, encoding="utf-8")
    return str(path)


def write_component(text: str, name: str = "") -> str:
    """Insert the component described by `text` into the registry, return its name.

    The historical name is kept because dozens of cases use it as "there is a component now".
    It no longer writes a file: since 3.1.0 the registry has no file entry point, so the yml is
    parsed and inserted as a row. `name` is accepted for readability only -- the component name
    always comes from the yml itself.
    """
    import yaml

    from clearflight.components import load_component_dict

    comp = load_component_dict(yaml.safe_load(text), source_path="<test>")
    meta = {
        "name": comp.name,
        "display": comp.display or "",
        "description": comp.description or "",
        "repo": comp.repo or "",
        "branch": comp.branch or "",
        "owner": comp.owner or "",
        "tags": list(comp.tags or []),
        "default_version": comp.default_version or "0.1.0",
    }
    # Overwrite semantics, like writing the same file twice used to have: several modules in one
    # process share this database, and each of them fixtures the same component name.
    repos().components.delete("default", comp.name)
    repos().components.insert("default", meta, [p.model_dump() for p in comp.pipelines])
    return comp.name


def wait_until(predicate, timeout: float = 30.0, interval: float = 0.1):
    """Poll until predicate() is true; raise AssertionError on timeout."""
    import time

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"wait timed out ({timeout}s), last result: {last!r}")
