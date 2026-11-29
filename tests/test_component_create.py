"""Creating a component: the row, validation, git probe."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, write_workflow  # noqa: E402

from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict  # noqa: E402
from clearflight.services.git_probe import clear_cache, probe  # noqa: E402

WF = """
name: component-create-demo
description: for the new component test
stages:
  - name: build
    steps:
      - name: echo
        module: debug
        args: { msg: hi }
"""


class TestPipelineRefExclusive(unittest.TestCase):
    """2.9.3 review 🟡8: name and path are mutually exclusive, and both layers must agree.

    The validator accepted "at least one" and looked up `name or path`; execution preferred
    `workflow_path`. `PipelineRef(name="workflow-A", path="/tmp/workflow-B.yml")` passed
    validation against A and ran B.
    """

    def test_both_keys_are_rejected(self):
        from pydantic import ValidationError

        from clearflight.components import PipelineRef

        with self.assertRaises(ValidationError):
            PipelineRef(name="workflow-A", path="/tmp/workflow-B.yml")

    def test_neither_key_is_rejected(self):
        from pydantic import ValidationError

        from clearflight.components import PipelineRef

        with self.assertRaises(ValidationError):
            PipelineRef()

    def test_either_key_alone_is_accepted(self):
        from clearflight.components import PipelineRef

        self.assertEqual(PipelineRef(name="workflow-A").key, "workflow-A")
        self.assertEqual(PipelineRef(path="/tmp/workflow-B.yml").key, "/tmp/workflow-B.yml")

    def test_blank_strings_do_not_count_as_provided(self):
        from pydantic import ValidationError

        from clearflight.components import PipelineRef

        PipelineRef(name="   ", path="/tmp/wf.yml")      # one real value: fine
        with self.assertRaises(ValidationError):
            PipelineRef(name="  ", path="  ")


class TestCreateComponent(unittest.TestCase):
    def setUp(self):
        self.svc = ComponentService(settings=SETTINGS)
        self.wf_path = write_workflow(WF, name="component-create-wf")

    def _create(self, name: str, **kw):
        return self.svc.create(name, pipelines=[{"path": self.wf_path}], **kw)

    def test_creates_row_and_is_visible(self):
        item = self._create("new-comp-a", display="new component A", description="one line")
        self.assertEqual(item["name"], "new-comp-a")
        self.assertEqual(item["display"], "new component A")
        # No repository probe on create: the initial version is always 0.1.0, branch stays empty
        self.assertEqual(item["default_version"], "0.1.0")
        self.assertEqual(item["branch"], "")
        self.assertEqual(len(item["pipelines"]), 1)
        self.assertEqual(item["pipelines"][0]["id"], "p1")
        self.assertIn("new-comp-a", [c["name"] for c in self.svc.list()])

    def test_create_never_touches_git(self):
        """Creating a component must not run git.

        The probe moved to "open the component"; create must not block for 8 seconds.
        """
        from unittest import mock

        with mock.patch("clearflight.services.components.probe") as mocked:
            self._create("new-comp-nogit", repo=str(Path(tempfile.mkdtemp()) / "r"))
        mocked.assert_not_called()

    def test_exported_yaml_is_readable(self):
        self._create("new-comp-b")
        text = self.svc.export_yaml("new-comp-b")
        self.assertIn("name: new-comp-b", text)
        # The export must load back through our own loader (round-trip assertion)
        from clearflight.components import load_component_dict
        import yaml
        comp = load_component_dict(yaml.safe_load(text))
        self.assertEqual(comp.name, "new-comp-b")
        self.assertIn("pipelines:", text)
        self.assertNotIn("branch:", text)   # no repo, so no empty field

    def test_duplicate_name_conflict(self):
        self._create("new-comp-c")
        with self.assertRaises(Conflict):
            self._create("new-comp-c")

    def test_invalid_name(self):
        for bad in ("Bad Name", "UPPER", "-leading", "x" * 70):
            with self.assertRaises(BadRequest, msg=bad):
                self.svc.create(bad, pipelines=[{"path": self.wf_path}])

    def test_requires_pipeline(self):
        with self.assertRaises(BadRequest):
            self.svc.create("new-comp-d", pipelines=[])

    def test_unknown_workflow_rejected(self):
        with self.assertRaises(BadRequest):
            self.svc.create("new-comp-e", pipelines=[{"name": "no-such-workflow"}])

    def test_two_bindings_get_stable_ids(self):
        item = self.svc.create("new-comp-f", pipelines=[
            {"path": self.wf_path, "display": "standard release"},
            {"path": self.wf_path, "env": "hotfix", "default": True},
        ])
        ids = [p["id"] for p in item["pipelines"]]
        self.assertEqual(ids, ["p1", "p2"])
        self.assertTrue(item["pipelines"][1]["default"])
        text = self.svc.export_yaml("new-comp-f")
        self.assertIn("env: hotfix", text)
        self.assertIn("default: true", text)


class TestGitProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="af-gitprobe-")
        cls.repo = Path(cls.tmp) / "repo"
        cls.repo.mkdir()
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        import os
        run_env = {**os.environ, **env}
        subprocess.run(["git", "init", "-q", "-b", "main", str(cls.repo)],
                       check=True, env=run_env)
        subprocess.run(["git", "-C", str(cls.repo), "commit", "-q", "--allow-empty",
                        "-m", "init"], check=True, env=run_env)
        for tag in ("v1.2.3", "v2.0.0", "v2.0.0-rc1", "not-a-version"):
            subprocess.run(["git", "-C", str(cls.repo), "tag", tag],
                           check=True, env=run_env)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        clear_cache()   # read from the remote on every test so the cache cannot skew assertions

    def test_branch_and_latest_semver_tag(self):
        meta = probe(str(self.repo))
        self.assertTrue(meta["ok"])
        self.assertEqual(meta.get("branch"), "main")
        # v2.0.0-rc1 has the same base version as v2.0.0, max picks v2.0.0 (v prefix stripped)
        self.assertEqual(meta.get("version"), "2.0.0")

    def test_tags_are_sorted_semver_first(self):
        tags = probe(str(self.repo))["tags"]
        self.assertEqual(tags[:3], ["v2.0.0", "v2.0.0-rc1", "v1.2.3"])
        self.assertIn("not-a-version", tags)   # non-semver tags are returned too, placed last

    def test_result_is_cached_until_refresh(self):
        from unittest import mock

        from clearflight.services import git_probe

        with mock.patch.object(git_probe, "_run_git", wraps=git_probe._run_git) as spy:
            probe(str(self.repo))
            probe(str(self.repo))
            self.assertEqual(spy.call_count, 1)      # second call hits the cache
            probe(str(self.repo), refresh=True)
            self.assertEqual(spy.call_count, 2)      # refresh bypasses the cache

    def test_unreachable_repo_degrades(self):
        meta = probe("/nonexistent/repo/path")
        self.assertFalse(meta["ok"])
        self.assertEqual(meta["error"], "unreachable")

    def test_empty_repo(self):
        meta = probe("")
        self.assertFalse(meta["ok"])
        self.assertEqual(meta["error"], "no_repo")


class TestComponentRefs(unittest.TestCase):
    """refs(): probed only when the component is opened, never during create."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="af-comp-refs-")
        cls.repo = Path(cls.tmp) / "repo"
        cls.repo.mkdir()
        import os
        run_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(cls.repo)],
                       check=True, env=run_env)
        subprocess.run(["git", "-C", str(cls.repo), "commit", "-q", "--allow-empty",
                        "-m", "init"], check=True, env=run_env)
        subprocess.run(["git", "-C", str(cls.repo), "tag", "v3.1.0"], check=True, env=run_env)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        clear_cache()
        self.svc = ComponentService(settings=SETTINGS)
        self.wf_path = write_workflow(WF, name="component-refs-wf")

    def _create(self, name: str, **kw):
        return self.svc.create(name, pipelines=[{"path": self.wf_path}], **kw)

    def test_refs_reads_repo_at_click_time(self):
        self._create("refs-comp-a", repo=str(self.repo))
        out = self.svc.refs("refs-comp-a")
        self.assertTrue(out["ok"])
        self.assertEqual(out["branch"], "trunk")
        self.assertEqual(out["version"], "3.1.0")
        self.assertEqual(out["tags"], ["v3.1.0"])
        self.assertEqual(out["repo"], str(self.repo))

    def test_refs_without_repo(self):
        self._create("refs-comp-b")
        out = self.svc.refs("refs-comp-b")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "no_repo")

    def test_refs_unknown_component(self):
        from clearflight.services.errors import NotFound

        with self.assertRaises(NotFound):
            self.svc.refs("no-such-component")


if __name__ == "__main__":
    unittest.main()
