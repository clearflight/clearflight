"""Application SCM credential: git error classification and redaction.

The component refs / build-file reader uses the application's one SCM credential instead of a
system-level git credential. These cases pin the two things that can go wrong:

* a failed ``git`` call is classified into a stable error code -- authentication failures
  become ``scm_token_missing`` (no token configured) or ``auth_failed`` (a token exists but
  does not work) -- and the raw stderr is **never** echoed back (it can carry the URL with an
  embedded token);
* a dangling SCM credential name degrades the detail endpoints to ``scm_token_missing``
  instead of raising.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.git_probe import (  # noqa: E402
    _classify_git_error, _safe_detail, read_file_version)

WF = """
name: scm-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def _svc(app_id: str = "default") -> ComponentService:
    return ComponentService(SETTINGS, repos(), application_id=app_id)


class TestClassifyGitError(unittest.TestCase):
    def test_auth_without_token(self):
        err = _classify_git_error(
            "fatal: Authentication failed for 'https://ghp_X@github.com/x/y.git/'", False)
        self.assertEqual(err, "scm_token_missing")

    def test_auth_with_token(self):
        err = _classify_git_error(
            "fatal: Authentication failed for 'https://ghp_X@github.com/x/y.git/'", True)
        self.assertEqual(err, "auth_failed")

    def test_prompts_disabled_without_token(self):
        err = _classify_git_error(
            "fatal: could not read Username for 'https://github.com': "
            "terminal prompts disabled", False)
        self.assertEqual(err, "scm_token_missing")

    def test_repository_not_found(self):
        err = _classify_git_error("remote: Repository not found.", False)
        self.assertEqual(err, "scm_token_missing")

    def test_unreachable_is_not_auth(self):
        err = _classify_git_error("fatal: unable to connect to 10.0.0.1: Connection refused",
                                  False)
        self.assertEqual(err, "unreachable")

    def test_empty_stderr(self):
        self.assertEqual(_classify_git_error("", False), "unreachable")
        self.assertEqual(_classify_git_error("", True), "unreachable")


class TestSafeDetail(unittest.TestCase):
    def test_details_are_fixed_and_token_free(self):
        for error in ("scm_token_missing", "auth_failed", "unreachable"):
            detail = _safe_detail(error)
            self.assertNotIn("ghp_", detail)
            self.assertNotIn("://", detail)
        self.assertEqual(_safe_detail("scm_token_missing"),
                         "This repository needs authentication — configure an SCM token "
                         "for the application")


class TestReadFileVersionRedaction(unittest.TestCase):
    def test_clone_failure_never_echoes_the_token(self):
        # A URL with an embedded token pointed at a port that refuses connections: the raw
        # stderr would contain the token, but the response must not.
        url = "https://ghp_SECRETPLACEHOLDER@127.0.0.1:1/x.git"
        res = read_file_version(url, "main", "package.json")
        self.assertFalse(res["ok"])
        self.assertNotIn("ghp_SECRETPLACEHOLDER", res.get("detail", ""), res)
        self.assertNotIn("ghp_SECRETPLACEHOLDER", res.get("error", ""), res)


class TestDanglingScmCredential(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WF, name="scm-wf")

    def test_refs_degrades_to_scm_token_missing(self):
        r = repos()
        r.applications.update("default", scm_credential="cf-nonexistent-scm")
        self.addCleanup(lambda: r.applications.update("default", scm_credential=""))
        svc = _svc()
        svc.create("scm-dangle", repo="https://example.com/x.git",
                   pipelines=[{"name": "scm-wf"}])
        res = svc.refs("scm-dangle")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["error"], "scm_token_missing")

    def test_file_version_degrades_to_scm_token_missing(self):
        r = repos()
        r.applications.update("default", scm_credential="cf-nonexistent-scm")
        self.addCleanup(lambda: r.applications.update("default", scm_credential=""))
        svc = _svc()
        svc.create("scm-dangle2", repo="https://example.com/x.git",
                   build_file="package.json", pipelines=[{"name": "scm-wf"}])
        res = svc.file_version("scm-dangle2", branch="main")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["error"], "scm_token_missing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
