"""2.9.3 review 🟡6: two workers must be able to cold-start the same data directory.

Two instances cold-starting against the same empty database must not both run the same DDL. On
SQLite the symptom was `database is locked`; on PostgreSQL it would be a duplicate-object error or
two rows in `schema_migrations`. The fix is a transaction-scoped advisory lock taken before the
ledger is read, so the second worker waits and then sees the first one's rows.

The test uses real processes on purpose: threads share the connection pool and would not reproduce
the interleaving.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from _pg import create_database  # noqa: E402

_WORKER = """
import sys
sys.path.insert(0, {root!r})
from pathlib import Path
from clearflight.core.config import Settings
from clearflight.core.db import ConnectionPool, migrate
from clearflight.migrations import MIGRATIONS

s = Settings(data_dir=Path({data!r}), workflow_dirs=[Path({data!r}) / "wf"],
             log_dir=Path({data!r}) / "logs", cleanup_enabled=False, db_url={dsn!r})
s.ensure_dirs()
pool = ConnectionPool(s.db_url)
try:
    applied = migrate(pool, s)
finally:
    pool.close()
print("APPLIED:" + ",".join(applied))
print("TOTAL:%d" % len(MIGRATIONS))
"""

ROUNDS = 6


class TestMultiWorkerColdStart(unittest.TestCase):
    def test_parallel_workers_all_migrate(self):
        failures = []
        for round_no in range(ROUNDS):
            data = Path(tempfile.mkdtemp(prefix=f"af-cold-{round_no}-"))
            script = _WORKER.format(root=str(ROOT), data=str(data),
                                    dsn=create_database("lf_cold"))
            procs = [
                subprocess.Popen([sys.executable, "-c", script],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(2)
            ]
            applied_counts = []
            totals = set()
            for proc in procs:
                out, err = proc.communicate(timeout=180)
                if proc.returncode != 0:
                    failures.append(f"round {round_no}: rc={proc.returncode} {err.strip()[-300:]}")
                    continue
                applied_line = next(line for line in out.splitlines()
                                    if line.startswith("APPLIED:"))
                names = [n for n in applied_line.partition(":")[2].split(",") if n]
                applied_counts.append(len(names))
                totals.update(line.partition(":")[2] for line in out.splitlines()
                              if line.startswith("TOTAL:"))
            # Every migration is applied exactly once across the two workers: the race is gone
            # when the second worker finds the rows and skips everything.
            if totals:
                self.assertEqual(sum(applied_counts), int(next(iter(totals))),
                                 f"round {round_no}: applied {applied_counts}, "
                                 f"expected {next(iter(totals))} distinct migrations")
        self.assertEqual(failures, [], "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
