"""The component registry is a set of database rows, and nothing else (3.1.0).

`components/*.yml` used to be a second entry point: the directory was scanned on read, every
edit was mirrored back, and a `synced` / `pending` / `detached` state machine described the
copy. These cases pin what replaced it:

* a component exists because a row exists -- no file is created, read, or deleted,
* a yml dropped on disk is ignored (the file channel is gone, not merely deprioritised),
* export renders yml text without writing it anywhere,
* the same name in two tenants is two independent rows,
* deleting a component is guarded by release history,
* deleting an application cascades to its components.
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.services.components import ComponentService  # noqa: E402

WF = """
name: dbx-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def _svc(app_id: str = "default") -> ComponentService:
    return ComponentService(SETTINGS, repos(), application_id=app_id)


class TestComponentRegistryIsTheDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WF, name="dbx-wf")
        # a tenant has its own workflow directory; component validation needs the workflow there
        for app_id in ("dbx-tenant", "dbx-race"):
            d = Path(SETTINGS.for_application(app_id).workflow_dirs[0])
            d.mkdir(parents=True, exist_ok=True)
            (d / "dbx-wf.yml").write_text(WF, encoding="utf-8")

    def _create(self, name: str, **kw):
        return _svc().create(name, pipelines=[{"name": "dbx-wf"}], **kw)

    def test_create_writes_a_row_and_no_file(self):
        """Creating a component must not touch the filesystem."""
        self._create("dbx-row", display="a row")
        before = {p for p in Path(SETTINGS.data_dir).rglob("*.yml")}

        self._create("dbx-row-2")
        after = {p for p in Path(SETTINGS.data_dir).rglob("*.yml")}
        self.assertEqual(before, after, "creating a component must not write a yml file")

        got = _svc().get("dbx-row")
        self.assertIsNotNone(got)
        self.assertEqual(got["display"], "a row")
        self.assertNotIn("path", got, "the response no longer describes a file")
        self.assertNotIn("file_state", got,
                         "there is no mirror, so there is no mirror state to report")

    def test_a_yml_on_disk_is_ignored(self):
        """Dropping a file into the old directory must do nothing: reads are row lookups."""
        app_dir = Path(SETTINGS.app_dir("dbx-orphan")) / "components"
        app_dir.mkdir(parents=True, exist_ok=True)
        (app_dir / "dbx-orphan.yml").write_text(
            "name: dbx-orphan\ndisplay: from a file\npipelines:\n  - name: dbx-wf\n",
            encoding="utf-8")

        svc = _svc("dbx-orphan")
        self.assertIsNone(svc.get("dbx-orphan"))
        self.assertEqual([c["name"] for c in svc.list()], [])

    def test_export_yaml_is_text_only(self):
        """`export_yaml` renders the row; it never writes the result back to disk."""
        self._create("dbx-export", display="export sample")
        before = {p for p in Path(SETTINGS.data_dir).rglob("*.yml")}
        text = _svc().export_yaml("dbx-export")
        after = {p for p in Path(SETTINGS.data_dir).rglob("*.yml")}

        self.assertIn("name: dbx-export", text)
        self.assertIn("dbx-wf", text)
        self.assertEqual(before, after, "an export must not create a file")

    def test_names_are_unique_per_application(self):
        """The same name in two tenants is legal; inside one tenant it is a 409, not an upsert."""
        from clearflight.services.errors import Conflict

        self._create("dbx-dup")
        other = _svc("dbx-tenant")
        item = other.create("dbx-dup", pipelines=[{"name": "dbx-wf"}])
        self.assertEqual(item["name"], "dbx-dup")
        self.assertNotEqual(
            repos().components.get("default", "dbx-dup")["id"],
            repos().components.get("dbx-tenant", "dbx-dup")["id"],
            "two tenants hold independent rows with independent revisions")

        with self.assertRaises(Conflict):
            self._create("dbx-dup")

    def test_delete_removes_the_row(self):
        self._create("dbx-del")
        out = _svc().delete("dbx-del")
        self.assertTrue(out["deleted"])
        self.assertIsNone(_svc().get("dbx-del"))

    def test_delete_is_guarded_by_release_history(self):
        from clearflight.services.errors import Conflict

        self._create("dbx-guard")
        with repos().pool.transaction() as conn:
            conn.execute(
                "INSERT INTO releases(id, application_id, component, version, env, workflow,"
                " workflow_path, run_id, status, params_json, created_at)"
                " VALUES('rel-dbx-guard','default','dbx-guard','1.0.0','default','dbx-wf','',"
                "NULL,'success','{}','2026-10-30T00:00:00+00:00')")
        try:
            with self.assertRaises(Conflict) as ctx:
                _svc().delete("dbx-guard")
            self.assertEqual(ctx.exception.details.get("releases"), 1)
            self.assertIsNotNone(_svc().get("dbx-guard"), "a refused delete must not delete")

            out = _svc().delete("dbx-guard", force=True)
            self.assertEqual(out["releases"], 1)
            self.assertTrue(out["forced"])
        finally:
            with repos().pool.transaction() as conn:
                conn.execute("DELETE FROM releases WHERE id='rel-dbx-guard'")

    def test_application_purge_removes_components(self):
        other = _svc("dbx-tenant")
        other.create("dbx-purge", pipelines=[{"name": "dbx-wf"}])
        self.assertGreater(other.repos.components.count("dbx-tenant"), 0)
        default_before = other.repos.components.count("default")

        other.repos.applications.purge("dbx-tenant")
        self.assertEqual(other.repos.components.count("dbx-tenant"), 0)
        # the other tenant is untouched
        self.assertEqual(other.repos.components.count("default"), default_before)


class TestConcurrentReads(unittest.TestCase):
    """Opening the home page fires `GET /components` and `GET /releases/stats` together.

    Before 3.1.0 both requests could try to import the same files and the loser hit
    `UNIQUE(application_id, name)`. With reads reduced to row lookups there is nothing to
    serialise, so the case now merely proves that concurrent readers agree.
    """

    APP = "dbx-race"

    def test_parallel_readers_agree(self):
        svc0 = _svc(self.APP)
        names = [f"dbx-race-{i}" for i in range(3)]
        for name in names:
            svc0.create(name, pipelines=[{"name": "dbx-wf"}])

        start = threading.Barrier(8)
        errors: list = []
        results: list = []

        def read() -> None:
            try:
                svc = _svc(self.APP)          # a service per request, like the API does
                start.wait(timeout=10)
                results.append([c["name"] for c in svc.list()])
            except Exception as exc:          # noqa: BLE001 - the assertion reports it
                errors.append(repr(exc))

        threads = [threading.Thread(target=read) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], "concurrent reads must not fail")
        self.assertEqual(len(results), 8)
        for got in results:
            self.assertEqual(sorted(got), sorted(names),
                             "every reader must see all components, with no duplicates")
        self.assertEqual(repos().components.count(self.APP), len(names))


if __name__ == "__main__":
    unittest.main()
