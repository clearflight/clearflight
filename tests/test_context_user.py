"""Actor information in ctx: `user` / `user_id` / `user_source` (the three actor columns of runs).

Before this change a run row had no actor and the engine thread had no request context —
so "who triggered this release" vanished as soon as the run started: it was in the audit
log, but the workflow could not read a single line of it, which ruled out things like
"@ the initiator in a notification", "write deployed_by into an artifact", or "notify
only on manual releases".

Now the identity triple is written to runs at launch and the engine reads it back the
same way as `application_id`, exposing it as a built-in in `ctx.env`. Three rules:

1. **The keys always exist**, empty string when unknown — same as `component`, so
   `{{ user }}` is always "present, maybe empty" and a missing key never silently
   changes what `| default(...)` does
2. **They cannot be overwritten** — they are built-ins and go into `_protected`, a
   step register cannot replace them
3. **A rerun keeps the original** — read back from the run row, not "whoever clicked rerun"
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, wait_until, write_component, write_workflow  # noqa: E402

from clearflight.engine import Engine  # noqa: E402
from clearflight.schema import WorkflowError, load_workflow_file  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

WORKFLOW = """
name: ctx-user
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args:
          cmd: 'echo "user=[{{ user }}] id=[{{ user_id }}] src=[{{ user_source }}]"'
        register: out
"""

# the register name deliberately collides with a built-in: a step must not be
# able to rewrite "who started this run"
SHADOW = """
name: ctx-user-shadow
stages:
  - name: s
    steps:
      - name: show
        module: shell
        args:
          cmd: 'echo "{{ user }}"'
        register: user
"""


def _clear_users() -> None:
    r = repos()
    for u in r.users.list():
        r.users.delete(u["id"])


class _EngineCase(unittest.TestCase):
    """Engine / service layer: verify how identity reaches ctx, without HTTP."""

    def setUp(self):
        self.engine = Engine(settings=SETTINGS, repos=repos())
        self.wf = load_workflow_file(write_workflow(WORKFLOW, name="ctx-user"))
        self._runs = []

    def tearDown(self):
        for rid in self._runs:
            try:
                repos().runs.delete(rid)
            except Exception:
                pass

    def _tree(self, rid):
        return repos().contexts.tree(rid)

    def _stdout(self, rid):
        return (self._tree(rid)["steps"]["out"].get("stdout") or "").strip()

    # ------------------------------------------------------------------ cases

    def test_keys_always_present(self):
        """Without an actor all three keys still exist, as empty strings rather than missing keys."""
        rid = self.engine.run_sync(self.wf, {})["id"]
        self._runs.append(rid)
        env = self._tree(rid)["env"]
        self.assertEqual(env["user"], "")
        self.assertEqual(env["user_id"], "")
        self.assertEqual(env["user_source"], "")
        # rendered as empty, not undefined (ChainableUndefined renders empty too,
        # but `is defined` / `| default` behave differently)
        self.assertIn("user=[] id=[] src=[]", self._stdout(rid))

    def test_actor_flows_into_context(self):
        """Started by a logged-in user: name / id / source all reach ctx.env and land on runs."""
        svc = RunService(repos(), SETTINGS)
        rid = svc.run_sync(self.wf, {}, actor="alice", actor_id="u-alice",
                           actor_source="session")["id"]
        self._runs.append(rid)

        env = self._tree(rid)["env"]
        self.assertEqual(env["user"], "alice")
        self.assertEqual(env["user_id"], "u-alice")
        self.assertEqual(env["user_source"], "session")
        self.assertIn("user=[alice] id=[u-alice] src=[session]", self._stdout(rid))
        # the run row itself must carry it too: the list page / debugging reads the database
        row = repos().runs.get(rid)
        self.assertEqual(row["actor"], "alice")
        self.assertEqual(row["actor_id"], "u-alice")
        self.assertEqual(row["actor_source"], "session")

    def test_schedule_and_cli_sources(self):
        """Schedules and the CLI have their own sources, so a workflow can tell a human from a machine."""
        svc = RunService(repos(), SETTINGS)
        rid = svc.run_sync(self.wf, {}, actor="schedule:nightly",
                           actor_source="schedule")["id"]
        self._runs.append(rid)
        self.assertEqual(self._tree(rid)["env"]["user_source"], "schedule")

        rid2 = self.engine.run_sync(self.wf, {}, actor="cli", actor_source="cli")["id"]
        self._runs.append(rid2)
        env2 = self._tree(rid2)["env"]
        self.assertEqual(env2["user"], "cli")
        self.assertEqual(env2["user_source"], "cli")

    def test_register_cannot_overwrite_user(self):
        """A register colliding with a built-in is rejected at load time.

        A step must not be able to rewrite the actor.
        """
        with self.assertRaises(WorkflowError) as caught:
            load_workflow_file(write_workflow(SHADOW, name="ctx-user-shadow"))
        self.assertIn("register `user`", str(caught.exception))

    def test_rerun_keeps_original_actor(self):
        """A rerun keeps the original actor — it reruns that execution, not a new one."""
        svc = RunService(repos(), SETTINGS)
        rid = svc.run_sync(self.wf, {}, actor="carol", actor_id="u-carol",
                           actor_source="session")["id"]
        self._runs.append(rid)
        before = self._tree(rid)["env"]

        self.engine.submit_rerun(self.wf, rid, "s", "show")
        wait_until(lambda: not self.engine.is_active(rid), timeout=15)

        after = self._tree(rid)["env"]
        self.assertEqual(after["user"], "carol")
        self.assertEqual(after["user_id"], "u-carol")
        self.assertEqual(after["user_source"], "session")
        self.assertEqual(after["now"], before["now"], "A rerun must still reproduce the same execution")


# --------------------------------------------------------------------- API layer

COMPONENT = """
name: ctx-user-comp
display: the user built-in component
default_version: "1.0.0"
pipelines:
  - name: ctx-user
    env: staging
