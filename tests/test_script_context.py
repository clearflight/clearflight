"""Context bundle + `af` SDK: what a Python step can see, and what it still cannot do.

Two layers are tested separately, because they fail differently:

- `clearflight/script_context.py` (the producer) must never let a secret into `context.json`, must remove
  the credential file as soon as it has been read, and must not expose credentials the step did
  not declare.
- `clearflight/runtime/*` (the runtime) must make `import clearflight` behave
  like a documented API, and must refuse
  the operations the step did not opt into — with a message a workflow author can act on.

The third group drives the real module file through the ansible protocol, because that is how the
engine calls it; the engine-level case lives in test_python_script.py next to the other
end-to-end step tests.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

from _harness import SETTINGS, repos  # noqa: E402

MODULE = ROOT / "modules" / "clearflight_python_script.py"
RUNTIME = ROOT / "clearflight" / "runtime"


def _stage_step(name: str = "job", module: str = "clearflight_python_script"):
    from clearflight.schema import Stage, Step

    step = Step(name=name, module=module)
    return Stage(name="build", steps=[step]), step


def _runtime_dir(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("launcher.py", "_clearflight_sdk.py", "_clearflight_guard.py"):
        shutil.copyfile(RUNTIME / name, dest / name)


class TestBundle(unittest.TestCase):
    """The producer: masking, file modes, lifecycle."""

    def setUp(self) -> None:
        from clearflight.script_context import sweep

        self.run_id = f"ctx-{os.getpid()}-{id(self)}"
        self.addCleanup(lambda: sweep(SETTINGS, self.run_id))
        self.workspace = Path(tempfile.mkdtemp(prefix="af-ctx-ws-"))
        self.addCleanup(shutil.rmtree, self.workspace, True)

    def _publish(self, **over):
        from clearflight.script_context import publish

        stage, step = _stage_step()
        view = {
            "vars": {"image": "registry/app", "token_param": "super-secret-value"},
            "env": {"run_id": self.run_id, "user": "alice", "workflow": "demo"},
            "steps": {"checkout": {"commit": "abc123"}},
            "stages": {},
            "inputs": {"build/job": {"reason": "why"}},
        }
        kwargs = dict(settings=SETTINGS, run_id=self.run_id, workflow=None, stage=stage, step=step,
                      workspace=self.workspace, view=view, params={"image": "registry/app"},
                      credentials={"registry": {"user": "bot", "password": "s3cret-pass"}},
                      inputs={"build/job": {"reason": "why"}})
        kwargs.update(over)
        return publish(**kwargs)

    def test_context_json_has_the_run_snapshot(self):
        bundle = self._publish()
        data = json.loads(bundle.context_file.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["run"]["id"], self.run_id)
        self.assertEqual(data["stage"]["name"], "build")
        self.assertEqual(data["step"]["name"], "job")
        self.assertEqual(data["vars"]["image"], "registry/app")
        self.assertEqual(data["params"], {"image": "registry/app"})
        self.assertEqual(data["steps"]["checkout"]["commit"], "abc123")
        self.assertEqual(data["inputs"]["build/job"]["reason"], "why")
        self.assertEqual(data["workspace"], str(self.workspace))

    def test_secret_looking_values_are_masked_before_they_reach_the_file(self):
        from clearflight import redact

        redact.register(self.run_id, ["super-secret-value"], force=True)
        bundle = self._publish()
        raw = bundle.context_file.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-value", raw)
        self.assertIn(redact.MASK, raw)

    def test_credentials_are_not_written_until_a_task_starts(self):
        bundle = self._publish()
        self.assertFalse(bundle.credentials_file.exists(),
                         "a step that never runs must not leave a secret on disk")
        bundle.refresh()
        self.assertTrue(bundle.credentials_file.exists())
        mode = stat.S_IMODE(bundle.credentials_file.stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(json.loads(bundle.credentials_file.read_text())["registry"]["password"],
                         "s3cret-pass")
        bundle.drop_credentials()
        self.assertFalse(bundle.credentials_file.exists())

    def test_env_points_at_the_files_and_omits_credentials_when_none(self):
        bundle = self._publish()
        env = bundle.env()
        self.assertEqual(env["CLEARFLIGHT_CONTEXT_FILE"], str(bundle.context_file))
        self.assertIn("CLEARFLIGHT_CREDENTIALS_FILE", env)
        plain = self._publish(credentials=None)
        self.assertNotIn("CLEARFLIGHT_CREDENTIALS_FILE", plain.env())

    def test_service_code_is_announced_as_read_only(self):
        bundle = self._publish()
        paths = bundle.env().get("CLEARFLIGHT_PROTECT_PATHS", "").splitlines()
        self.assertTrue(any(p.endswith("/clearflight") for p in paths), paths)
        self.assertTrue(any(p.endswith("/modules") for p in paths), paths)

    def test_sweep_removes_the_whole_directory(self):
        from clearflight.script_context import sweep

        bundle = self._publish()
        self.assertTrue(bundle.dir.exists())
        sweep(SETTINGS, self.run_id)
        self.assertFalse(bundle.dir.exists())


class TestArtifactBroker(unittest.TestCase):
    """The service-side restore channel: workspace first, store second, confined to the run."""

    def setUp(self) -> None:
        from clearflight.script_context import ArtifactBroker

        self.ws = Path(tempfile.mkdtemp(prefix="cf-broker-ws-"))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.store = _FakeStore(b"bytes-from-gcs")
        self.repo = _FakeRepo({
            "out/report.json": {"name": "out/report.json",
                                "rel_path": "build/produce/out/report.json"},
        })
        settings = type("S", (), {"artifact_store": "gcs"})()
        self.broker = ArtifactBroker(settings=settings, repos=self.repo, run_id="run-b",
                                     workspace=self.ws, store=self.store)
        self.broker.start()
        self.addCleanup(self.broker.stop)

    def _request(self, name, token=None, timeout=5.0):
        rid = uuid.uuid4().hex
        req = self.broker.channel / f"{rid}.req"
        resp = self.broker.channel / f"{rid}.resp"
        req.write_text(json.dumps({"token": self.broker.token if token is None else token,
                                   "name": name}), encoding="utf-8")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if resp.exists():
                data = json.loads(resp.read_text(encoding="utf-8"))
                resp.unlink()
                return data
            time.sleep(0.02)
        self.fail(f"broker did not answer {name!r}")

    def test_missing_workspace_file_is_restored_from_the_store(self):
        answer = self._request("out/report.json")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["source"], "gcs")
        self.assertEqual(answer["path"], str(self.ws / "out" / "report.json"))
        self.assertEqual((self.ws / "out" / "report.json").read_bytes(), b"bytes-from-gcs")
        self.assertEqual(self.store.opened, [("run-b", "build/produce/out/report.json")])

    def test_existing_workspace_file_is_returned_without_touching_the_store(self):
        (self.ws / "out").mkdir()
        (self.ws / "out" / "report.json").write_text("local", encoding="utf-8")
        answer = self._request("out/report.json")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["source"], "workspace")
        self.assertEqual(self.store.opened, [])

    def test_bad_token_is_refused(self):
        answer = self._request("out/report.json", token="wrong")
        self.assertFalse(answer["ok"])
        self.assertIn("token", answer["error"])
        self.assertEqual(self.store.opened, [])

    def test_unknown_artifact_names_the_available_ones(self):
        answer = self._request("out/nope.json")
        self.assertFalse(answer["ok"])
        self.assertIn("no artifact named", answer["error"])
        self.assertIn("out/report.json", answer["error"])
        self.assertEqual(self.store.opened, [])

    def test_traversal_and_symlink_escapes_are_refused(self):
        outside = Path(tempfile.mkdtemp(prefix="cf-broker-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "secret.txt").write_text("do-not-touch", encoding="utf-8")
        (self.ws / "link").symlink_to(outside, target_is_directory=True)
        for name in ("../outside.txt", "/etc/passwd", "link/secret.txt"):
            with self.subTest(name=name):
                answer = self._request(name)
                self.assertFalse(answer["ok"], answer)
                self.assertEqual(self.store.opened, [])
        self.assertEqual((outside / "secret.txt").read_text(), "do-not-touch")


class _FakeStore:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.opened = []

    def open(self, run_id, rel_path):
        self.opened.append((run_id, rel_path))
        return io.BytesIO(self.data)


class _FakeRepo:
    def __init__(self, rows) -> None:
        self.rows = rows

    def find_by_name(self, run_id, name):
        return self.rows.get(name)

    def names_by_run(self, run_id, limit=20):
        return sorted(self.rows)


class TestRuntime(unittest.TestCase):
    """The launcher + SDK + guard, driven exactly as the module drives them."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="clearflight-runtime-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.ctx = self.dir / "ctx"
        _runtime_dir(self.ctx)
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        self.script = self.ws / "job.py"
        self.result = self.ws / ".clearflight-tmp" / "result.json"
        self.result.parent.mkdir(parents=True)
        self.creds = self.ctx / "credentials.json"
        self.creds.write_text(json.dumps({"registry": {"user": "bot", "password": "p4ssw0rd!"}}))
        os.chmod(self.creds, 0o600)
        self.context = self.ctx / "context.json"
        self.context.write_text(json.dumps({
            "schema": 1,
            "run": {"id": "run-1", "user": "alice"},
            "workflow": {"name": "demo"},
            "stage": {"name": "build"},
            "step": {"name": "job"},
            "vars": {"image": "registry/app"},
            "params": {"image": "registry/app"},
            "env": {"run_id": "run-1"},
            "steps": {"checkout": {"commit": "abc123"}},
            "stages": {},
            "inputs": {"build/job": {"reason": "because"}, "job": {"reason": "because"}},
            "workspace": str(self.ws),
        }), encoding="utf-8")

    def _run(self, source: str, *, policy: dict | None = None, args: list[str] | None = None,
             remove_context: bool = False):
        self.script.write_text(textwrap.dedent(source), encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.ws),
            "TMPDIR": str(self.ws),
            "CLEARFLIGHT_CONTEXT_FILE": "" if remove_context else str(self.context),
            "CLEARFLIGHT_CREDENTIALS_FILE": "" if remove_context else str(self.creds),
            "CLEARFLIGHT_RESULT_FILE": str(self.result),
            "CLEARFLIGHT_GUARD_POLICY": json.dumps(policy or {"write_roots": [str(self.ws), "/tmp"]}),
            "PYTHONUNBUFFERED": "1",
        }
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(self.ctx / "launcher.py"), str(self.script),
             *(args or [])],
            capture_output=True, text=True, env=env, cwd=str(self.ws), timeout=120)
        payload = {}
        if self.result.exists():
            payload = json.loads(self.result.read_text(encoding="utf-8"))
        return proc, payload

    # ------------------------------------------------------------ the API

    def test_script_reads_context_and_publishes_outputs(self):
        proc, payload = self._run("""
            import json, clearflight
            assert clearflight.var("image") == "registry/app"
            assert clearflight.var("missing", "fallback") == "fallback"
            assert clearflight.steps["checkout"]["commit"] == "abc123"
            assert clearflight.input("reason") == "because"
            assert clearflight.credential("registry", "user") == "bot"
            assert clearflight.credential_names() == ["registry"]
            open("artifact.txt", "w").write("x")
            clearflight.set_output("tag", "v1")
            clearflight.set_outputs(digest="sha256:abc")
            clearflight.artifact("artifact.txt")
            print("RESULT:" + json.dumps(payload_of(af)))
        """.replace("payload_of(af)", "clearflight.outputs"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(payload["outputs"], {"tag": "v1", "digest": "sha256:abc"})
        self.assertEqual(payload["artifacts"], ["artifact.txt"])
        self.assertIn("RESULT:", proc.stdout)

    def test_credential_file_is_gone_before_user_code_runs(self):
        proc, _ = self._run("""
            import os, clearflight
            print("EXISTS:", os.path.exists(os.environ.get("CLEARFLIGHT_CREDENTIALS_FILE", "")))
            print("TOKEN:", clearflight.credential("registry", "password"))
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("EXISTS: False", proc.stdout)
        self.assertIn("TOKEN: p4ssw0rd!", proc.stdout)

    def _write_inputs(self, inputs: dict, stage: str = "release", step: str = "push") -> None:
        self.context.write_text(json.dumps({
            "schema": 1,
            "run": {"id": "run-1", "user": "alice"},
            "workflow": {"name": "demo"},
            "stage": {"name": stage},
            "step": {"name": step},
            "vars": {}, "params": {}, "env": {}, "steps": {}, "stages": {},
            "inputs": inputs,
            "workspace": str(self.ws),
        }), encoding="utf-8")

    def test_input_reads_another_gate_cross_step(self):
        """DEF-019: `input(key)` also reads the single other gate that submitted the key."""
        self._write_inputs({"uat/sign-off": {"reason": "approved"},
                            "sign-off": {"reason": "approved"}})
        proc, _ = self._run("""
            import clearflight
            assert clearflight.input("reason") == "approved"
            assert clearflight.input("reason", stage="uat", step="sign-off") == "approved"
            assert clearflight.input("nope", "fallback") == "fallback"
            print("OK")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_input_raises_when_two_gates_submit_the_same_key(self):
        """Ambiguity must fail loudly, naming the candidate gates, not pick one silently."""
        self._write_inputs({"uat/sign-off": {"reason": "a"},
                            "prod/sign-off": {"reason": "b"}})
        proc, _ = self._run("""
            import clearflight
            try:
                clearflight.input("reason")
            except clearflight.ClearFlightError as e:
                print("AMBIG:", e)
            else:
                raise SystemExit("expected ClearFlightError")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("AMBIG:", proc.stdout)
        self.assertIn("uat/sign-off", proc.stdout)
        self.assertIn("prod/sign-off", proc.stdout)

    def test_artifact_path_returns_a_workspace_file(self):
        out = self.ws / "out"
        out.mkdir(exist_ok=True)
        (out / "report.json").write_text("ws-bytes", encoding="utf-8")
        self.context.write_text(json.dumps({
            **json.loads(self.context.read_text(encoding="utf-8")),
            "artifacts": {"build": {"report": ["out/report.json"]}},
        }), encoding="utf-8")
        proc, _ = self._run("""
            import json, clearflight
            path = clearflight.artifact_path("out/report.json")
            print("PATH:" + path)
            print("DATA:" + open(path).read())
            print("NAMED:" + json.dumps(clearflight.artifacts, sort_keys=True))
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DATA:ws-bytes", proc.stdout)
        self.assertIn(f"PATH:{self.ws.resolve() / 'out' / 'report.json'}", proc.stdout)
        self.assertIn('NAMED:{"build": {"report": ["out/report.json"]}}', proc.stdout)

    def test_artifact_path_rejects_traversal_and_missing_without_channel(self):
        proc, _ = self._run("""
            import clearflight
            try:
                clearflight.artifact_path("../outside.txt")
            except clearflight.ClearFlightError as exc:
                print("TRAVERSAL:" + str(exc))
            try:
                clearflight.artifact_path("out/missing.json")
            except clearflight.ClearFlightError as exc:
                print("MISSING:" + str(exc))
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TRAVERSAL:", proc.stdout)
        self.assertIn("inside the workspace", proc.stdout)
        self.assertIn("MISSING:", proc.stdout)
        self.assertIn("not in the workspace", proc.stdout)

    def test_unknown_variable_and_credential_fail_with_a_hint(self):
        proc, _ = self._run("""
            import clearflight
            try:
                clearflight.var("nope")
            except clearflight.ClearFlightError as exc:
                print("VAR:", exc)
            try:
                clearflight.credential("other")
            except clearflight.ClearFlightError as exc:
                print("CRED:", exc)
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("variable 'nope' is not defined", proc.stdout)
        self.assertIn("Add it to the step's `credentials:` list", proc.stdout)

    def test_af_fail_sets_the_step_message_without_a_traceback(self):
        proc, payload = self._run("""
            import clearflight
            clearflight.set_output("partial", 1)
            clearflight.fail("the registry rejected the tag")
        """)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(payload["message"], "the registry rejected the tag")
        self.assertTrue(payload["failed"])
        self.assertEqual(payload["outputs"], {"partial": 1})
        self.assertNotIn("Traceback", proc.stderr)

    def test_exception_keeps_a_traceback(self):
        proc, payload = self._run("""
            raise RuntimeError("boom")
        """)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Traceback", proc.stderr)
        self.assertIn("RuntimeError: boom", payload["message"])

    def test_script_directory_is_importable_but_cannot_shadow_the_sdk(self):
        (self.ws / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
        (self.ws / "clearflight.py").write_text("raise SystemExit('shadowed')\n", encoding="utf-8")
        # `sdk` and `guard` are ordinary names a repository may use itself. The runtime files are
        # `_clearflight_sdk.py` / `_clearflight_guard.py` for exactly this reason: the launcher
        # imports them before the script directory is on sys.path, so occupying those two names
        # meant a script's own module was silently replaced and the traceback never mentioned
        # ClearFlight.
        (self.ws / "sdk.py").write_text("GREETING = 'my-own-sdk'\n", encoding="utf-8")
        (self.ws / "guard.py").write_text("GREETING = 'my-own-guard'\n", encoding="utf-8")
        proc, _ = self._run("""
            import clearflight, helper, sdk, guard
            print("HELPER:", helper.VALUE)
            print("SDK:", clearflight.__version__)
            print("OWN SDK:", sdk.GREETING)
            print("OWN GUARD:", guard.GREETING)
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("HELPER: 42", proc.stdout)
        self.assertIn("SDK: 2", proc.stdout)
        self.assertIn("OWN SDK: my-own-sdk", proc.stdout)
        self.assertIn("OWN GUARD: my-own-guard", proc.stdout)

    # ------------------------------------------------------------ the guard

    def test_guard_refuses_writes_outside_the_workspace(self):
        proc, _ = self._run("""
            for path in ("/usr/lib/af-probe", "/etc/af-probe"):
                try:
                    open(path, "w").write("x")
                    print(path, "ALLOWED")
                except PermissionError as exc:
                    print(path, "DENIED", "clearflight_python_script" in str(exc))
            open("inside.txt", "w").write("ok")
            print("INSIDE OK")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("/usr/lib/af-probe DENIED True", proc.stdout)
        self.assertIn("/etc/af-probe DENIED True", proc.stdout)
        self.assertIn("INSIDE OK", proc.stdout)

    def test_guard_refuses_subprocess_and_network_unless_the_policy_grants_them(self):
        proc, _ = self._run("""
            import socket, subprocess
            def attempt(name, fn):
                try:
                    fn()
                    print(name, "ALLOWED")
                except PermissionError:
                    print(name, "DENIED")
            attempt("subprocess", lambda: subprocess.run(["/bin/true"]))
            attempt("network", lambda: socket.create_connection(("1.1.1.1", 80), timeout=1))
            attempt("ctypes", lambda: __import__("ctypes").CDLL("libc.so.6"))
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("subprocess DENIED", proc.stdout)
        self.assertIn("network DENIED", proc.stdout)
        self.assertIn("ctypes DENIED", proc.stdout)

    def test_expected_capabilities_can_be_granted(self):
        proc, _ = self._run("""
            import subprocess
            print(subprocess.run(["/bin/echo", "hi"], capture_output=True, text=True).stdout.strip())
        """, policy={"write_roots": [str(self.ws)], "allow_subprocess": True})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hi", proc.stdout)

    def test_symlink_escape_is_resolved_before_the_check(self):
        os.symlink("/etc/hostname", self.ws / "sneaky")
        proc, _ = self._run("""
            try:
                open("sneaky", "w").write("x")
                print("ALLOWED")
            except PermissionError:
                print("DENIED")
        """)
        self.assertIn("DENIED", proc.stdout)

    def test_guard_refuses_a_write_that_goes_through_dir_fd(self):
        """`os.open("name", O_CREAT, dir_fd=fd)` creates the file in *fd's* directory.

        `inside()` resolved relative paths against the cwd, so opening a directory fd and then
        writing a relative name walked straight past the hook — as root, that is
        `~/.ssh/authorized_keys`. The fd, not the cwd, decides the target.
        """
        outside = Path(tempfile.mkdtemp(prefix="clearflight-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        proc, _ = self._run(f"""
            import os
            fd = os.open({str(outside)!r}, os.O_RDONLY)
            try:
                os.open("dirfd-probe", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
                print("DIRFD ALLOWED")
            except PermissionError:
                print("DIRFD DENIED")
            finally:
                os.close(fd)
        """, policy={"write_roots": [str(self.ws)]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DIRFD DENIED", proc.stdout)
        self.assertFalse((outside / "dirfd-probe").exists())

    def test_guard_still_allows_a_dir_fd_write_inside_the_workspace(self):
        proc, _ = self._run("""
            import os
            fd = os.open(".", os.O_RDONLY)
            try:
                fh = os.open("inside-dirfd.txt", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
                os.write(fh, b"ok")
                os.close(fh)
                print("DIRFD INSIDE OK")
            finally:
                os.close(fd)
        """, policy={"write_roots": [str(self.ws)]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DIRFD INSIDE OK", proc.stdout)

    def test_guard_refuses_fork(self):
        proc, _ = self._run("""
            import os
            try:
                pid = os.fork()
            except PermissionError:
                print("FORK DENIED")
            else:
                if pid == 0:
                    os._exit(0)
                os.waitpid(pid, 0)
                print("FORK ALLOWED")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("FORK DENIED", proc.stdout)

    def test_dangerous_os_process_calls_are_always_denied(self):
        """Direct os process APIs are refused even when subprocess is granted."""
        proc, _ = self._run("""
            import os
            def attempt(label, fn):
                try:
                    fn()
                    print(label, "ALLOWED")
                except PermissionError as exc:
                    print(label, "DENIED", "direct os process APIs" in str(exc))
            attempt("system", lambda: os.system("/bin/true"))
            attempt("popen", lambda: os.popen("/bin/true"))
            attempt("fork", lambda: os.fork())
            attempt("execv", lambda: os.execv("/bin/true", ["/bin/true"]))
            attempt("spawnv", lambda: os.spawnv(os.P_WAIT, "/bin/true", ["/bin/true"]))
            attempt("posix_spawn", lambda: os.posix_spawn("/bin/true", ["/bin/true"], {}))
        """, policy={"write_roots": [str(self.ws)], "allow_subprocess": True})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("system", "popen", "fork", "execv", "spawnv", "posix_spawn"):
            self.assertIn(f"{name} DENIED True", proc.stdout)

    def test_without_a_context_file_the_sdk_is_empty_but_present(self):
        proc, _ = self._run("""
            import clearflight
            print("WORKSPACE:", clearflight.workspace)
            print("VARS:", clearflight.vars)
        """, remove_context=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("VARS: {}", proc.stdout)


class TestModuleWithContext(unittest.TestCase):
    """The real module file, driven through the ansible protocol with a context directory."""

    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix="af-ctx-mod-"))
        repo = cls.work / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "job.py").write_text(textwrap.dedent("""
            import json, os, clearflight
            print("PAYLOAD:" + json.dumps({
                "image": clearflight.vars.get("image"),
                "secret_file_exists": os.path.exists(os.environ.get("CLEARFLIGHT_CREDENTIALS_FILE", "")),
                "password": clearflight.credential("registry", "password"),
                "workspace_writable": (open("w.txt", "w").write("x") == 1),
            }))
            clearflight.set_output("tag", "v1")
        """), encoding="utf-8")
        (repo / "scripts" / "no_sdk.py").write_text(
            "import clearflight\nprint('should not import')\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
        cls.sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                 capture_output=True, text=True).stdout.strip()
        cls.url = f"file://{repo}"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="af-ctx-ws-"))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.ctx = Path(tempfile.mkdtemp(prefix="af-ctx-dir-"))
        self.addCleanup(shutil.rmtree, self.ctx, True)
        _runtime_dir(self.ctx)
        (self.ctx / "context.json").write_text(json.dumps({
            "schema": 1, "run": {"id": "r"}, "workflow": {"name": "w"}, "stage": {"name": "s"},
            "step": {"name": "job"}, "vars": {"image": "app"}, "params": {}, "env": {},
            "steps": {}, "stages": {}, "inputs": {}, "workspace": str(self.ws)}),
            encoding="utf-8")
        (self.ctx / "credentials.json").write_text(json.dumps({"registry": {"password": "pw"}}))
        os.chmod(self.ctx / "credentials.json", 0o600)

    def _call(self, **args):
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": {
            "ref": self.sha, "script": "scripts/job.py", "timeout": 60, **args}})
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLEARFLIGHT_WORKSPACE": str(self.ws),
            "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
            "CLEARFLIGHT_PY_SCRIPT_REPO": self.url,
            "CLEARFLIGHT_CONTEXT_DIR": str(self.ctx),
            "CLEARFLIGHT_CONTEXT_FILE": str(self.ctx / "context.json"),
            "CLEARFLIGHT_CREDENTIALS_FILE": str(self.ctx / "credentials.json"),
        }
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env=env, timeout=180)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
        self.assertTrue(lines, f"no JSON: {proc.stdout}\n{proc.stderr}")
        return json.loads(lines[-1]), proc.returncode

    def test_module_hands_context_and_credentials_to_the_script(self):
        data, rc = self._call()
        self.assertEqual(rc, 0, data.get("msg"))
        self.assertIs(data["context"], True)
        self.assertEqual(data["outputs"], {"tag": "v1"})
        self.assertIn('"secret_file_exists": false', data["stdout"])
        self.assertIn('"password": "pw"', data["stdout"])
        self.assertIn('"workspace_writable": true', data["stdout"])
        self.assertFalse((self.ctx / "credentials.json").exists(),
                         "the module must remove the plaintext file after reading it")

    def test_require_context_fails_loudly_without_one(self):
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": {
            "ref": self.sha, "script": "scripts/job.py", "context": "require"}})
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLEARFLIGHT_WORKSPACE": str(self.ws),
            "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
            "CLEARFLIGHT_PY_SCRIPT_REPO": self.url,
        }
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env=env, timeout=120)
        data = json.loads([ln for ln in proc.stdout.splitlines() if ln.startswith("{")][-1])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("context: require", data["msg"])

    def test_a_launcher_planted_in_the_workspace_is_never_used(self):
        """`CLEARFLIGHT_CONTEXT_DIR` empty must not degrade to Path(".") and pick up ./launcher.py."""
        (self.ws / "launcher.py").write_text("raise SystemExit('hijacked')\n", encoding="utf-8")
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": {
            "ref": self.sha, "script": "scripts/no_sdk.py"}})
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLEARFLIGHT_WORKSPACE": str(self.ws),
            "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
            "CLEARFLIGHT_PY_SCRIPT_REPO": self.url,
            "CLEARFLIGHT_CONTEXT_DIR": "",
            "CLEARFLIGHT_CONTEXT_FILE": "",
        }
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env=env, timeout=120)
        data = json.loads([ln for ln in proc.stdout.splitlines() if ln.startswith("{")][-1])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("hijacked", json.dumps(data))
        self.assertIn("No module named 'clearflight'", data["msg"])

    def test_context_off_means_no_sdk(self):
        data, rc = self._call(script="scripts/no_sdk.py", context="off")
        self.assertNotEqual(rc, 0)
        self.assertIn("No module named 'clearflight'", data["msg"])

    def test_system_protection_is_reported(self):
        data, rc = self._call()
        self.assertEqual(rc, 0, data.get("msg"))
        sandbox = data["sandbox"]
        self.assertIs(sandbox["system_protected"], True)
        self.assertGreater(sandbox["read_only_paths"], 0)
        # the recorded posture: network and subprocesses are open unless the step closes them
        self.assertIs(sandbox["subprocess_allowed"], True)
        self.assertIs(sandbox["network_isolated"], False)


