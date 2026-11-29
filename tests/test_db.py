"""The PostgreSQL connection layer, plus the two lint rules that keep it that way.

The adapter is deliberately thin: `Connection` is a psycopg connection with a dict row factory,
and statements are written in PostgreSQL dialect end to end. The lint half of this file exists
because "thin" is only true as long as nobody reintroduces a translation layer -- a `?`
placeholder or an `import sqlite3` would silently do nothing on a server that accepts neither.
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg import create_database  # noqa: E402

from clearflight.core.db import ConnectionPool, columns_of, db_stats, migrate  # noqa: E402
from clearflight.migrations import LATEST_VERSION  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "clearflight"


class TestConnection(unittest.TestCase):
    def setUp(self):
        self.url = create_database("lf_conn")
        self.pool = ConnectionPool(self.url, pool_size=2)
        migrate(self.pool, None)

    def tearDown(self):
        self.pool.close()

    def test_rows_behave_like_mappings(self):
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT 1 AS n, 'x' AS s").fetchone()
        self.assertEqual(row["n"], 1)
        self.assertEqual(dict(row)["s"], "x")
        self.assertIn("n", row.keys())

    def test_transaction_commits(self):
        with self.pool.transaction() as conn:
            conn.execute("INSERT INTO applications(id, name, created_at)"
                         " VALUES(%s, %s, %s)", ("a1", "one", "2026-01-01T00:00:00+00:00"))
        with self.pool.acquire() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM applications WHERE id=%s", ("a1",)).fetchone())

    def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with self.pool.transaction() as conn:
                conn.execute("INSERT INTO applications(id, name, created_at)"
                             " VALUES(%s, %s, %s)", ("a2", "two", "2026-01-01T00:00:00+00:00"))
                raise RuntimeError("boom")
        with self.pool.acquire() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM applications WHERE id=%s", ("a2",)).fetchone())

    def test_executemany_upsert(self):
        with self.pool.transaction() as conn:
            conn.executemany(
                "INSERT INTO applications(id, name, created_at) VALUES(%s,%s,%s)"
                " ON CONFLICT (id) DO UPDATE SET name=excluded.name",
                [("m1", "one", "2026-01-01T00:00:00+00:00"),
                 ("m2", "two", "2026-01-01T00:00:00+00:00")],
            )
        with self.pool.acquire() as conn:
            names = {r["name"] for r in conn.execute(
                "SELECT name FROM applications WHERE id IN ('m1','m2')")}
        self.assertEqual(names, {"one", "two"})

    def test_question_mark_and_percent_are_plain_text(self):
        """`?` is data now; `%` is only special in a statement that takes parameters.

        Both halves matter. The first is why the repository layer no longer needs a rewriter.
        The second is the one thing that changes when a statement is written by hand: psycopg
        runs client-side binding only when parameters are supplied, and *then* a literal
        percent sign has to be written `%%`.
        """
        with self.pool.acquire() as conn:
            row = conn.execute("SELECT 'why?' AS q, '100%' AS p").fetchone()
            bound = conn.execute("SELECT %s AS q, '100%%' AS p", ("why?",)).fetchone()
        self.assertEqual(row["q"], "why?")
        self.assertEqual(row["p"], "100%")
        self.assertEqual(bound["p"], "100%")

    def test_maintain_runs_outside_a_transaction(self):
        # VACUUM inside a transaction block is an error; `maintain()` must not leave one open.
        self.pool.maintain()

    def test_schema_columns_are_readable(self):
        with self.pool.acquire() as conn:
            cols = columns_of(conn, "runs")
        self.assertIn("phase", cols)
        self.assertIn("seq", cols)

    def test_stats_report_a_real_database(self):
        stats = db_stats(self.pool)
        self.assertEqual(stats["schema_version"], LATEST_VERSION)
        self.assertGreater(stats["db_bytes"], 0)
        self.assertTrue(stats["server"])


def _sql_strings(tree: ast.AST):
    """Every string literal that is passed to execute/executemany, or assigned to a SQL buffer."""
    SQL_NAMES = {"sql", "where", "clause", "statement"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in ("execute", "executemany"):
                for arg in node.args:
                    yield from _literals(arg)
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in SQL_NAMES for t in targets):
                yield from _literals(node.value)


def _literals(node: ast.AST):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            yield sub


def _sql_looking(node: ast.AST):
    """Module-level constants that hold a whole statement (the `_SELECT` style)."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            head = sub.value.lstrip().upper()
            if head.startswith(("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "CREATE ")):
                yield sub


class TestNoSqliteLeftovers(unittest.TestCase):
    """The store is PostgreSQL; nothing in the package may still speak the old dialect."""

    def test_no_question_mark_placeholders(self):
        offenders = []
        for path in PACKAGE.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in list(_sql_strings(tree)) + list(_sql_looking(tree)):
                if "?" in node.value:
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: {node.value!r}")
        self.assertEqual(offenders, [], "SQL must use %s placeholders (PostgreSQL):\n"
                         + "\n".join(offenders))

    def test_sqlite_is_not_imported(self):
        offenders = []
        for path in PACKAGE.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(
                        a.name.split(".")[0] == "sqlite3" for a in node.names):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "sqlite3":
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [], "sqlite3 must not appear anywhere in the package")


if __name__ == "__main__":
    unittest.main(verbosity=2)
