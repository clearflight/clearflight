"""Control (platform release policy): rule evaluation, template CRUD, enforcement modes, gates.

Tested in three layers:

    TestPolicy       pure functions, no database and no files
    TestControlSvc   template read/write, cache, optimistic lock, enforcement modes
    TestControlApi   permissions (system administrator vs application admin) and 422 shape
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from clearflight.schema import Workflow, load_workflow_dict  # noqa: E402
from clearflight.services.control import ControlService, invalidate_cache  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict, PolicyViolation  # noqa: E402
from clearflight.services.policy import evaluate, lint_rules  # noqa: E402

BASE = {
    "name": "payment-ci",
    "vars": {"app_name": "payment", "image_tag": "latest"},
    "stages": [
        {"name": "build", "steps": [
            {"name": "compile", "module": "command"},
        ]},
        {"name": "test", "steps": [
            {"name": "unit", "module": "clearflight_http_check"},
        ]},
        {"name": "deploy", "steps": [
            {"name": "approve", "module": "debug", "trigger": "manual"},
            {"name": "rollout", "module": "shell"},
        ]},
    ],
}


def wf_of(**over) -> Workflow:
    raw = {**BASE, **over}
    return load_workflow_dict(raw)


def ids(violations) -> list:
    return [v.rule_id for v in violations]


class TestPolicy(unittest.TestCase):
    def test_require_stage(self):
        rules = [{"id": "s", "type": "require_stage", "name": "verify"}]
        self.assertEqual(ids(evaluate(wf_of(), rules).violations), ["s"])
        self.assertEqual(evaluate(wf_of(), [{"id": "s", "type": "require_stage",
                                             "name": "test"}]).violations, [])

    def test_require_stage_regex(self):
        rules = [{"id": "s", "type": "require_stage", "name": "ver.*", "match": "regex"}]
        self.assertEqual(len(evaluate(wf_of(), rules).violations), 1)
        rules[0]["name"] = "de.*"
        self.assertEqual(evaluate(wf_of(), rules).violations, [])

    def test_allow_stages(self):
        rules = [{"id": "a", "type": "allow_stages", "names": ["build", "deploy"],
                  "severity": "warn"}]
        out = evaluate(wf_of(), rules).violations
        self.assertEqual(ids(out), ["a"])
        self.assertIn("test", out[0].message)
        self.assertEqual(out[0].severity, "warn")

    def test_require_step_by_trigger(self):
        rules = [{"id": "approve", "type": "require_step",
                  "stage": "deploy", "trigger": "manual"}]
        self.assertEqual(evaluate(wf_of(), rules).violations, [])

        # drop the approval → a violation is required and the hint must say what to add
        no_gate = wf_of(stages=[{"name": "build", "steps": [{"name": "c", "module": "debug"}]},
                                {"name": "deploy", "steps": [{"name": "r", "module": "shell"}]}])
        out = evaluate(no_gate, rules).violations
        self.assertEqual(ids(out), ["approve"])
        self.assertIn("manual approval", out[0].message)

    def test_require_step_missing_stage_is_explicit(self):
        out = evaluate(wf_of(), [{"id": "x", "type": "require_step", "stage": "release",
                                  "module": "debug"}]).violations
        self.assertEqual(ids(out), ["x"])
        self.assertIn("Missing stage", out[0].message)

    def test_require_module_scoped_to_stage(self):
        rules = [{"id": "m", "type": "require_module", "module": "clearflight_http_check",
                  "stage": "test"}]
        self.assertEqual(evaluate(wf_of(), rules).violations, [])
        rules[0]["stage"] = "build"
        self.assertEqual(ids(evaluate(wf_of(), rules).violations), ["m"])

    def test_forbid_module(self):
        out = evaluate(wf_of(), [{"id": "no-shell", "type": "forbid_module",
                                  "module": "shell"}]).violations
        self.assertEqual(ids(out), ["no-shell"])
        self.assertIn("deploy/rollout", out[0].message)

    def test_require_order(self):
        ok = [{"id": "o", "type": "require_order", "stages": ["build", "deploy"]}]
        self.assertEqual(evaluate(wf_of(), ok).violations, [])
        bad = [{"id": "o", "type": "require_order", "stages": ["deploy", "build"]}]
        self.assertEqual(ids(evaluate(wf_of(), bad).violations), ["o"])

    def test_require_var(self):
        rules = [{"id": "v", "type": "require_var", "names": ["app_name", "missing"]}]
        out = evaluate(wf_of(), rules).violations
        self.assertEqual(ids(out), ["v"])
        self.assertIn("missing", out[0].message)

    def test_rule_own_message_wins(self):
        rules = [{"id": "s", "type": "require_stage", "name": "verify",
                  "message": "the checkout pipeline must run verify first"}]
        self.assertEqual(evaluate(wf_of(), rules).violations[0].message,
                         "the checkout pipeline must run verify first")

    def test_broken_rule_does_not_crash_whole_report(self):
        # deliberately bypass lint: an invalid regex degrades this rule into one
        # violation, and later rules still run
        rules = [
            {"id": "bad", "type": "require_stage", "name": "(", "match": "regex"},
            {"id": "ok", "type": "require_stage", "name": "verify"},
        ]
        out = evaluate(wf_of(), rules)
        self.assertTrue(any(v.rule_id == "ok" for v in out.violations))


class TestLint(unittest.TestCase):
    def test_valid_rule_set(self):
        self.assertEqual(lint_rules([
            {"id": "a", "type": "require_stage", "name": "verify"},
            {"id": "b", "type": "require_step", "stage": "deploy", "trigger": "manual"},
        ]), [])

    def test_rejects_bad_rules(self):
        cases = {
            "unknown type": [{"id": "a", "type": "nope"}],
            "missing id": [{"type": "require_stage", "name": "x"}],
            "duplicate id": [{"id": "a", "type": "require_stage", "name": "x"},
                             {"id": "a", "type": "require_stage", "name": "y"}],
            "require_stage missing name": [{"id": "a", "type": "require_stage"}],
            "allow_stages empty": [{"id": "a", "type": "allow_stages", "names": []}],
            "require_step missing stage": [{"id": "a", "type": "require_step",
                                            "module": "debug"}],
            "require_step without condition": [{"id": "a", "type": "require_step", "stage": "x"}],
            "invalid regex": [{"id": "a", "type": "require_stage", "name": "(",
                               "match": "regex"}],
            "unknown field": [{"id": "a", "type": "require_stage", "name": "x", "typo": 1}],
            "invalid severity": [{"id": "a", "type": "require_stage", "name": "x",
                                  "severity": "fatal"}],
            "invalid min": [{"id": "a", "type": "require_stage", "name": "x", "min": "two"}],
        }
        for label, rules in cases.items():
            with self.subTest(label):
                self.assertNotEqual(lint_rules(rules), [], label)


class TestControlSvc(unittest.TestCase):
    def setUp(self):
        self.svc = ControlService(settings=SETTINGS, repos=repos())
        self.svc.repos.controls.delete("global")
        invalidate_cache()

    def tearDown(self):
        self.svc.repos.controls.delete("global")
        invalidate_cache()

    def _save(self, **kw):
        base = {"name": "platform baseline", "rules": [
            {"id": "has-test", "type": "require_stage", "name": "test"}],
            "enabled": True, "enforcement": "block", "actor": "tester"}
        base.update(kw)
        return self.svc.save(**base)

    def test_no_template_means_not_enforced(self):
        wf = wf_of()
        self.assertIsNone(self.svc.template(refresh=True))
        rep = self.svc.report(wf)
        self.assertFalse(rep["enforced"])
        self.assertEqual(rep["reason"], "no_template")
        self.assertEqual(self.svc.enforce(wf)["enforced"], False)   # does not raise

    def test_save_and_version_bump(self):
        first = self._save()
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["enforcement"], "block")
        second = self._save(expected_version=1)
        self.assertEqual(second["version"], 2)
        self.assertEqual(len(second["rules"]), 1)

    def test_optimistic_lock(self):
        self._save()
        self._save(expected_version=1)          # -> v2
        with self.assertRaises(Conflict):
            self._save(expected_version=1)      # still based on v1 -> conflict

    def test_invalid_rules_rejected_before_write(self):
        with self.assertRaises(BadRequest):
            self._save(rules=[{"id": "x", "type": "no-such-rule"}])
        self.assertIsNone(self.svc.repos.controls.get())   # no half-written template

    def test_enforcement_off_and_warn(self):
        wf = wf_of(stages=[{"name": "build", "steps": [
            {"name": "c", "module": "debug"}]}])   # missing the test stage
        self._save(enforcement="off")
        rep = self.svc.report(wf)
        self.assertFalse(rep["enforced"])

        self._save(enforcement="warn")
        rep = self.svc.report(wf)
        self.assertTrue(rep["enforced"])
        self.assertFalse(rep["blocked"])          # warn lets it through
        self.assertEqual(rep["errors"], 1)
        self.svc.enforce(wf)                      # does not raise

    def test_block_raises_with_violations(self):
        wf = wf_of(stages=[{"name": "build", "steps": [
            {"name": "c", "module": "debug"}]}])
        self._save(enforcement="block")
        with self.assertRaises(PolicyViolation) as ctx:
            self.svc.enforce(wf, application_id="default")
        details = ctx.exception.details
        self.assertEqual(details["code"], "policy_violation")
        self.assertEqual(details["violations"][0]["rule_id"], "has-test")
        self.assertEqual(details["template"]["name"], "platform baseline")

    def test_disabled_template_not_enforced(self):
        self._save(enabled=False)
        rep = self.svc.report(wf_of())
        self.assertFalse(rep["enforced"])
        self.assertEqual(rep["reason"], "disabled")

    def test_patch_only_touches_switches(self):
        self._save(enforcement="warn")
        out = self.svc.patch(enforcement="block", enabled=False, actor="tester")
        self.assertEqual(out["enforcement"], "block")
        self.assertFalse(out["enabled"])
        self.assertEqual(out["version"], 1)       # rules unchanged, so no version bump
        with self.assertRaises(BadRequest):
            self.svc.patch(enforcement="loud")

    def test_remove(self):
        self._save()
        self.svc.remove(actor="tester")
        self.assertIsNone(self.svc.template(refresh=True))


class TestSystemAdmin(unittest.TestCase):
    """How a system administrator comes into being, plus the two hard constraints.

    These cases write users into the shared database — cleanup must be thorough,
    otherwise every later API test gets 401.
    """

    def setUp(self):
        from clearflight.services.users import UserService

        self.r = repos()
        for u in self.r.users.list():
            self.r.users.delete(u["id"])
        self.svc = UserService()

    def tearDown(self):
        for u in self.r.users.list():
            self.r.users.delete(u["id"])
        self.r.controls.delete("global")
        invalidate_cache()

    def _register(self, name: str):
        # the password must satisfy the policy: no username, not all digits, not a weak one
        return self.svc.register(name, "CorrectHorse9", user_agent="test")

    def test_first_user_becomes_system_admin(self):
        first = self._register("alice")
        second = self._register("bob")
        self.assertTrue(first["user"]["is_system_admin"])
        self.assertFalse(second["user"]["is_system_admin"])

    def test_concurrent_first_registration_yields_one_admin(self):
        import threading

        barrier = threading.Barrier(2)
        users: list = []
        lock = threading.Lock()

        def reg(name):
            barrier.wait()
            try:
                out = self.svc.register(name, "CorrectHorse9", user_agent="test")
                with lock:
                    users.append(out["user"])
            except Exception as exc:            # noqa: BLE001 - collected, asserted below
                with lock:
                    users.append(exc)

        threads = [threading.Thread(target=reg, args=(f"race-{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertFalse(any(t.is_alive() for t in threads), "both registrations must finish")

        self.assertEqual(len(users), 2, f"expected two results, got {users!r}")
        self.assertFalse(
            any(isinstance(u, Exception) for u in users),
            f"registration must not fail under concurrency: {users!r}")
        admins = [u for u in users if u.get("is_system_admin")]
        self.assertEqual(
            len(admins), 1,
            f"exactly one concurrent registrant may become system admin, got {admins!r}")

    def test_promote_and_demote(self):
        self._register("alice")
        bob = self._register("bob")["user"]
        self.svc.set_system_admin(bob["id"], True, actor="alice")
        self.assertTrue(self.svc.get(bob["id"])["is_system_admin"])
        self.svc.set_system_admin(bob["id"], False, actor="alice")
        self.assertFalse(self.svc.get(bob["id"])["is_system_admin"])

    def test_cannot_demote_self(self):
        alice = self._register("alice")
        self._register("bob")
        with self.assertRaises(Conflict):
            self.svc.set_system_admin(alice["user"]["id"], False,
                                      actor="alice", actor_id=alice["user"]["id"])

    def test_cannot_demote_last_one(self):
        alice = self._register("alice")
        with self.assertRaises(Conflict):
            # the actor is not the user (simulating another administrator), but it is still the last one
            self.svc.set_system_admin(alice["user"]["id"], False,
                                      actor="ops", actor_id="someone-else")

    def test_disabled_account_cannot_be_promoted(self):
        self._register("alice")
        bob = self._register("bob")["user"]
        self.svc.update(bob["id"], disabled=True, actor="alice")
        with self.assertRaises(Conflict):
            self.svc.set_system_admin(bob["id"], True, actor="alice")


class TestPermissionGate(unittest.TestCase):
    def test_system_admin_passes(self):
        from clearflight.api.deps import require_system_admin
        from clearflight.core.security import Principal

        p = Principal("alice", source="session", authenticated=True,
                      is_system_admin=True)
        self.assertIs(require_system_admin(p), p)

    def test_app_admin_does_not(self):
        from clearflight.api.deps import require_system_admin
        from clearflight.core.security import Principal
        from clearflight.services.errors import Forbidden

        p = Principal("bob", source="session", authenticated=True,
                      app_roles={"app-a": "admin"})
        with self.assertRaises(Forbidden):
            require_system_admin(p)

    def test_system_admin_skips_membership(self):
        from clearflight.core.security import Principal

        p = Principal("alice", source="session", authenticated=True,
                      is_system_admin=True)
        self.assertTrue(p.skips_tenant)
        self.assertEqual(p.for_app("not-joined").app_role, "admin")
        self.assertTrue(p.is_admin)

    def test_operator_is_not_a_person_admin(self):
        from clearflight.core.security import Principal

        p = Principal("token", source="token", authenticated=True, is_operator=True)
        self.assertTrue(p.skips_tenant)
        # the token has its own channel and does not impersonate a person
        self.assertFalse(p.is_system_admin)


if __name__ == "__main__":
    unittest.main()