class TestEngineHandsInputsToTheBundle(unittest.TestCase):
    """What the engine puts in `context.json` when it publishes a step's bundle.

    DEF-019: the engine used to read `variables["inputs"]`, a key that never exists
    (`variables` holds wf.vars + launch params + built-ins; input values live in their own
    rows), and then coerced the `None` to `{}`. That explicit empty dict also defeated the
    producer's own fallback to `view["inputs"]`, so `af.inputs` was always empty.
    """

    def setUp(self) -> None:
        from clearflight.script_context import sweep

        self.run_id = f"ctx-engine-{os.getpid()}-{id(self)}"
        self.addCleanup(lambda: sweep(SETTINGS, self.run_id))
        self.workspace = Path(tempfile.mkdtemp(prefix="af-ctx-ws-"))
        self.addCleanup(shutil.rmtree, self.workspace, True)

    def _publish(self, inputs, view_inputs):
        from clearflight.engine import Engine
        from clearflight.schema import Stage, Step

        stage = Stage(name="build", steps=[Step(name="job", module="clearflight_python_script")])
        view = {"vars": {}, "env": {}, "steps": {}, "stages": {}, "inputs": view_inputs}
        bundle = Engine(settings=SETTINGS, repos=repos())._publish_script_context(
            self.run_id, None, stage, stage.steps[0], self.workspace, view,
            {"launch": "param"}, None, inputs=inputs)
        self.assertIsNotNone(bundle)
        return json.loads(bundle.context_file.read_text(encoding="utf-8"))

    def test_submitted_values_reach_the_file(self):
        """The values just submitted to the gate come from step_vars, not from the run view."""
        data = self._publish({"build/job": {"reason": "why"}}, {})
        self.assertEqual(data["inputs"], {"build/job": {"reason": "why"}})

    def test_a_missing_inputs_argument_still_falls_back_to_the_view(self):
        """No caller value -> the producer's own fallback, not an empty dict."""
        data = self._publish(None, {"build/job": {"reason": "why"}})
        self.assertEqual(data["inputs"], {"build/job": {"reason": "why"}})


if __name__ == "__main__":
    unittest.main()
