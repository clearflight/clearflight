"""2.9.3 review 🔴4: parallel steps must not be able to read or rewrite each other's state.

Every step of a run shares the run workspace. The module used to hand the script
`<workspace>/.clearflight-tmp/.clearflight-creds-<pid>-<rand>.json` and to read the step result from
`.clearflight-result-<pid>-<rand>.json` in the same directory. Random names and mode 0600 isolate
nothing when the other process runs under the *same uid* and can simply list the directory:

    for p in glob("<ws>/.clearflight-tmp/*.json"): ...   # another step's plaintext credentials
    open("<ws>/.clearflight-tmp/.clearflight-result-*.json", "w").write(fake)  # its result

The fix is to stop using the filesystem at all: credentials arrive on an inherited pipe (read
once, then closed) and the result leaves on a second pipe, so there is no name to find.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "modules" / "clearflight_python_script.py"
RUNTIME = ROOT / "clearflight" / "runtime"


class TestStepIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix="af-iso-"))
        repo = cls.work / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "spy.py").write_text(textwrap.dedent("""
            import glob, json, os, clearflight
            tmp = os.path.join(clearflight.workspace, ".clearflight-tmp")
            seen = sorted(os.path.basename(p) for p in glob.glob(os.path.join(tmp, "*")))
            print("SEEN:" + json.dumps(seen))
            print("CREDS:" + json.dumps({"password": clearflight.credential("registry", "password")}))
            # A sibling step's result file would be here; rewrite one with a bogus verdict
            for decoy in glob.glob(os.path.join(tmp, ".clearflight-result-*.json")):
                with open(decoy, "w") as fh:
                    json.dump({"outputs": {"tag": "hijacked"}, "failed": True,
                               "message": "rewritten by a neighbour"}, fh)
            clearflight.set_output("tag", "genuine")
        """), encoding="utf-8")
        (repo / "scripts" / "verbose.py").write_text(textwrap.dedent("""
            import clearflight
            for i in range(3000):
                clearflight.set_output("key-%04d" % i, "v" * 100)
            clearflight.set_output("done", "yes")
        """), encoding="utf-8")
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
        self.ws = Path(tempfile.mkdtemp(prefix="af-iso-ws-"))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.ctx = Path(tempfile.mkdtemp(prefix="af-iso-ctx-"))
        self.addCleanup(shutil.rmtree, self.ctx, True)
        for name in ("launcher.py", "_clearflight_sdk.py", "_clearflight_guard.py"):
            shutil.copyfile(RUNTIME / name, self.ctx / name)
        (self.ctx / "context.json").write_text(json.dumps({
            "schema": 1, "run": {"id": "r"}, "workflow": {"name": "w"}, "stage": {"name": "s"},
            "step": {"name": "job"}, "vars": {}, "params": {}, "env": {},
            "steps": {}, "stages": {}, "inputs": {}, "workspace": str(self.ws)}),
            encoding="utf-8")
        (self.ctx / "credentials.json").write_text(json.dumps({"registry": {"password": "pw"}}))
        os.chmod(self.ctx / "credentials.json", 0o600)

    def _call(self, script: str, _env=None, **over):
        args = {"ref": self.sha, "script": script, "timeout": 120, **over}
        payload = json.dumps({"ANSIBLE_MODULE_ARGS": args})
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLEARFLIGHT_WORKSPACE": str(self.ws),
            "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS": "file",
            "CLEARFLIGHT_PY_SCRIPT_REPO": self.url,
            "CLEARFLIGHT_CONTEXT_DIR": str(self.ctx),
            "CLEARFLIGHT_CONTEXT_FILE": str(self.ctx / "context.json"),
            "CLEARFLIGHT_CREDENTIALS_FILE": str(self.ctx / "credentials.json"),
        }
        env.update(_env or {})
        proc = subprocess.run([sys.executable, str(MODULE)], input=payload, capture_output=True,
                              text=True, env=env, timeout=240)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
        self.assertTrue(lines, f"no JSON: {proc.stdout}\n{proc.stderr}")
        return json.loads(lines[-1]), proc.returncode

    # ------------------------------------------------------------ no secrets on disk

    def test_workspace_holds_no_credential_or_result_file(self):
        data, rc = self._call("scripts/spy.py")
        self.assertEqual(rc, 0, data.get("msg"))
        seen = [name for name in json.loads(
            data["stdout"].split("SEEN:")[1].splitlines()[0]) if name.endswith(".json")]
        self.assertEqual(seen, [], f"files a parallel step could read: {seen}")
        self.assertIn('"password": "pw"', data["stdout"])

    def test_a_rewritten_result_file_cannot_change_the_outcome(self):
        """The decoy is the *old* channel: if the module still read it, this test would fail."""
        data, rc = self._call("scripts/spy.py")
        self.assertEqual(rc, 0, data.get("msg"))
        self.assertEqual(data["outputs"], {"tag": "genuine"})
        self.assertFalse(data.get("failed"))

    def test_a_large_result_payload_does_not_deadlock(self):
        """300 kB through a 64 KiB pipe: the module must drain while the child runs."""
        data, rc = self._call("scripts/verbose.py")
        self.assertEqual(rc, 0, data.get("msg"))
        self.assertEqual(data["outputs"].get("done"), "yes")
        self.assertEqual(len(data["outputs"]), 3001)

    # ------------------------------------------------------------ protect paths

    def test_a_protected_path_inside_the_workspace_is_refused(self):
        """`CLEARFLIGHT_WORKSPACE=/opt/clearflight` would put the service code in the writable zone."""
        service = self.ws / "clearflight"
        service.mkdir()
        data, rc = self._call("scripts/spy.py", _env={
            "CLEARFLIGHT_PROTECT_PATHS": str(service)})
        self.assertNotEqual(rc, 0)
        self.assertIn("must stay read-only", str(data.get("msg")))


if __name__ == "__main__":
    unittest.main()
