"""Build-file version probing: path validation, version parsing, shallow-clone reading.

The feature lets a component declare the path of its build file (`pom.xml`,
`package.json`, …) and reads the version from the chosen branch at release time. These cases
pin the three layers:

* `validate_build_file` keeps the path inside the repository root (no traversal / absolute);
* `parse_version` understands the mainstream manifests (Maven, Gradle, npm, Cargo, Python,
  Helm, MSBuild, Docker) and degrades to '' otherwise;
* `read_file_version` shallow-clones into a throwaway directory and never raises.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.errors import BadRequest  # noqa: E402
from clearflight.services.git_probe import (  # noqa: E402
    clear_cache, parse_version, probe, read_file_version, validate_build_file)

WF = """
name: bfv-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def _svc(app_id: str = "default") -> ComponentService:
    return ComponentService(SETTINGS, repos(), application_id=app_id)


def _git_env() -> dict:
    return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _make_repo(files: dict) -> tuple[Path, str]:
    """Create a local git repo (branch `main`) holding `files`; return (path, default_branch)."""
    tmp = Path(tempfile.mkdtemp(prefix="bfv-repo-"))
    repo = tmp / "repo"
    repo.mkdir()
    env = _git_env()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"],
                   check=True, env=env)
    return repo, "main"


class TestValidateBuildFile(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(validate_build_file("pom.xml"), "pom.xml")
        self.assertEqual(validate_build_file("server/package.json"), "server/package.json")
        self.assertEqual(validate_build_file("./pom.xml"), "pom.xml")

    def test_empty_is_clear(self):
        self.assertEqual(validate_build_file(""), "")
        self.assertEqual(validate_build_file("   "), "")

    def test_absolute_rejected(self):
        with self.assertRaises(ValueError):
            validate_build_file("/etc/passwd")

    def test_traversal_rejected(self):
        with self.assertRaises(ValueError):
            validate_build_file("../secret")
        with self.assertRaises(ValueError):
            validate_build_file("a/../../secret")

    def test_backslash_rejected(self):
        with self.assertRaises(ValueError):
            validate_build_file("a\\b")

    def test_nul_rejected(self):
        with self.assertRaises(ValueError):
            validate_build_file("a\x00b")

    def test_too_long_rejected(self):
        with self.assertRaises(ValueError):
            validate_build_file("x" * 201)


class TestParseVersion(unittest.TestCase):
    def test_package_json(self):
        self.assertEqual(parse_version("package.json", '{"name":"x","version":"1.2.3"}'),
                         "1.2.3")

    def test_package_json_bom(self):
        self.assertEqual(parse_version("package.json", '\ufeff{"version":"2.0.0"}'), "2.0.0")

    def test_package_json_no_version(self):
        self.assertEqual(parse_version("package.json", '{"name":"x"}'), "")

    def test_package_json_broken(self):
        self.assertEqual(parse_version("package.json", "not json"), "")

    def test_pom_xml(self):
        self.assertEqual(parse_version("pom.xml", "<project><version>3.4.5</version></project>"),
                         "3.4.5")

    def test_pom_xml_parent_ignored(self):
        content = ("<project><parent><version>0.0.1</version></parent>"
                   "<version>1.0.0</version></project>")
        self.assertEqual(parse_version("pom.xml", content), "1.0.0")

    def test_pom_xml_revision_property(self):
        content = ("<project><version>${revision}</version>"
                   "<properties><revision>2.5.0</revision></properties></project>")
        self.assertEqual(parse_version("pom.xml", content), "2.5.0")

    def test_pom_xml_namespace(self):
        content = ('<project xmlns="http://maven.apache.org/POM/4.0.0">'
                   "<version>9.9.9</version></project>")
        self.assertEqual(parse_version("pom.xml", content), "9.9.9")

    def test_pom_xml_broken(self):
        self.assertEqual(parse_version("pom.xml", "<project><version>"), "")

    def test_version_txt(self):
        self.assertEqual(parse_version("version.txt", "1.2.3\n"), "1.2.3")

    def test_more_json_manifests(self):
        self.assertEqual(parse_version("composer.json", '{"version":"2.0.1"}'), "2.0.1")
        self.assertEqual(parse_version("web/manifest.json", '{"version": "3.1"}'), "3.1")

    def test_gradle_groovy(self):
        self.assertEqual(parse_version("build.gradle", "version = '1.4.2'\n"), "1.4.2")
        self.assertEqual(parse_version("build.gradle", '\tversion "7.7.7"'), "7.7.7")
        self.assertEqual(parse_version("build.gradle", "version = 1.0"), "1.0")

    def test_gradle_kotlin_dsl(self):
        self.assertEqual(parse_version("build.gradle.kts", 'version = "0.9.0"'), "0.9.0")

    def test_gradle_ignores_version_code(self):
        """`versionCode` / `versionName` are Android fields, not the project version."""
        content = "android {\n  versionCode = 3\n  versionName = '9.9'\n}\n"
        self.assertEqual(parse_version("build.gradle", content), "")

    def test_gradle_properties(self):
        self.assertEqual(parse_version("gradle.properties", "version=2.2.2\n"), "2.2.2")

    def test_cargo_toml_ignores_dependency_versions(self):
        content = ('[package]\nname = "x"\nversion = "0.3.1"\n\n'
                   '[dependencies]\nserde = { version = "1.0" }\n')
        self.assertEqual(parse_version("Cargo.toml", content), "0.3.1")

    def test_cargo_toml_section_order_does_not_matter(self):
        content = ('[dependencies]\nserde = { version = "1.0" }\n\n'
                   '[package]\nversion = "5.5.5"\n')
        self.assertEqual(parse_version("Cargo.toml", content), "5.5.5")

    def test_pyproject_pep621(self):
        content = '[project]\nname = "x"\nversion = "1.0.0"\n'
        self.assertEqual(parse_version("pyproject.toml", content), "1.0.0")

    def test_pyproject_poetry(self):
        content = '[tool.poetry]\nname = "x"\nversion = "0.2.0"\n'
        self.assertEqual(parse_version("pyproject.toml", content), "0.2.0")

    def test_pyproject_dynamic_version_is_empty(self):
        """`dynamic = ["version"]` means the version lives elsewhere (scm/setuptools_scm)."""
        content = '[project]\nname = "x"\ndynamic = ["version"]\n'
        self.assertEqual(parse_version("pyproject.toml", content), "")

    def test_setup_py(self):
        self.assertEqual(parse_version("setup.py", 'setup(name="x", version="1.3.0")\n'),
                         "1.3.0")
        self.assertEqual(parse_version("setup.py", "setup(\n    version='2.0.0',\n)\n"),
                         "2.0.0")

    def test_setup_cfg_reads_metadata_only(self):
        content = "[metadata]\nname = x\nversion = 0.4.0\n\n[options]\ndependency_links =\n"
        self.assertEqual(parse_version("setup.cfg", content), "0.4.0")

    def test_chart_yaml_uses_the_chart_version(self):
        """`appVersion:` is the packaged application, not the chart; it must not win."""
        content = "apiVersion: v2\nname: app\nversion: 1.5.0\nappVersion: '2.0'\n"
        self.assertEqual(parse_version("Chart.yaml", content), "1.5.0")

    def test_pubspec_yaml(self):
        self.assertEqual(parse_version("pubspec.yaml", "name: app\nversion: 1.2.3+4\n"),
                         "1.2.3+4")

    def test_csproj_version(self):
        content = ('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                   "<Version>3.3.3</Version></PropertyGroup></Project>")
        self.assertEqual(parse_version("App.csproj", content), "3.3.3")

    def test_csproj_version_prefix(self):
        content = ("<Project><PropertyGroup><VersionPrefix>8.8.8</VersionPrefix>"
                   "</PropertyGroup></Project>")
        self.assertEqual(parse_version("App.csproj", content), "8.8.8")

    def test_fsproj_and_vbproj(self):
        content = "<Project><PropertyGroup><Version>1.1.1</Version></PropertyGroup></Project>"
        self.assertEqual(parse_version("Lib.fsproj", content), "1.1.1")
        self.assertEqual(parse_version("Lib.vbproj", content), "1.1.1")

    def test_broken_csproj(self):
        self.assertEqual(parse_version("App.csproj", "<Project><Version>"), "")

    def test_dockerfile_label(self):
        self.assertEqual(parse_version("Dockerfile", 'FROM x\nLABEL version="1.9.0"\n'),
                         "1.9.0")
        self.assertEqual(parse_version("Dockerfile.prod", 'LABEL version=2.1.0 owner="x"\n'),
                         "2.1.0")

    def test_uppercase_version_file(self):
        self.assertEqual(parse_version("VERSION", "6.6.6\n"), "6.6.6")

    def test_unknown_file(self):
        """go.mod carries no version at all -- the release dialog falls back to the tag list."""
        self.assertEqual(parse_version("go.mod", "module x\n\ngo 1.22\n"), "")
        self.assertEqual(parse_version("README.md", "1.0.0"), "")


class TestReadFileVersion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo, cls.branch = _make_repo({
            "package.json": json.dumps({"name": "x", "version": "1.2.3"}),
            "pom.xml": "<project><version>4.5.6</version></project>",
            "snap/pom.xml": "<project><version>2.0.0-SNAPSHOT</version></project>",
            "lower/pom.xml": "<project><version>3.1.0-snapshot</version></project>",
        })

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.repo.parent, ignore_errors=True)

    def test_reads_package_json(self):
        res = read_file_version(str(self.repo), self.branch, "package.json")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], "1.2.3")

    def test_reads_pom_xml(self):
        res = read_file_version(str(self.repo), self.branch, "pom.xml")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], "4.5.6")

    def test_snapshot_suffix_is_trimmed(self):
        res = read_file_version(str(self.repo), self.branch, "snap/pom.xml")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], "2.0.0")

    def test_snapshot_suffix_trimmed_case_insensitively(self):
        res = read_file_version(str(self.repo), self.branch, "lower/pom.xml")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], "3.1.0")

    def test_missing_file(self):
        res = read_file_version(str(self.repo), self.branch, "nope.json")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "not_found")

    def test_missing_branch(self):
        res = read_file_version(str(self.repo), "no-such-branch", "package.json")
        self.assertFalse(res["ok"])

    def test_traversal_blocked_before_clone(self):
        res = read_file_version(str(self.repo), self.branch, "../package.json")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "bad_path")

    def test_no_file_configured(self):
        res = read_file_version(str(self.repo), self.branch, "")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_file")