"""

PASSWORD = "CorrectHorse9"


class TestApiActor(unittest.TestCase):
    """Over HTTP: the principal resolved by the middleware must reach ctx."""

    @classmethod
    def setUpClass(cls):
        _clear_users()
        write_workflow(WORKFLOW, name="ctx-user")
        write_component(COMPONENT, name="ctx-user-comp")
        from clearflight.api.app import create_app
        from fastapi.testclient import TestClient

        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": "ctx-owner", "password": PASSWORD})
        assert r.status_code == 201, r.text
        body = r.json()
        cls.uid = body["user"]["id"]
        cls.headers = {"Authorization": f"Bearer {body['token']}"}

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            from clearflight.api import deps as api_deps

            for limiter in (api_deps._RUN_LIMITER, api_deps._WRITE_LIMITER):
                limiter.reset()
            _clear_users()

    def _wait(self, rid):
        return wait_until(
            lambda: (repos().runs.get(rid) or {}).get("status")
            in ("success", "failed", "canceled"),
            timeout=25)

    def _start_run(self) -> str:
        r = self.client.post("/api/v1/runs", headers=self.headers,
                             json={"workflow": "ctx-user"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self._wait(rid)
        return rid

    # ------------------------------------------------------------------ cases

    def test_run_carries_logged_in_user(self):
        rid = self._start_run()
        env = repos().contexts.tree(rid)["env"]
        self.assertEqual(env["user"], "ctx-owner")
        self.assertEqual(env["user_id"], self.uid)
        self.assertEqual(env["user_source"], "session")

        row = repos().runs.get(rid)
        self.assertEqual(row["actor"], "ctx-owner")
        self.assertEqual(row["actor_id"], self.uid)
        self.assertEqual(row["actor_source"], "session")

    def test_detail_and_list_expose_actor(self):
        """List and detail must both carry the actor — otherwise the UI still cannot show who ran it."""
        rid = self._start_run()
        detail = self.client.get(f"/api/v1/runs/{rid}", headers=self.headers).json()
        self.assertEqual(detail["actor"], "ctx-owner")
        self.assertEqual(detail["actor_source"], "session")

        page = self.client.get("/api/v1/runs?limit=20", headers=self.headers).json()
        hit = [r for r in page["items"] if r["id"] == rid]
        self.assertTrue(hit, f"the run is missing from the list: {page['items'][:3]}")
        self.assertEqual(hit[0]["actor"], "ctx-owner")
        self.assertEqual(hit[0]["actor_source"], "session")

    def test_release_carries_logged_in_user(self):
        """A release is a run too: the ledger path must carry the actor as well."""
        r = self.client.post("/api/v1/releases", headers=self.headers,
                             json={"component": "ctx-user-comp", "env": "staging",
                                   "version": "1.0.0"})
        self.assertEqual(r.status_code, 201, r.text)
        rid = r.json()["run_id"]
        self.addCleanup(lambda: repos().runs.delete(rid))
        self._wait(rid)

        env = repos().contexts.tree(rid)["env"]
        self.assertEqual(env["user"], "ctx-owner")
        self.assertEqual(env["user_source"], "session")
        # release path: component and user are both available ("who released which component")
        self.assertEqual(env["component"], "ctx-user-comp")


if __name__ == "__main__":
    unittest.main()
