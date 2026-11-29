"""PostgreSQL connection management and schema migration.

The store is a PostgreSQL database; there is no other backend and no compatibility layer in
front of it. What that buys, in the order the release notes care about it:

* two instances can drive runs at the same time -- the lease in `scheduling.py` is only
  meaningful if both of them see the same rows;
* a crash leaves committed state behind instead of a `-wal` file next to a file lock;
* `VACUUM` / backups / replication are somebody else's solved problem.

Two consequences that shape the code around this module:

* **transactions really are concurrent.** `transaction()` is `BEGIN` / `COMMIT`, not SQLite's
  `BEGIN IMMEDIATE`: every read-modify-write has to be a conditional UPDATE or hold a row
  lock. `releases.seq` and `runs.seq` exist for exactly that reason.
* **`%` is special in SQL text.** psycopg reads `%s` as a parameter marker, so a literal
  percent sign in a statement has to be written `%%`. Parameters passed *as values* (`"%"` in
  a `LIKE` pattern) are unaffected.
"""
from __future__ import annotations

import hashlib
import logging
import queue
import re
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg.rows import dict_row

_log = logging.getLogger("clearflight.db")


class DatabaseError(Exception):
    pass


#: Constraint violation (UNIQUE / FOREIGN KEY / CHECK). Re-exported so the service layer can
#: say `except IntegrityError` without importing the driver in a dozen files.
IntegrityError = psycopg.errors.IntegrityError


# ---------------------------------------------------------------- connection


class Connection:
    """A pooled psycopg connection.

    `row_factory=dict_row` gives rows that behave like `sqlite3.Row` for every access this
    codebase performs (`row["col"]`, `dict(row)`, `row.keys()`).
    """

    def __init__(self, raw: "psycopg.Connection"):
        self.raw = raw

    # -- statements --------------------------------------------------------

    def execute(self, sql: str, params: Any = None):
        return self.raw.execute(sql, params)

    def executemany(self, sql: str, rows: Any):
        # psycopg3 has no Connection.executemany; the cursor is where it lives.
        with self.raw.cursor() as cur:
            cur.executemany(sql, list(rows))
            return cur

    def cursor(self):
        return self.raw.cursor()

    # -- lifecycle ---------------------------------------------------------

    @property
    def closed(self) -> bool:
        return bool(self.raw.closed) or bool(self.raw.broken)

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception:            # noqa: BLE001 - closing a broken socket must not raise
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw, name)

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


#: `password=...` in libpq's keyword DSN form. The value runs to the next `key=` or the end;
#: matching `\S+` instead would swallow the neighbour when the password is empty
#: (`password= dbname=d`), which is why the empty form has its own rule that runs first.
_EMPTY_PASSWORD = re.compile(r"""(?i)(\bpassword\s*=)(?=\s|$)""")
_KEYWORD_PASSWORD = re.compile(
    r"""(?i)(\bpassword\s*=\s*)(?=\S)(.*?)(?=\s+[A-Za-z_]\w*\s*=|$)""")


def redact_url(url: str) -> str:
    """DSN with the password replaced, so it can go into logs and the ops page.

    Two shapes reach here: the URL form (`postgresql://user:pass@host:5432/db`) and
    libpq's keyword form (`user=... password=... dbname=...`), which is what
    `CLEARFLIGHT_DB_URL` typically holds. `urlsplit` cannot see a password in the
    second shape, so a URL-only redaction returned it untouched -- that is how the
    real password reached `/system/info` and the ops page. Both are handled now.
    """
    text = str(url or "")
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return "<invalid dsn>"
        if not parts.password:
            return text
        netloc = f"{parts.username or ''}:***@{parts.hostname or ''}"
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return _KEYWORD_PASSWORD.sub(r"\1***", _EMPTY_PASSWORD.sub(r"\1***", text))