class TestProbeBranches(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo, _ = _make_repo({"package.json": '{"version":"1.0.0"}'})
        env = _git_env()
        subprocess.run(["git", "-C", str(cls.repo), "branch", "develop"],
                       check=True, env=env)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.repo.parent, ignore_errors=True)

    def test_default_branch_first(self):
        clear_cache()
        meta = probe(str(self.repo))
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["branch"], "main")
        self.assertIn("main", meta["branches"])
        self.assertIn("develop", meta["branches"])
        self.assertEqual(meta["branches"][0], "main", "the default branch comes first")


class TestComponentBuildFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WF, name="bfv-wf")

    def test_create_and_summary(self):
        _svc().create("bfv-comp", build_file="pom.xml", pipelines=[{"name": "bfv-wf"}])
        got = _svc().get("bfv-comp")
        self.assertEqual(got["build_file"], "pom.xml")

    def test_create_rejects_traversal(self):
        with self.assertRaises(BadRequest):
            _svc().create("bfv-bad", build_file="../x", pipelines=[{"name": "bfv-wf"}])

    def test_update_and_clear(self):
        svc = _svc()
        svc.create("bfv-upd", pipelines=[{"name": "bfv-wf"}])
        svc.update("bfv-upd", build_file="package.json")
        self.assertEqual(svc.get("bfv-upd")["build_file"], "package.json")
        svc.update("bfv-upd", build_file="")
        self.assertEqual(svc.get("bfv-upd")["build_file"], "")

    def test_export_includes_build_file(self):
        svc = _svc()
        svc.create("bfv-exp", build_file="pom.xml", pipelines=[{"name": "bfv-wf"}])
        self.assertIn("build_file: pom.xml", svc.export_yaml("bfv-exp"))

    def test_file_version_without_build_file(self):
        svc = _svc()
        svc.create("bfv-nofile", repo="https://example.com/x.git",
                   pipelines=[{"name": "bfv-wf"}])
        res = svc.file_version("bfv-nofile", branch="main")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_file")

    def test_file_version_reads_repo(self):
        repo, branch = _make_repo({"package.json": '{"version":"7.8.9"}'})
        self.addCleanup(lambda: __import__("shutil").rmtree(repo.parent, ignore_errors=True))
        svc = _svc()
        svc.create("bfv-live", repo=str(repo), build_file="package.json",
                   pipelines=[{"name": "bfv-wf"}])
        res = svc.file_version("bfv-live", branch=branch)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], "7.8.9")

    def test_column_exists(self):
        with repos().pool.acquire() as conn:
            row = conn.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name='components' AND column_name='build_file'").fetchone()
        self.assertIsNotNone(row, "m0009 must add the build_file column")


if __name__ == "__main__":
    unittest.main()
