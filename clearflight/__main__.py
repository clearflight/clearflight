"""Start the web service: ``python -m clearflight [--host H] [--port P]``.

This is the only entry point. There is no command-line tool: everything an operator used to do
with `af <subcommand>` (validate, run, logs, credentials, users, db ...) is done in the UI or over
the HTTP API. A second surface doubled the design of auth, config and multi-tenancy for almost no
benefit -- see docs/CONVENTIONS.md.
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional


def _database_problem(url: str, connect_timeout: int) -> Optional[str]:
    """Return the reason PostgreSQL is unusable, or None when the connection works."""
    from .core.db import ConnectionPool, DatabaseError

    pool = ConnectionPool(url, pool_size=1, connect_timeout=connect_timeout)
    try:
        with pool.transaction() as conn:
            conn.execute("SELECT 1")
    except DatabaseError as exc:
        return str(exc)
    finally:
        pool.close()
    return None


def _database_help(url: str, problem: str) -> str:
    from .core.config import DEFAULT_DB_URL
    from .core.db import redact_url

    lines = ["clearflight: cannot start", "", problem, "", f"  {redact_url(url)}", ""]
    if url == DEFAULT_DB_URL:
        from .core import hostenv

        if hostenv.IS_WINDOWS:
            lines += [
                "No connection string was configured, so the default above is used. Create the",
                "role and database once in psql, then set CLEARFLIGHT_DB_URL in the environment",
                "file that start.bat reads (%ProgramData%\\clearflight\\env):",
                "",
                "  CREATE ROLE clearflight LOGIN PASSWORD 'change-me';",
                "  CREATE DATABASE clearflight OWNER clearflight;",
                "",
                "Then point the URL at it:",
                "  CLEARFLIGHT_DB_URL=postgresql://clearflight:change-me@127.0.0.1:5432/clearflight",
            ]
        else:
            lines += [
                "No connection string was configured, so the default above is used. On a fresh",
                "checkout create the role and database once, then export the URL:",
                "",
                "  sudo -u postgres psql -c \"CREATE ROLE clearflight LOGIN PASSWORD 'change-me'\"",
                "  sudo -u postgres psql -c \"CREATE DATABASE clearflight OWNER clearflight\"",
                "  export CLEARFLIGHT_DB_URL='postgresql://clearflight:change-me@127.0.0.1:5432/clearflight'",
                "",
                "On macOS/Homebrew drop `sudo -u postgres`. If PostgreSQL runs elsewhere, point",
                "CLEARFLIGHT_DB_URL (or database.url in config.yaml) at it instead.",
            ]
    else:
        lines += [
            "That URL is configured but PostgreSQL refused it. Check that the server is",
            "running, the database exists, and the user may log in from this host. The",
            "password is masked above; the DSN comes from CLEARFLIGHT_DB_URL or config.yaml.",
        ]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m clearflight", description="ClearFlight web service")
    parser.add_argument("--host", default=os.environ.get("CLEARFLIGHT_HOST", "127.0.0.1"),
                        help="Bind address (default: CLEARFLIGHT_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("CLEARFLIGHT_PORT", "8899")),
                        help="Bind port (default: CLEARFLIGHT_PORT or 8899)")
    parser.add_argument("--config", default="",
                        help="Path to config.yaml (same as CLEARFLIGHT_CONFIG)")
    args = parser.parse_args(argv)

    if args.config:
        os.environ["CLEARFLIGHT_CONFIG"] = args.config
        from .core.config import reload_settings

        reload_settings()

    from .core import config_file as cf

    try:
        # Fail here, in this process, with one readable paragraph: importing the app module
        # builds it, and a refusal raised inside uvicorn's import arrives as a traceback with
        # "Application startup failed" at the bottom. The two cases that actually happen
        # (a 2.8.x data dir, a broken config.yaml) both deserve the sentence, not the stack.
        from .core.config import get_settings

        settings = get_settings()
        settings.ensure_dirs()
    except cf.ConfigError as exc:
        print(f"clearflight: cannot start\n\n{exc}\n", file=sys.stderr)
        return 2

    # One connection here, before uvicorn owns the process: a bad DSN otherwise surfaces as a
    # 50-line traceback from inside the lifespan with the actual reason on the last line.
    problem = _database_problem(settings.db_url, settings.db_connect_timeout)
    if problem:
        print(_database_help(settings.db_url, problem), file=sys.stderr)
        return 2

    from .api.app import serve

    serve(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