class ConnectionPool:
    """Bounded connection pool, thread-safe.

    Connections are opened with `autocommit=True` and an explicit `BEGIN` in `transaction()`.
    Reads therefore never sit inside a transaction nobody closed, and `VACUUM` -- which
    PostgreSQL refuses to run inside one -- stays possible.
    """

    def __init__(self, url: str, pool_size: int = 8, connect_timeout: int = 10):
        if not url:
            raise DatabaseError("Empty database URL")
        self.url = url
        self._queue: "queue.Queue[Connection]" = queue.Queue(maxsize=max(pool_size, 1))
        self._size = 0
        self._lock = threading.Lock()
        self._connect_timeout = max(1, int(connect_timeout))
        self._closed = False

    # ---------------------------------------------------------------- connections

    def _new_connection(self) -> Connection:
        try:
            raw = psycopg.connect(self.url, autocommit=True, row_factory=dict_row,
                                  connect_timeout=self._connect_timeout,
                                  application_name="clearflight")
        except psycopg.Error as exc:
            raise DatabaseError(f"Cannot connect to PostgreSQL: {exc}") from exc
        return Connection(raw)

    def _get(self) -> Connection:
        while True:
            try:
                conn = self._queue.get_nowait()
            except queue.Empty:
                break
            if conn.closed:
                conn.close()
                with self._lock:
                    self._size -= 1
                continue
            return conn
        with self._lock:
            if self._closed:
                raise DatabaseError("Connection pool is closed")
            if self._size < self._queue.maxsize:
                self._size += 1
                try:
                    return self._new_connection()
                except Exception:
                    self._size -= 1
                    raise
        # Pool exhausted: wait for another thread to return a connection.
        conn = self._queue.get(timeout=60)
        return conn

    def _put(self, conn: Connection) -> None:
        if conn.closed:
            conn.close()
            with self._lock:
                self._size -= 1
            return
        try:
            self._queue.put_nowait(conn)
        except queue.Full:            # pragma: no cover - cannot happen with a matching size
            conn.close()
            with self._lock:
                self._size -= 1

    @contextmanager
    def acquire(self) -> Iterator[Connection]:
        conn = self._get()
        try:
            yield conn
        finally:
            self._put(conn)

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """`BEGIN` / `COMMIT`, rollback on any exception.

        Not `SERIALIZABLE`: every place that needed a read-modify-write is already a
        conditional UPDATE (`claim`, `approve`) or holds a row lock, and a serialization
        retry loop around every repository call would be a different, larger change.
        """
        conn = self._get()
        try:
            conn.execute("BEGIN")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except psycopg.Error:
                    pass
                raise
        finally:
            self._put(conn)

    # ---------------------------------------------------------------- maintenance

    def maintain(self) -> None:
        """`VACUUM (ANALYZE)` -- the PostgreSQL counterpart of a WAL checkpoint.

        Autocommit is required: VACUUM cannot run inside a transaction block.
        """
        with self.acquire() as conn:
            try:
                conn.execute("VACUUM (ANALYZE)")
            except psycopg.Error as exc:      # noqa: BLE001 - maintenance is best effort
                _log.warning("VACUUM failed: %s", exc)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        while True:
            try:
                conn = self._queue.get_nowait()
            except queue.Empty:
                break
            conn.close()
        with self._lock:
            self._size = 0

    def stats(self) -> Dict[str, Any]:
        return {"size": self._size, "max": self._queue.maxsize, "url": redact_url(self.url)}

    # `bootstrap` compares pools to decide whether it can reuse one.
    @property
    def dsn(self) -> str:
        return self.url


# ---------------------------------------------------------------- migration


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def table_exists(conn: Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.tables"
        " WHERE table_schema = current_schema() AND table_name = %s", (name,)).fetchone()
    return row is not None


def columns_of(conn: Connection, table: str) -> List[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = %s"
        " ORDER BY ordinal_position", (table,)).fetchall()
    return [r["column_name"] for r in rows]


#: Advisory lock key for "only one process migrates at a time". Two instances cold-starting
#: against the same empty database would otherwise race on the same DDL; a transaction-scoped
#: advisory lock makes the second wait and then see the first one's rows.
_MIGRATION_LOCK = 0x6c6f636b    # "lock"


def migrate(pool: ConnectionPool, settings: Optional[Any] = None) -> List[str]:
    """Run all unrecorded migrations and return the names run this time."""
    from ..migrations import MIGRATIONS

    applied_now: List[str] = []

    with pool.transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            " version INTEGER PRIMARY KEY,"
            " name TEXT NOT NULL UNIQUE,"
            " checksum TEXT NOT NULL,"
            " applied_at TEXT NOT NULL DEFAULT '')"
        )
        done = {r["version"]: r["checksum"] for r in conn.execute(
            "SELECT version, checksum FROM schema_migrations").fetchall()}

        pending = []
        for m in MIGRATIONS:
            if m.version in done:
                if done[m.version] != m.checksum:
                    # The DDL changed since this database was built. Say what to do instead of
                    # only what went wrong: this is the first thing an operator sees after
                    # swapping the package.
                    raise DatabaseError(
                        f"This database was built by different code "
                        f"(migration {m.name}: db={done[m.version]}, code={m.checksum}). "
                        f"The schema is a single file in this release, so it does not migrate "
                        f"an older layout.\n"
                        f"Point CLEARFLIGHT_DB_URL at an empty database and start again: the "
                        f"schema is created on boot. Nothing was deleted. See docs/UPGRADE.md."
                    )
                continue
            pending.append(m)

        for m in pending:
            m.upgrade(conn, settings)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, checksum) VALUES(%s,%s,%s)"
                " ON CONFLICT (version) DO UPDATE SET name=excluded.name,"
                " checksum=excluded.checksum",
                (m.version, m.name, m.checksum),
            )
            applied_now.append(m.name)

    return applied_now


def schema_version(pool: "ConnectionPool") -> Optional[int]:
    """The applied migration version, without the inventory `db_stats` collects.

    `/system/info` hands non-administrators the schema version and nothing else from the
    database block; running the eight `COUNT(*)` queries behind `db_stats` for that answer
    would make a cheap read pay the full diagnostic price.
    """
    with pool.acquire() as conn:
        if not table_exists(conn, "schema_migrations"):
            return None
        row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        return row["v"] if row else None


def db_stats(pool: ConnectionPool) -> Dict[str, Any]:
    with pool.acquire() as conn:
        counts = {
            t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"]
            for t in ("runs", "stage_runs", "step_runs", "artifacts", "audit_logs", "releases",
                      "credential_types", "credentials")
            if table_exists(conn, t)
        }
        version = (conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()["v"]
                   if table_exists(conn, "schema_migrations") else None)
        size = conn.execute("SELECT pg_database_size(current_database()) AS b").fetchone()["b"]
        server = conn.execute("SHOW server_version").fetchone()["server_version"]
    return {
        "schema_version": version,
        "counts": counts,
        "db_bytes": int(size or 0),
        "server": server,
    }
