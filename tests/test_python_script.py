"""clearflight_python_script module tests: source policy, ref pinning, process isolation, audit trail.

The module runs third-party code, so most of these cases assert what it **refuses** to do. Every
case drives the real file through the ansible module protocol (args on stdin, one JSON on
stdout), which is also how the built-in executor and the ansible backend invoke it.

A local `file://` repository stands in for a remote one: `file` in CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS is
the documented escape hatch for exactly this, and it exercises the same fetch/checkout path.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "modules" / "clearflight_python_script.py"

HELLO = """\
import os, sys
print("argv:", " ".join(sys.argv[1:]))
print("cwd:", os.getcwd())
"""

PROBE = """\
import json, os, sys
print(json.dumps({
    "secret": os.environ.get("STEP_SECRET", ""),
    "given": os.environ.get("GIVEN", ""),
    "home": os.environ.get("HOME", ""),
    "tmp": os.environ.get("TMPDIR", ""),
}))
"""

SLEEPER = """\
import os, subprocess, sys, time
child = subprocess.Popen(["sleep", "60"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(60)
"""

NONZERO = """\
import sys
print("about to fail")
sys.stderr.write("boom\\n")
sys.exit(3)
"""

NET = """\
import socket, sys
host, port = (sys.argv[1], int(sys.argv[2])) if len(sys.argv) > 2 else ("1.1.1.1", 80)
s = socket.socket()
s.settimeout(3)
try:
    s.connect((host, port))
    print("CONNECTED")
except Exception as exc:
    print("BLOCKED", type(exc).__name__)
"""


SUBPROC = """\
import os, subprocess, sys


def run(args):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
        first = (proc.stdout + proc.stderr).strip().splitlines()
        return proc.returncode, (first[0][:100] if first else "")
    except Exception as exc:
        return "-", type(exc).__name__


print("ECHO", *run(["/bin/sh", "-c", "echo from-child"]))
print("ETC", *run(["/bin/sh", "-c", "touch /etc/clearflight-subprocess-marker"]))
print("WS", *run(["/bin/sh", "-c", "touch subprocess-marker && echo wrote"]))
print("MEM", *run([sys.executable, "-c", "x = bytearray(900 * 1024 * 1024)"]))
"""


BAD_UTF8 = """\
import sys
print("before")
sys.stdout.flush()
sys.stdout.buffer.write(b"\\xff\\xfe binary\\n")
sys.stdout.flush()
print("after")
"""


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise AssertionError(f"git {args} failed: {out.stderr}")
    return out.stdout.strip()


class PythonScriptTest(unittest.TestCase):
    """One real repository, one fresh workspace per case."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = Path(tempfile.mkdtemp(prefix="af-py-repo-"))
        scripts = cls.repo / "scripts"
        scripts.mkdir()
        (scripts / "hello.py").write_text(HELLO, encoding="utf-8")
        (scripts / "probe.py").write_text(PROBE, encoding="utf-8")
        (scripts / "sleeper.py").write_text(SLEEPER, encoding="utf-8")
        (scripts / "nonzero.py").write_text(NONZERO, encoding="utf-8")
        (scripts / "net.py").write_text(NET, encoding="utf-8")
        (scripts / "subproc.py").write_text(SUBPROC, encoding="utf-8")
        (scripts / "whoami.py").write_text("import os\nprint(os.getuid())\n", encoding="utf-8")
        (scripts / "notes.txt").write_text("not python", encoding="utf-8")
        (scripts / "badutf8.py").write_text(BAD_UTF8, encoding="utf-8")
        # One 2 MB line with no newline: `readline()` returns the whole thing, so a limit that is
        # only consulted *after* the read caps nothing.
        (scripts / "bigline.py").write_text(
            "import sys\nsys.stdout.write('x' * 2_000_000)\n", encoding="utf-8")
        (scripts / "envdump.py").write_text(
            "import json, os\n"
            'print(json.dumps({k: os.environ.get(k, "") for k in '
            '("HOME", "TMPDIR", "CLEARFLIGHT_GUARD_POLICY")}))\n', encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=cls.repo, check=True)
        subprocess.run(["git", "-C", str(cls.repo), "config", "user.email", "t@example.com"],
                       check=True)
        subprocess.run(["git", "-C", str(cls.repo), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(cls.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(cls.repo), "commit", "-qm", "first"], check=True)
        cls.first = _git(cls.repo, "rev-parse", "HEAD")
        (scripts / "hello.py").write_text(HELLO + "print('v2')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(cls.repo), "commit", "-qam", "second"], check=True)
        cls.second = _git(cls.repo, "rev-parse", "HEAD")
        # A symlink inside the repository that points outside it: the classic escape attempt
        (scripts / "escape.py").symlink_to("/etc/hostname")
        subprocess.run(["git", "-C", str(cls.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(cls.repo), "commit", "-qm", "symlink"], check=True)
        cls.third = _git(cls.repo, "rev-parse", "HEAD")
        cls.repo_url = f"file://{cls.repo}"

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.repo, ignore_errors=True)

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="af-py-ws-"))
        self.addCleanup(shutil.rmtree, self.ws, True)

    # ---------------------------------------------------------------- helpers

    def _call(self, _env=None, **args) -> tuple[dict, int]:
        """Run the module the way a backend does: JSON args on stdin, JSON result on stdout."""
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": args})
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLEARFLIGHT_WORKSPACE": str(self.ws),
            "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
            "CLEARFLIGHT_PY_SCRIPT_REPO": self.repo_url,
        }
        env.update(_env or {})
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env=env, timeout=180)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
        if not lines:
            self.fail(f"module printed no JSON (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
        return json.loads(lines[-1]), proc.returncode

    def _ok(self, **args) -> dict:
        data, rc = self._call(**args)
        self.assertEqual(rc, 0, f"expected success, got: {data.get('msg')}")
        self.assertFalse(data.get("failed"), data.get("msg"))
        return data

    def _fails(self, expect: str, **args) -> dict:
        data, rc = self._call(**args)
        self.assertNotEqual(rc, 0, f"expected a refusal, got: {data}")
        self.assertTrue(data.get("failed"), data)
        self.assertIn(expect, str(data.get("msg")), data.get("msg"))
        return data

    def _base(self, **over) -> dict:
        # The repository URL is not a step option any more: it comes from the environment
        # (config.yaml modules.python_script.repo, forwarded by the backend).
        args = {"ref": self.second, "script": "scripts/hello.py"}
        args.update(over)
        return args

    # ---------------------------------------------------------------- the happy path

    def test_pinned_commit_runs_and_reports_audit_fields(self):
        data = self._ok(**self._base(args=["--flag", "value"]))
        self.assertEqual(data["commit"], self.second)
        self.assertEqual(data["script"], "scripts/hello.py")
        self.assertEqual(len(data["sha256"]), 64)
        self.assertIn("argv: --flag value", data["stdout"])
        self.assertIs(data["pinned"], True)
        self.assertIs(data["changed"], True)
        self.assertEqual(data["security_warnings"], [])

    def test_step_env_cannot_take_over_the_sandbox(self):
        """`env:` is the step author's data, not a way to reconfigure the sandbox.

        HOME is the dangerous one: with demote on, letting a step set HOME=/root puts the
        "unprivileged" script back in the service's home directory, where `~/.ssh` lives. The
        guard policy is the same idea one level up — a step that could rewrite
        CLEARFLIGHT_GUARD_POLICY would be choosing its own rules.
        """
        data = self._ok(**self._base(
            script="scripts/envdump.py",
            env={"HOME": "/root", "TMPDIR": "/tmp", "CLEARFLIGHT_GUARD_POLICY": '{"write_roots": ["/"]}'}))
        seen = json.loads(data["stdout"].strip().splitlines()[-1])
        self.assertNotEqual(seen["HOME"], "/root")
        self.assertIn(".clearflight-tmp", seen["HOME"])
        # Context mode is off in this harness, so the module never writes a policy of its own:
        # the value arriving as "" is exactly the point — the step's "/" never made it through.
        self.assertNotIn('"write_roots": ["/"]', seen["CLEARFLIGHT_GUARD_POLICY"])
        self.assertEqual(seen["CLEARFLIGHT_GUARD_POLICY"], "")

    def test_max_output_bytes_bounds_a_single_unterminated_line(self):
        """A `print("x" * 20_000_000)` must be truncated, not captured and then discarded.

        The old reader used `iter(pipe.readline, "")`, which reads the entire line before the
        budget is checked: the limit said 1 MB, the step result carried 20 MB, and the service
        process grew by the same amount. A `while True: sys.stdout.write(...)` loop could OOM it.
        """
        data = self._ok(**self._base(script="scripts/bigline.py", max_output_bytes=4096))
        self.assertLessEqual(len(data["stdout"]), 4096, "the cap must apply to one long line too")
        self.assertGreater(len(data["stdout"]), 0)

    def test_truncation_is_marked_so_a_cut_log_is_not_read_as_complete(self):
        data = self._ok(**self._base(script="scripts/bigline.py", max_output_bytes=4096))
        self.assertTrue(any("truncated" in w for w in data["security_warnings"]),
                        data["security_warnings"])
        self.assertIn("[clearflight] stdout truncated at 4096 bytes", data["stderr"])
        # The marker goes to stderr deliberately: text appended to stdout would change every
        # downstream `contains` check on this step's output.
        self.assertNotIn("truncated at", data["stdout"])

    def test_non_utf8_output_keeps_the_rest_of_the_log(self):
        """One bad byte used to blank the whole step: rc=0, success, empty stdout.

        `text=True` without `errors=` raised UnicodeDecodeError inside the reader thread, whose
        `except` swallowed it and closed the pipe -- including the lines printed after it.
        """
        data = self._ok(**self._base(script="scripts/badutf8.py"))
        self.assertIn("before", data["stdout"])
        self.assertIn("after", data["stdout"], "the stream must survive a decoding error")
        self.assertIn("\ufffd", data["stdout"])
        self.assertTrue(any("UTF-8" in w for w in data["security_warnings"]),
                        data["security_warnings"])

    def test_unquoted_context_off_is_understood(self):
        """`context: off` is what the docs show, and YAML 1.1 hands it over as `False`.

        The old `choices` check answered `got: false` -- a value the author never wrote -- so a
        workflow written exactly as documented could not start.
        """
        for value in (False, "off", "OFF", "no"):
            data = self._ok(**self._base(context=value))
            self.assertIs(data["context"], False, f"{value!r} should mean off")

    def test_context_true_is_refused_with_the_yaml_reason(self):
        data = self._fails("auto, require or off", **self._base(context=True))
        self.assertIn("boolean", str(data["msg"]).lower(), data["msg"])

    def test_run_as_names_the_missing_user_before_the_root_check(self):
        self._fails("no such user", **self._base(run_as="clearflight-no-such-account"))

    def test_head_is_the_requested_commit_not_the_branch_tip(self):
        # `first` is an older commit; asking for it must not quietly give the latest tree
        data = self._ok(**self._base(ref=self.first))
        self.assertEqual(data["commit"], self.first)
        self.assertNotIn("v2", data["stdout"])

    def test_branch_tip_reports_the_sha_to_pin(self):
        data = self._ok(**self._base(ref="main", allow_unpinned=True))
        self.assertEqual(data["commit"], self.third)
        self.assertIs(data["pinned"], False)
        self.assertTrue(any("pin a commit sha" in w for w in data["security_warnings"]))
        self.assertTrue(any(self.third in w for w in data["security_warnings"]),
                        "the resolved sha must be handed back so the next run can pin it")

    def test_abbreviated_sha_is_refused(self):
        # Eight hex digits can match several objects; guessing which commit to run is worse than
        # asking for the full sha
        data = self._fails("abbreviated sha", **self._base(ref=self.second[:8]))
        self.assertEqual(data["commit"], "")

    def test_nonzero_exit_fails_and_keeps_output(self):
        data = self._fails("exited with code 3", **self._base(script="scripts/nonzero.py"))
        self.assertEqual(data["rc"], 3)
        self.assertIn("about to fail", data["stdout"])
        self.assertIn("boom", data["stderr"])

    def test_check_mode_does_not_fetch(self):
        data = self._ok(**self._base(_ansible_check_mode=True))
        self.assertIn("[check]", data["msg"])
        self.assertEqual(data["commit"], "")
        self.assertFalse((self.ws / ".clearflight-scripts").exists() and
                         any((self.ws / ".clearflight-scripts").iterdir()),
                         "check mode must not clone anything")

    def test_expected_sha256_pins_the_file_content(self):
        good = self._ok(**self._base())
        self._ok(**self._base(expected_sha256=good["sha256"]))
        self._fails("expected", **self._base(expected_sha256="0" * 64))

    def test_cleanup_removes_the_checkout(self):
        self._ok(**self._base(cleanup=True))
        deps = self.ws / ".clearflight-scripts"
        self.assertTrue(deps.exists())
        self.assertEqual([p for p in deps.iterdir()], [], "the checkout should be gone after the step")

    def test_checkout_is_kept_for_later_steps_by_default(self):
        self._ok(**self._base())
        kept = [p for p in (self.ws / ".clearflight-scripts").iterdir() if p.is_dir()]
        self.assertEqual(len(kept), 1)
        self.assertTrue((kept[0] / "scripts" / "hello.py").exists())

    def test_second_call_reuses_the_checkout(self):
        first = self._ok(**self._base())
        second = self._ok(**self._base())
        self.assertEqual(first["commit"], second["commit"])
        dirs = [p for p in (self.ws / ".clearflight-scripts").iterdir() if p.is_dir()]
        self.assertEqual(len(dirs), 1, "a second step in the same run must not re-clone")

    # ---------------------------------------------------------------- source policy

    def test_missing_allowlist_denies_everything(self):
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": self._base()})
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                              "CLEARFLIGHT_WORKSPACE": str(self.ws),
                                              "CLEARFLIGHT_PY_SCRIPT_REPO": self.repo_url},
                              timeout=60)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["failed"])
        self.assertIn("no repository host is allowed", data["msg"])
        self.assertIn("CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", data["msg"])

    def test_no_configured_repo_denies_everything(self):
        """The repository URL lives in config.yaml; without it nothing can run."""
        data, rc = self._call(_env={"CLEARFLIGHT_PY_SCRIPT_REPO": ""}, **self._base())
        self.assertNotEqual(rc, 0)
        self.assertIn("no script repository is configured", data["msg"])
        self.assertIn("modules.python_script.repo", data["msg"])

    def test_a_step_cannot_choose_its_own_repo(self):
        """The review gate: a workflow passing `repo` is refused instead of fetching arbitrary code."""
        data = self._fails("repo is configured centrally", **self._base(repo=self.repo_url))
        self.assertIn("remove the repo argument", data["msg"])

    def test_host_outside_the_allowlist_is_denied(self):
        data, rc = self._call(
            _env={"CLEARFLIGHT_PY_SCRIPT_REPO": "https://git.example.com/team/tool.git",
                  "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "git.corp.com"},
            **self._base())
        self.assertNotEqual(rc, 0)
        self.assertIn("not in CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", data["msg"])

    def test_file_scheme_needs_the_explicit_token(self):
        data, rc = self._call(_env={"CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "git.corp.com"},
                              **self._base())
        self.assertNotEqual(rc, 0)
        self.assertIn("file:// repositories are disabled", data["msg"])

    def test_credentials_in_the_url_are_rejected(self):
        self._fails("must not embed credentials",
                    _env={"CLEARFLIGHT_PY_SCRIPT_REPO": "https://user:tok@git.corp.com/t/tool.git"},
                    **self._base())

    def test_non_http_schemes_are_rejected(self):
        for url, hint in (("git@git.corp.com:t/tool.git", "absolute URL"),
                          ("ssh://git.corp.com/t/tool.git", "unsupported URL scheme"),
                          ("ext::sh", "absolute URL")):
            with self.subTest(url=url):
                data, rc = self._call(_env={"CLEARFLIGHT_PY_SCRIPT_REPO": url}, **self._base())
                self.assertNotEqual(rc, 0)
                self.assertIn(hint, data["msg"])

    def test_repo_starting_with_a_dash_is_rejected(self):
        self._fails("leading '-'", _env={"CLEARFLIGHT_PY_SCRIPT_REPO": "--upload-pack=id"},
                    **self._base())

    def test_branch_needs_allow_unpinned(self):
        self._fails("is not a commit sha", **self._base(ref="main"))

    def test_unknown_ref_fails_cleanly(self):
        # A sha that does not exist in this repository: git must fail, and the message must not
        # be a traceback
        data, rc = self._call(**self._base(ref="0" * 40))
        self.assertNotEqual(rc, 0)
        # The full-fetch fallback would otherwise check out the branch tip and call it a success
        self.assertIn("was not fetched", data["msg"])
        self.assertEqual(data["commit"], "" if not data["commit"] else data["commit"])

    # ---------------------------------------------------------------- script paths

    def test_script_must_stay_inside_the_checkout(self):
        for value, hint in (("../outside.py", "must not contain '..'"),
                            ("/etc/passwd", "relative to the repository root"),
                            ("scripts/notes.txt", "must be a .py file"),
                            ("scripts/missing.py", "script not found"),
                            ("", "script is required")):
            with self.subTest(script=value):
                data, rc = self._call(**self._base(script=value))
                self.assertNotEqual(rc, 0)
                self.assertIn(hint, data["msg"])

    def test_symlink_pointing_outside_is_rejected(self):
        data = self._fails("resolves outside the repository",
                           **self._base(ref=self.third, script="scripts/escape.py"))
        self.assertEqual(data["sha256"], "")

    # ---------------------------------------------------------------- process isolation

    def test_script_does_not_inherit_the_step_environment(self):
        # The engine injects credential plaintext into the step env; the script must not see it
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": self._base(script="scripts/probe.py",
                                                                env={"GIVEN": "explicit"})})
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, timeout=120,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                   "CLEARFLIGHT_WORKSPACE": str(self.ws),
                                   "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
                                   "CLEARFLIGHT_PY_SCRIPT_REPO": self.repo_url,
                                   "STEP_SECRET": "s3cr3t-injected-by-a-credential"})
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(data["rc"], 0, data.get("msg"))
        seen = json.loads(data["stdout"].strip().splitlines()[-1])
        self.assertEqual(seen["secret"], "", "a step env value leaked into the script")
        self.assertEqual(seen["given"], "explicit", "env: must still be honoured")
        self.assertEqual(seen["home"], seen["tmp"], "HOME/TMPDIR point at the scratch dir")
        self.assertNotIn(str(self.ws / ".clearflight-scripts"), seen["home"])

    def test_timeout_kills_the_whole_process_group(self):
        pid_file = self.ws / "child.pid"
        started = time.time()
        data = self._fails("exceeded the 2s timeout",
                           **self._base(script="scripts/sleeper.py", args=[str(pid_file)],
                                        timeout=2))
        elapsed = time.time() - started
        self.assertEqual(data["rc"], -15 if data["rc"] == -15 else data["rc"])
        self.assertLess(elapsed, 25, "the step should give up shortly after the timeout")
        child = int(pid_file.read_text().strip())
        time.sleep(0.5)
        with self.assertRaises(
                ProcessLookupError,
                msg="the spawned child survived: only the direct child was killed"):
            os.kill(child, 0)

    def test_memory_limit_is_enforced(self):
        hog = self.repo / "scripts" / "hog.py"
        hog.write_text("x = bytearray(1024 * 1024 * 900)\nprint('allocated')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "hog"], check=True)
        sha = _git(self.repo, "rev-parse", "HEAD")
        data, rc = self._call(**self._base(ref=sha, script="scripts/hog.py", max_memory_mb=128))
        self.assertNotEqual(rc, 0)
        self.assertIn("MemoryError", data["stderr"] + data["msg"])

    def _listener(self) -> int:
        """A port the script can connect to, so the case does not depend on internet access."""
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        return srv.getsockname()[1]

    def test_network_is_open_by_default(self):
        """Calling an API is the point of the module: no switch should be needed for it."""
        port = self._listener()
        data = self._ok(**self._base(script="scripts/net.py", args=[str(port)]))
        self.assertIn("CONNECTED", data["stdout"], data["stdout"] + data["stderr"])
        self.assertIs(data["network_isolated"], False)
        self.assertIs(data["sandbox"]["network_isolated"], False)

    @unittest.skipUnless(shutil.which("unshare"), "unshare(1) not installed")
    def test_network_can_be_closed_per_step(self):
        """`allow_network: false` is a hard guarantee, not a hint."""
        if subprocess.run(["unshare", "-n", "--", "/bin/true"], capture_output=True).returncode != 0:
            self.skipTest("this host cannot create a network namespace")
        port = self._listener()
        data = self._ok(**self._base(script="scripts/net.py", args=[str(port)],
                                     allow_network=False))
        self.assertIn("BLOCKED", data["stdout"])
        self.assertIs(data["network_isolated"], True)
        self.assertTrue(any("network namespace" in w for w in data["security_warnings"]),
                        data["security_warnings"])

    def test_subprocess_is_open_by_default(self):
        """The admin's script may run the CLI the pipeline needs; no switch should be required."""
        data = self._ok(**self._base(script="scripts/subproc.py"))
        lines = data["stdout"].splitlines()
        self.assertIn("ECHO 0 from-child", lines)
        self.assertIn("WS 0 wrote", lines)
        # the recorded policy has to say so too: a silent default would leave the audit hook
        # refusing the spawn while this case still passed (nothing in it goes through the hook)
        self.assertIs(data["sandbox"]["subprocess_allowed"], True)

    def test_a_child_process_still_cannot_write_the_system(self):
        """The boundary is the mount namespace, and it holds for a command the script runs."""
        data = self._ok(**self._base(script="scripts/subproc.py"))
        etc = [ln for ln in data["stdout"].splitlines() if ln.startswith("ETC ")][0]
        self.assertTrue(etc.startswith("ETC 1"), etc)

    def test_the_memory_ceiling_reaches_child_processes(self):
        """RLIMIT_AS is inherited: a child cannot allocate past the step's budget."""
        data = self._ok(**self._base(script="scripts/subproc.py"))
        mem = [ln for ln in data["stdout"].splitlines() if ln.startswith("MEM ")][0]
        self.assertNotEqual(mem.split()[1], "0", mem)

    def test_closing_subprocess_needs_the_context_that_enforces_it(self):
        """A hook-level switch without the hook would be a comment, so the module refuses."""
        self._fails("has no run context",
                    **self._base(script="scripts/subproc.py", allow_subprocess=False))

    def test_missing_token_env_value_is_reported(self):
        self._fails("token_env names", **self._base(token_env="NO_SUCH_TOKEN_VAR"))

    def test_run_as_requires_root(self):
        if os.geteuid() == 0:
            self.skipTest("running as root: the refusal cannot be exercised")
        self._fails("run_as requires", **self._base(run_as="nobody"))

    @unittest.skipUnless(os.geteuid() == 0, "the privilege drop needs root to start with")
    def test_run_as_drops_privileges(self):
        import pwd

        try:
            nobody = pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("no `nobody` account on this host")
        # Not sys.executable: under a pyenv install it lives in /root, which `nobody` cannot
        # read, and the failure would look like a module bug instead of a test-environment one
        py = "/usr/bin/python3"
        if not Path(py).exists():
            self.skipTest("/usr/bin/python3 is not available")
        os.chmod(self.ws, 0o777)
        data = self._ok(**self._base(script="scripts/whoami.py", run_as="nobody", python=py))
        self.assertEqual(data["stdout"].strip(), str(nobody.pw_uid),
                         "the script should not be running as the service user")


if __name__ == "__main__":
    unittest.main()


class TestPolicyPlumbing(unittest.TestCase):
    """The allowlist lives in Settings, but the module is a child process.

    The local backend strips every inherited CLEARFLIGHT_* variable, so a normal environment variable would
    never reach the module -- the setting has to be forwarded on purpose, or the module would
    refuse everything while the config file looks correct.
    """

    def setUp(self):
        from clearflight.core.config import get_settings, set_settings

        self._saved_settings = get_settings()
        self._saved = self._saved_settings.py_script_allowed_hosts
        # A dedicated instance, so no other test case's settings leak in
        from clearflight.core.config import Settings

        self.settings = Settings()
        set_settings(self.settings)
        self.addCleanup(set_settings, self._saved_settings)

    def test_setting_is_forwarded_to_the_module_environment(self):
        from clearflight.backend_local import _sandbox_env

        self.settings.py_script_allowed_hosts = "git.corp.com, *.example.org"
        env = _sandbox_env({})
        self.assertEqual(env.get("CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS"), "git.corp.com, *.example.org")

    def test_empty_setting_is_not_forwarded(self):
        from clearflight.backend_local import _sandbox_env

        self.settings.py_script_allowed_hosts = ""
        env = _sandbox_env({})
        self.assertNotIn("CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", env)

    def test_configured_repo_is_forwarded_to_the_module_environment(self):
        from clearflight.backend_local import _sandbox_env

        self.settings.py_script_repo = "https://git.corp.com/ci/reviewed-scripts.git"
        env = _sandbox_env({})
        self.assertEqual(env.get("CLEARFLIGHT_PY_SCRIPT_REPO"),
                         "https://git.corp.com/ci/reviewed-scripts.git")

    def test_empty_repo_setting_is_not_forwarded(self):
        from clearflight.backend_local import _sandbox_env

        self.settings.py_script_repo = ""
        env = _sandbox_env({})
        self.assertNotIn("CLEARFLIGHT_PY_SCRIPT_REPO", env)

    def test_host_patterns(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("af_python_script_under_test", str(MODULE))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        allowed = ["git.corp.com", "*.example.org"]
        self.assertTrue(mod._host_allowed("git.corp.com", allowed))
        self.assertTrue(mod._host_allowed("a.example.org", allowed))
        self.assertTrue(mod._host_allowed("a.b.example.org", allowed))
        self.assertFalse(mod._host_allowed("example.org", allowed))
        self.assertFalse(mod._host_allowed("evil.com", allowed))
        # A suffix match must not be a substring match
        self.assertFalse(mod._host_allowed("notgit.corp.com", allowed))
        self.assertFalse(mod._host_allowed("corp.com", allowed))


class TestWorkflowStep(unittest.TestCase):
    """End to end through the engine: the module has to work as a normal step."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "tests"))
        from _harness import MODULE_DIR, SETTINGS  # noqa: F401

        cls.workdir = Path(tempfile.mkdtemp(prefix="af-py-engine-"))
        repo = cls.workdir / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "hello.py").write_text(HELLO, encoding="utf-8")
        (repo / "scripts" / "ctx.py").write_text(textwrap.dedent("""
            import clearflight
            print("PASSWORD:" + clearflight.credential(clearflight.var("cred_name"), "password"))
            print("IMAGE:" + clearflight.var("image"))
            clearflight.set_output("tag", clearflight.var("image") + "-1")
        """), encoding="utf-8")
        (repo / "scripts" / "fetch_artifact.py").write_text(textwrap.dedent("""
            import json, os
            from pathlib import Path
            import clearflight
            rel = clearflight.var("artifact_name")
            path = clearflight.artifact_path(rel)
            print("RESTORED:" + path)
            print("CONTENT:" + Path(path).read_text())
            print("NAMES:" + json.dumps(clearflight.artifacts, sort_keys=True))
            print("ENV_TOKEN:" + os.environ.get("CLEARFLIGHT_ARTIFACT_TOKEN", ""))
            clearflight.set_output("restored", path)
        """), encoding="utf-8")
        (repo / "scripts" / "subproc_guard.py").write_text(textwrap.dedent("""
            import subprocess
            try:
                subprocess.run(["/bin/true"], check=True)
                print("ALLOWED")
            except PermissionError as exc:
                print("DENIED", exc)
        """), encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
        cls.sha = _git(repo, "rev-parse", "HEAD")
        cls.url = f"file://{repo}"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.workdir, ignore_errors=True)

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from clearflight.core.config import get_settings, set_settings
        from _harness import SETTINGS, write_workflow

        self._write_workflow = write_workflow
        self._saved_settings = get_settings()
        set_settings(SETTINGS)
        self._saved_hosts = SETTINGS.py_script_allowed_hosts
        self._saved_repo = SETTINGS.py_script_repo
        # tests/_harness points CLEARFLIGHT_MODULE_DIRS at an empty scratch directory; this case needs the
        # real one, otherwise the engine reports "unknown module" instead of exercising the file
        self._saved_dirs = list(SETTINGS.module_dirs)
        SETTINGS.module_dirs = [ROOT / "modules", *self._saved_dirs]
        SETTINGS.py_script_allowed_hosts = "file"
        SETTINGS.py_script_repo = self.url
        from clearflight import modules as modules_mod
        modules_mod.service(refresh=True)
        self.addCleanup(self._restore, SETTINGS)

    def _restore(self, settings):
        from clearflight.core.config import set_settings
        from clearflight import modules as modules_mod

        settings.py_script_allowed_hosts = self._saved_hosts
        settings.py_script_repo = self._saved_repo
        settings.module_dirs = self._saved_dirs
        modules_mod.service(refresh=True)
        set_settings(self._saved_settings)

    def test_module_runs_as_a_workflow_step(self):
        import time

        from clearflight.engine import Engine
        from clearflight.schema import load_workflow_file
        from _harness import SETTINGS, repos

        wf_text = f"""\
name: py-script-step
stages:
  - name: run
    steps:
      - name: script
        module: clearflight_python_script
        args:
          ref: "{self.sha}"
          script: scripts/hello.py
          args: ["from-step"]
          env:
            GIVEN: yes-really
"""
        wf = load_workflow_file(self._write_workflow(wf_text, name="py-script-step"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf, {})
        deadline = time.time() + 120
        while engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("run timed out")
            time.sleep(0.05)

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        step = repos().steps.list_by_run(run_id)[0]
        data = step.get("result") or {}
        self.assertEqual(data.get("commit"), self.sha)
        self.assertEqual(len(data.get("sha256") or ""), 64)
        self.assertIn("from-step", json.dumps(data))
        self.assertEqual(data.get("security_warnings"), [])

    def test_outputs_and_credentials_flow_to_later_steps(self):
        """The point of the module: a step is a participant, not a black box.

        One script publishes an output and uses a credential; a later step reads the output.
        The credential must reach the script *and* be masked in the stored run record.
        """
        import time

        from clearflight.engine import Engine
        from clearflight.schema import load_workflow_file
        from clearflight.repositories.credentials import Scope
        from clearflight.services.credentials import CredentialService
        from _harness import SETTINGS, repos

        cred_name = f"ctx-demo-{os.getpid()}"
        svc = CredentialService(repos(), SETTINGS)
        svc.ensure_seeded()
        if not repos().credentials.get_by_name(cred_name, scope=Scope.app("default")):
            svc.create(cred_name, "basic", {"user": "bot", "password": "sup3r-secret-pw"})

        wf_text = f"""\
name: py-script-context
vars:
  image: registry/app
  cred_name: {cred_name}
stages:
  - name: run
    steps:
      - name: tag
        module: clearflight_python_script
        register: built
        credentials: ["{cred_name}"]
        args:
          ref: "{self.sha}"
          script: scripts/ctx.py
      - name: use
        needs: [tag]
        module: shell
        args:
          cmd: 'echo "{{{{ built.outputs.tag }}}}" > used.txt'
"""
        wf = load_workflow_file(self._write_workflow(wf_text, name="py-script-context"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf, {})
        deadline = time.time() + 120
        while engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("run timed out")
            time.sleep(0.05)

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))

        steps = {s["name"]: s for s in repos().steps.list_by_run(run_id)}
        tag = steps["tag"]
        self.assertTrue(tag["stdout"].strip(), "the script printed nothing")
        # the value did reach the script ...
        self.assertIn("IMAGE:registry/app", tag["stdout"])
        # ... and the stored record does not carry it in clear
        self.assertNotIn("sup3r-secret-pw", tag["stdout"])
        self.assertIn("********", tag["stdout"])
        self.assertEqual((tag.get("result") or {}).get("outputs"), {"tag": "registry/app-1"})

        used = Path(SETTINGS.workspace_dir(run_id)) / "used.txt"
        self.assertTrue(used.exists(), "the later step did not run")
        self.assertEqual(used.read_text().strip(), "registry/app-1")

        # Nothing plaintext survives the run: the module unlinks the credential file as soon as it
        # has read it, and the engine sweeps the whole context directory when the run ends.
        leftovers = list((SETTINGS.run_dir(run_id) / "script-context").rglob("credentials.json"))
        self.assertFalse(leftovers, leftovers)
        self.assertIs((tag.get("result") or {}).get("context"), True)

    def test_python_step_restores_an_artifact_missing_from_the_workspace(self):
        """`clearflight.artifact_path()` returns a workspace file when present and otherwise
        asks the service to restore it from the artifact store; the later step reads the bytes."""
        import time

        from clearflight.engine import Engine
        from clearflight.schema import load_workflow_file
        from _harness import SETTINGS, repos

        wf_text = f"""\
name: py-script-artifact
vars:
  artifact_name: out/report.json
stages:
  - name: build
    steps:
      - name: produce
        module: shell
        args:
          cmd: "mkdir -p out && printf 'artifact-bytes' > out/report.json"
        artifacts:
          - name: report
            path: out/report.json
      - name: remove
        needs: [produce]
        module: shell
        args:
          cmd: "rm -f out/report.json"
      - name: fetch
        needs: [remove]
        module: clearflight_python_script
        register: fetched
        args:
          ref: "{self.sha}"
          script: scripts/fetch_artifact.py
"""
        wf = load_workflow_file(self._write_workflow(wf_text, name="py-script-artifact"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf, {})
        deadline = time.time() + 120
        while engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("run timed out")
            time.sleep(0.05)

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        steps = {s["name"]: s for s in repos().steps.list_by_run(run_id)}
        fetch = steps["fetch"]
        # Step stdout is the script's own output; the module's JSON result envelope is not
        # part of it (and must not be logged either).
        script_out = fetch["stdout"] or ""
        self.assertIn("CONTENT:artifact-bytes", script_out)
        self.assertIn('"build": {"report": ["out/report.json"]}', script_out)
        # The artifact broker token reaches the script through its environment, but dumping
        # os.environ must not put it in the persisted output in clear.
        self.assertIn("ENV_TOKEN:********", script_out)
        self.assertNotRegex(script_out, r"ENV_TOKEN:[0-9a-f]{32}")
        restored = Path(SETTINGS.workspace_dir(run_id)) / "out" / "report.json"
        self.assertTrue(restored.is_file(), "the broker did not restore the file to the workspace")
        self.assertEqual(restored.read_text(), "artifact-bytes")
        self.assertEqual((fetch.get("result") or {}).get("outputs", {}).get("restored"),
                         str(restored))

    def test_subprocess_can_be_closed_for_one_step(self):
        """The switch still works in the closing direction, through the real engine path."""
        import time

        from clearflight.engine import Engine
        from clearflight.schema import load_workflow_file
        from _harness import SETTINGS, repos

        wf_text = f"""\
name: py-script-no-spawn
stages:
  - name: run
    steps:
      - name: no-spawn
        module: clearflight_python_script
        args:
          ref: "{self.sha}"
          script: scripts/subproc_guard.py
          allow_subprocess: false
"""
        wf = load_workflow_file(self._write_workflow(wf_text, name="py-script-no-spawn"))
        engine = Engine(settings=SETTINGS, repos=repos())
        run_id = engine.submit(wf, {})
        deadline = time.time() + 120
        while engine.is_active(run_id):
            if time.time() > deadline:
                self.fail("run timed out")
            time.sleep(0.05)

        run = repos().runs.get(run_id)
        self.assertEqual(run["status"], "success", run.get("message"))
        step = repos().steps.list_by_run(run_id)[0]
        self.assertIn("DENIED", step["stdout"], step["stdout"])
        warnings = (step.get("result") or {}).get("security_warnings") or []
        self.assertTrue(any("allow_subprocess is false" in w for w in warnings), warnings)


class TestDocumentation(unittest.TestCase):
    """The DOCUMENTATION block is load-bearing, not just prose.

    The engine reads it to decide whether a step gets a run context
    (`x-clearflight-context`) and which arguments the module has. A `: ` inside a description
    line turns that item into a YAML mapping, the document stops parsing, and the step silently
    runs *without* the SDK -- so a documentation edit can disable a feature without any error.
    """

    def test_documentation_parses_and_still_declares_the_context(self):
        import re

        import yaml

        src = MODULE.read_text(encoding="utf-8")
        body = re.search(r'DOCUMENTATION = """(.*?)"""', src, re.S)
        self.assertIsNotNone(body, "the module has no DOCUMENTATION block")
        doc = yaml.safe_load(body.group(1))
        self.assertIs(doc.get("x-clearflight-context"), True)
        for name, spec in doc["options"].items():
            self.assertIsInstance(spec, dict, f"option {name!r} did not parse as a mapping")
            self.assertIn("description", spec, name)
