"""clearflight_docker_build module tests: pure functions + end-to-end with a fake docker CLI.

There is usually no docker daemon in the environment, so a fake CLI stands in:
it records argv into a log and returns fixed output per subcommand. What is
verified is **how the command is assembled** and **how the result is parsed**,
not whether docker itself can build.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import MODULE_DIR, SETTINGS  # noqa: E402

REAL = ROOT / "modules" / "clearflight_docker_build.py"

FAKE = """#!/bin/sh
LOG="__LOG__"
echo "$@" >> "$LOG"
case "$1" in
  build)
    echo "Step 1/3 : FROM alpine"
    echo "Successfully built abc123"
    exit "${FAKE_BUILD_RC:-0}"
    ;;
  image)
    case "$5" in
      *Id*) echo "sha256:deadbeef" ;;
      *Size*) echo "1048576" ;;
      *RepoDigests*) echo "repo/name@sha256:cafe" ;;
    esac
    exit 0
    ;;
  push)
    echo "The push refers to repository [$3]"
    exit 0
    ;;
  login)
    cat > "$LOG.stdin"
    echo "Login Succeeded"
    exit 0
    ;;
esac
exit 0
"""


def _load():
    spec = importlib.util.spec_from_file_location("af_docker_build_under_test", str(REAL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DOCKER = _load()


def _ctx(workspace: str):
    from clearflight.backend_local import ExecContext
    return ExecContext(run_id="test-docker", workspace=workspace, timeout=120)


def _install():
    shutil.copyfile(REAL, MODULE_DIR / "clearflight_docker_build.py")
    from clearflight import modules
    modules.service(refresh=True)


class TestPure(unittest.TestCase):
    def test_normalize_tags_merges_and_dedupes(self):
        self.assertEqual(
            DOCKER.normalize_tags("app:1", ["app:1", "app:latest"]),
            ["app:1", "app:latest"])
        self.assertEqual(DOCKER.normalize_tags("", []), [])

    def test_validate_tags(self):
        self.assertIn("At least one image tag is required", DOCKER.validate_tags([]))
        self.assertIn("whitespace", DOCKER.validate_tags(["a b:1"]))
        self.assertIn("'-'", DOCKER.validate_tags(["-bad:1"]))
        self.assertEqual(DOCKER.validate_tags(["app:1"]), "")

    def test_resolve_dockerfile_relative_to_context(self):
        self.assertEqual(DOCKER.resolve_dockerfile(".", "Dockerfile"), "Dockerfile")
        self.assertEqual(DOCKER.resolve_dockerfile("svc", "docker/Dockerfile"),
                         "svc/docker/Dockerfile")
        self.assertEqual(DOCKER.resolve_dockerfile("svc", "/abs/Dockerfile"),
                         "/abs/Dockerfile")

    def test_build_command_flags(self):
        p = {
            "docker": "docker", "context": "svc", "dockerfile": "Dockerfile",
            "build_args": {"A": "1"}, "labels": {"k": "v"}, "target": "runtime",
            "platform": "linux/amd64", "network": "host", "no_cache": True,
            "pull": True, "extra_args": ["--progress=plain"],
        }
        cmd = DOCKER.build_command(p, ["app:1", "app:2"])
        joined = " ".join(cmd)
        self.assertEqual(cmd[:2], ["docker", "build"])
        self.assertIn("svc/Dockerfile", joined)
        self.assertEqual(cmd.count("-t"), 2)
        self.assertIn("--build-arg", cmd)
        self.assertIn("A=1", cmd)
        self.assertIn("--label", cmd)
        self.assertIn("runtime", cmd)
        self.assertIn("linux/amd64", cmd)
        self.assertIn("--no-cache", cmd)
        self.assertIn("--pull", cmd)
        self.assertIn("--progress=plain", cmd)
        self.assertEqual(cmd[-1], "svc", "The build context must be the last argument")

    def test_login_command_keeps_password_out_of_argv(self):
        cmd = DOCKER.login_command({"docker": "docker", "registry": "r.example.com",
                                    "username": "ci", "password": "S3CRET"})
        self.assertIn("--password-stdin", cmd)
        self.assertNotIn("S3CRET", " ".join(cmd))

    def test_human_size(self):
        self.assertEqual(DOCKER.human_size(512), "512 B")
        self.assertEqual(DOCKER.human_size(1048576), "1.0 MB")


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install()
        cls.ws = SETTINGS.data_dir.parent / "test_docker_ws"
        cls.ws.mkdir(parents=True, exist_ok=True)
        cls.log = cls.ws / "calls.log"
        cls.script = cls.ws / "fake-docker.sh"
        body = FAKE.replace("__LOG__", str(cls.log))
        cls.script.write_text(body, encoding="utf-8")
        cls.script.chmod(0o755)
        # Failure variant: the build subcommand exits 1 directly
        cls.fail_script = cls.ws / "fake-docker-fail.sh"
        cls.fail_script.write_text(
            body.replace('exit "${FAKE_BUILD_RC:-0}"', "exit 1"), encoding="utf-8")
        cls.fail_script.chmod(0o755)

    def setUp(self):
        self.log.write_text("", encoding="utf-8")
        stdin = Path(str(self.log) + ".stdin")
        if stdin.exists():
            stdin.unlink()

    def _calls(self) -> list:
        return [ln for ln in self.log.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def _run(self, **over):
        from clearflight import backend_local
        args = {"docker": str(self.script), "context": str(self.ws),
                "tags": ["app:1"]}
        args.update(over)
        return backend_local.execute("clearflight_docker_build", args, _ctx(str(self.ws)))

    def test_build_success_returns_image_fields(self):
        res = self._run()
        self.assertFalse(res.failed, res.msg)
        self.assertTrue(res.changed)
        self.assertEqual(res.data["image_id"], "sha256:deadbeef")
        self.assertEqual(res.data["size_bytes"], 1048576)
        self.assertEqual(res.data["size_human"], "1.0 MB")
        self.assertFalse(res.data["pushed"])
        self.assertIn("app:1", self._calls()[0])

    def test_multiple_tags(self):
        res = self._run(tags=["app:1", "app:latest"])
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.data["tags"], ["app:1", "app:latest"])
        self.assertEqual(self._calls()[0].split().count("-t"), 2)

    def test_build_failure_reports_tail(self):
        res = self._run(docker=str(self.fail_script))
        self.assertTrue(res.failed)
        self.assertFalse(res.changed)
        self.assertIn("docker build failed", res.msg)
        self.assertIn("Step 1/3", res.msg, "The error must include the build log tail")

    def test_no_tag_fails_fast(self):
        res = self._run(tags=[], image="")
        self.assertTrue(res.failed)
        self.assertIn("At least one image tag is required", res.msg)

    def test_push_and_login(self):
        res = self._run(tags=["r.example.com/app:1"], push=True,
                        registry="r.example.com", username="ci", password="S3CRET")
        self.assertFalse(res.failed, res.msg)
        calls = self._calls()
        self.assertTrue(any(c.startswith("login") for c in calls))
        self.assertTrue(any(c.startswith("push") for c in calls))
        self.assertEqual(res.data["digest"], "repo/name@sha256:cafe")
        self.assertTrue(res.data["pushed"])
        # The password only appears on stdin, never in argv or the result
        stdin = Path(str(self.log) + ".stdin").read_text(encoding="utf-8")
        self.assertIn("S3CRET", stdin)
        self.assertFalse(any("S3CRET" in c for c in calls))
        self.assertNotIn("S3CRET", json.dumps(res.data, ensure_ascii=False))

    def test_check_mode_does_not_run_docker(self):
        res = self._run(_ansible_check_mode=True)
        self.assertFalse(res.failed)
        self.assertEqual(self._calls(), [], "check_mode must not run docker")
        self.assertIn("[check]", res.msg)


if __name__ == "__main__":
    unittest.main()
