"""Throwaway PostgreSQL databases for the test suite.

Every test process gets its own database, and the cases that used to build a private SQLite
file get one each. That keeps two properties the tests relied on before:

* one file per case was *isolation* -- two cases writing `id='r1'` did not collide;
* the shared harness database was *speed* -- the other 1000 cases share one schema.

Databases are registered in a module-level list and dropped at interpreter exit, including
their backends (a leaked connection makes `DROP DATABASE` fail with "is being used by other
users", which is exactly the noise you do not want in a teardown).
"""
from __future__ import annotations

import atexit
import os
import secrets

import psycopg
from psycopg import conninfo

#: Point this at any role with CREATEDB. Defaults to the local development cluster.
ADMIN_URL = (os.environ.get("CLEARFLIGHT_TEST_ADMIN_URL")
             or "postgresql://clearflight:clearflight@127.0.0.1:5432/postgres")

_created: list[str] = []


def with_database(url: str, name: str) -> str:
    """Same connection parameters, different database."""
    return conninfo.make_conninfo(url, dbname=name)


def create_database(prefix: str = "cf_test") -> str:
    """Create an empty database and return its DSN."""
    name = f"{prefix}_{os.getpid()}_{secrets.token_hex(4)}"
    try:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
    except psycopg.Error as exc:
        raise RuntimeError(
            f"cannot create a test database on {ADMIN_URL}: {exc}\n"
            f"Start a PostgreSQL server and give the role CREATEDB, or point "
            f"CLEARFLIGHT_TEST_ADMIN_URL at one that has it.") from exc
    _created.append(name)
    return with_database(ADMIN_URL, name)


def drop_database(name: str) -> None:
    try:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    except psycopg.Error:
        pass
    if name in _created:
        _created.remove(name)


@atexit.register
def _drop_all() -> None:
    for name in list(_created):
        drop_database(name)
