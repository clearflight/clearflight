"""Components and releases: version inference, component registry, release ledger
(repository / service / end to end)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import (  # noqa: E402
    repos, wait_until, write_component, write_workflow,
    )

from clearflight.components import ComponentError, discover_components, load_component_dict  # noqa: E402
from clearflight.services import versions  # noqa: E402
from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.errors import BadRequest, Conflict, NotFound  # noqa: E402
from clearflight.services.releases import ReleaseService  # noqa: E402
from clearflight.services.runs import RunService  # noqa: E402

ECHO = """
name: rel-echo
stages:
  - name: build
    steps:
      - {name: ping, module: command, args: {cmd: "echo ok"}}
"""

SLOW = """
name: rel-slow
stages:
  - name: nap
    steps:
      - {name: sleep, module: shell, args: {cmd: "sleep 15"}}
"""


def comp_yml(name: str, wf: str, default: str = "1.0.0",
             envs=("staging", "prod")) -> str:
    lines = [f"name: {name}", f"display: {name} display name", "description: test component",
             f'default_version: "{default}"', "pipelines:"]
    for env in envs:
        lines += [f"  - name: {wf}", f"    env: {env}", "    params:",
                  f"      deploy_target: {env}"]
    return "\n".join(lines) + "\n"


class TestVersions(unittest.TestCase):
    """Version inference only serves "prefill the input box", so it never raises."""

    CASES = [
        ("1.0.0", "1.0.1"),
        ("v1.0.0", "v1.0.1"),
        ("1.2", "1.2.1"),
        ("2", "2.0.1"),
        ("1.0.0-rc1", "1.0.1"),
        ("1.0.0+build5", "1.0.1"),
        ("0.9", "0.9.1"),
        ("2024.06.01-beta", "2024.6.2"),
        ("rel-2024", "rel-2024"),     # unparsable -> returned as-is
        ("latest", "latest"),
    ]

    def test_bump_patch_cases(self):
        for current, expect in self.CASES:
            with self.subTest(current=current):
                self.assertEqual(versions.bump_patch(current), expect)

    def test_first_release_uses_default_without_bump(self):
        self.assertEqual(versions.next_version(None, "1.0.0"), "1.0.0")
        self.assertEqual(versions.next_version("", "0.2.0"), "0.2.0")
        self.assertEqual(versions.next_version("   ", "3.1.4"), "3.1.4")

    def test_never_raises_on_weird_input(self):
        for value in (None, "", "  ", "!!!", "1.0.0.0.0.0", "v", "1.0.0-ünïcode"):
            with self.subTest(value=value):
                self.assertIsInstance(versions.next_version(value), str)

    def test_parse_version(self):
        nums, prefix, ok = versions.parse_version("v1.2.3-rc1")
        self.assertTrue(ok)
        self.assertEqual(nums, [1, 2, 3])
        self.assertEqual(prefix, "v")
        self.assertFalse(versions.parse_version("nope")[2])


class TestComponentModel(unittest.TestCase):
    def test_load_valid(self):
        comp = load_component_dict({
            "name": "ok-comp",
            "display": "normal component",
            "default_version": "1.2.3",
            "pipelines": [{"name": "w", "env": "prod", "params": {"a": 1}}],
        })
        self.assertEqual(comp.name, "ok-comp")
        self.assertEqual(comp.pipelines[0].env, "prod")
        self.assertEqual(comp.pipelines[0].params, {"a": 1})

    def test_env_defaults_and_path_only(self):
        comp = load_component_dict({"name": "c1", "pipelines": [{"path": "/tmp/w.yml"}]})
        self.assertEqual(comp.pipelines[0].env, "default")

    def test_invalid_name_rejected(self):
        for bad in ("Bad-Name", "-lead", "_x", "naïve-name", "a" * 65):
            with self.subTest(bad=bad):
                with self.assertRaises(ComponentError):
                    load_component_dict({"name": bad, "pipelines": [{"name": "w"}]})

    def test_requires_pipeline(self):
        with self.assertRaises(ComponentError):
            load_component_dict({"name": "no-pipe"})

    def test_pipeline_needs_name_or_path(self):
        with self.assertRaises(ComponentError):
            load_component_dict({"name": "c2", "pipelines": [{"env": "dev"}]})

    def test_default_flag_optional_and_single(self):
        comp = load_component_dict({
            "name": "def-ok",
            "pipelines": [
                {"name": "a", "env": "staging"},
                {"name": "b", "env": "prod", "default": True},
            ],
        })
        self.assertFalse(comp.pipelines[0].default)
        self.assertTrue(comp.pipelines[1].default)

        # Both marked default -> the release dialog has no unique answer, so it is invalid
        with self.assertRaises(ComponentError):
            load_component_dict({
                "name": "def-bad",
                "pipelines": [
                    {"name": "a", "env": "staging", "default": True},
                    {"name": "b", "env": "prod", "default": True},
                ],
            })

    def test_duplicate_env_allowed(self):
        """env is only a label: two bindings both called dev are perfectly legal; identity
        comes from the id."""
        comp = load_component_dict({"name": "c3", "pipelines": [
            {"name": "w", "env": "dev"}, {"name": "w2", "env": "dev"},
        ]})
        self.assertEqual([p.env for p in comp.pipelines], ["dev", "dev"])
        self.assertEqual([p.id for p in comp.pipelines], ["p1", "p2"])

    def test_duplicate_id_rejected(self):
        with self.assertRaises(ComponentError):
            load_component_dict({"name": "c3b", "pipelines": [
                {"id": "x", "name": "w"}, {"id": "x", "name": "w2"},
            ]})

    def test_missing_id_generated_by_position(self):
        comp = load_component_dict({"name": "c3c", "pipelines": [
            {"name": "a"}, {"name": "b"}, {"name": "c"},
        ]})
        self.assertEqual([p.id for p in comp.pipelines], ["p1", "p2", "p3"])

    def test_unknown_field_rejected(self):
        with self.assertRaises(ComponentError):
            load_component_dict({"name": "c4", "bogus": 1, "pipelines": [{"name": "w"}]})

    def test_discover_skips_broken_and_dedups(self):
        """The yml parser is still used to read the bundled examples at seed time."""
        import tempfile

        d = Path(tempfile.mkdtemp(prefix="cf-discover-"))
        (d / "disc-a.yml").write_text(comp_yml("disc-a", "rel-echo"), encoding="utf-8")
        (d / "broken.yml").write_text("name: invalid-name!\n", encoding="utf-8")
        (d / "disc-a2.yml").write_text(comp_yml("disc-a", "rel-echo", default="9.9.9"),
                                       encoding="utf-8")
        comps = discover_components([d])
        names = [c.name for c in comps]
        self.assertIn("disc-a", names)
        self.assertEqual(names.count("disc-a"), 1)
        # For the same name the later one replaces the earlier one
        self.assertEqual(next(c for c in comps if c.name == "disc-a").default_version, "9.9.9")


class TestComponentService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(ECHO, name="rel-echo")
        write_component(comp_yml("svc-comp", "rel-echo", default="1.0.0"), name="svc-comp")
        write_component(comp_yml("svc-env", "rel-echo", default="0.5.0",
                                 envs=("staging", "prod")), name="svc-env")
        cls.svc = ComponentService(repos=repos())

    def test_list_decorates_versions(self):
        items = self.svc.list()
        comp = next(i for i in items if i["name"] == "svc-comp")
        self.assertEqual(comp["default_version"], "1.0.0")
        self.assertTrue(comp["pipelines"])
        # With no release record: current version = default_version, next is not bumped again
        self.assertIn(comp["next_version"], ("1.0.0", "1.0.1"))

    def test_get_missing(self):
        self.assertIsNone(self.svc.get("no-such-component"))
        with self.assertRaises(NotFound):
            self.svc.require("no-such-component")

    def test_version_hint_first_release(self):
        hint = self.svc.version_hint("svc-comp", "staging")
        self.assertEqual(hint["env"], "staging")
        self.assertEqual(hint["default_version"], "1.0.0")
        self.assertEqual(hint["next"], hint["current"] or "1.0.0")

    def test_version_hint_per_env(self):
        """The same environment takes its own latest; other environments do not affect it."""
        svc = ReleaseService(repos=repos())
        try:
            created = [
                svc.create(component="svc-env", version="1.0.0", env="staging"),
                svc.create(component="svc-env", version="2.0.0", env="prod"),
            ]
            for rel in created:
                wait_until(
                    lambda rid=rel["id"]: repos().releases.get(rid)["status"]
                    not in ("pending", "running"),
                    timeout=40, interval=0.2)
            self.assertEqual(self.svc.version_hint("svc-env", "staging")["next"], "1.0.1")
            self.assertEqual(self.svc.version_hint("svc-env", "prod")["next"], "2.0.1")
            self.assertEqual(self.svc.next_version("svc-env", "staging"), "1.0.1")
        finally:
            pass   # cleanup is left to tearDown

    def test_cache_picks_up_new_file(self):
        # The directory fingerprint changed (a new file) -> visible without refresh
        write_component(comp_yml("svc-late", "rel-echo"), name="svc-late")
        names = [c["name"] for c in self.svc.list()]
        self.assertIn("svc-late", names)
        self.assertIn("svc-late", [c["name"] for c in self.svc.list()])


class TestReleaseRepository(unittest.TestCase):
    def setUp(self):
        self.repo = repos().releases

    def _mk(self, component: str, version: str, env: str = "staging") -> str:
        import uuid
        rid = uuid.uuid4().hex[:12]
        self.repo.create(release_id=rid, component=component, version=version, env=env,
                         workflow="w", workflow_path="/tmp/w.yml", run_id=None,
                         params={"version": version}, created_by="tester")
        return rid

    def test_create_and_get(self):
        rid = self._mk("repo-comp", "1.0.0")
        item = self.repo.get(rid)
        self.assertIsNotNone(item)
        self.assertEqual(item["status"], "pending")
        self.assertTrue(item["run_missing"], "run_missing should be set when no run is linked")
        self.assertEqual(item["params"], {"version": "1.0.0"})
        # The ledger is immutable: the repository layer does not offer it either, so nobody
        # casually uses a backdoor someday
        self.assertFalse(hasattr(self.repo, "delete"), "the release ledger offers no delete")

    def test_latest_version_and_has_success(self):
        self._mk("repo-comp2", "1.0.0")
        self._mk("repo-comp2", "1.1.0", env="prod")
        self.assertEqual(self.repo.latest_version("repo-comp2"), "1.1.0")
        self.assertEqual(self.repo.latest_version("repo-comp2", "staging"), "1.0.0")
        self.assertFalse(self.repo.has_success("repo-comp2", "1.0.0", "staging"))

    def test_page_filters(self):
        self._mk("repo-comp3", "1.0.0", env="dev")
        self._mk("repo-comp3", "1.0.1", env="dev")
        page = self.repo.page(limit=1, component="repo-comp3", env="dev")
        self.assertEqual(len(page["items"]), 1)
        self.assertTrue(page["has_more"])
        second = self.repo.page(limit=1, cursor=page["next_cursor"],
                                component="repo-comp3", env="dev")
        self.assertNotEqual(second["items"][0]["id"], page["items"][0]["id"])

    def test_status_counts(self):
        self._mk("repo-comp4", "1.0.0")
        counts = self.repo.status_counts()
        self.assertGreaterEqual(counts.get("pending", 0), 1)
        self.assertTrue(set(counts) <= {"pending", "running", "success", "failed", "canceled"},
                        f"unknown status appeared: {list(counts)}")

    def test_update_rejects_unknown_field(self):
        rid = self._mk("repo-comp5", "1.0.0")
        with self.assertRaises(Exception):
            self.repo.update(rid, not_a_column=1)


class TestReleaseService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(ECHO, name="rel-echo")
        write_workflow(SLOW, name="rel-slow")
        write_component(comp_yml("rel-comp", "rel-echo", default="1.0.0"), name="rel-comp")
        write_component(comp_yml("rel-slow-comp", "rel-slow", default="0.1.0",
                                 envs=("dev",)), name="rel-slow-comp")
        write_component(comp_yml("rel-params", "rel-echo", default="1.0.0"), name="rel-params")
        # Default binding: both bind rel-echo (same name, different env) and the one marked
        # default is prod. This shape exercises "pipeline alone is ambiguous, pipeline+env is
        # unique".
        write_component(
            "\n".join([
                "name: rel-default",
                'default_version: "1.0.0"',
                "pipelines:",
                "  - name: rel-echo",
                "    env: staging",
                "    params: {deploy_target: staging}",
                "  - name: rel-echo",
                "    env: prod",
                "    default: true",
                "    params: {deploy_target: prod}",
            ]) + "\n",
            name="rel-default")

    def setUp(self):
        self.svc = ReleaseService(repos=repos())

    def tearDown(self):
        """Settle active runs, then clear the ledger.

        The product has **no** delete-release API (audit records can only be canceled); wiping
        the table here is only test fixture work so cases can be rerun -- not a business
        backdoor.
        """
        for rel in repos().releases.page(limit=200)["items"]:
            run_id = rel.get("run_id")
            if not run_id:
                continue
            run = repos().runs.get(run_id)
            if run and run["status"] in ("pending", "running"):
                try:
                    self.svc.cancel(rel["id"])
                except Exception:
                    pass
                try:
                    wait_until(
                        lambda rid=run_id: repos().runs.get(rid)["status"]
                        not in ("pending", "running"),
                        timeout=30, interval=0.2)
                except Exception:
                    pass
            try:
                repos().runs.delete(run_id)
            except Exception:
                pass
        with repos().pool.transaction() as conn:
            conn.execute("DELETE FROM releases")

    def _terminal(self, release_id: str, timeout: float = 40):
        def check():
            item = repos().releases.get(release_id)
            if not item:
                return None
            return item["status"] if item["status"] not in ("pending", "running") else None
        return wait_until(check, timeout=timeout, interval=0.2)

    def test_create_and_succeeds(self):
        rel = self.svc.create(component="rel-comp", version="1.0.0", env="staging")
        self.assertEqual(rel["component"], "rel-comp")
        self.assertEqual(rel["version"], "1.0.0")
        self.assertEqual(rel["env"], "staging")
        self.assertTrue(rel["run_id"])
        # Ledger fields must win, so params cannot rewrite the "release version"
        self.assertEqual(rel["params"]["version"], "1.0.0")
        self.assertEqual(rel["params"]["component"], "rel-comp")
        self.assertEqual(rel["params"]["env"], "staging")
        self.assertEqual(rel["params"]["deploy_target"], "staging")

        status = self._terminal(rel["id"])
        self.assertEqual(status, "success")
        detail = self.svc.detail(rel["id"])
        self.assertEqual(detail["status"], "success")
        self.assertTrue(detail["stages"])
        self.assertIsNotNone(detail["run"])
        self.assertGreaterEqual(detail["stage_done"], 1)

    def test_version_defaults_to_suggestion(self):
        rel = self.svc.create(component="rel-comp", env="staging")
        self.assertEqual(rel["version"], "1.0.0")  # the first release uses default_version
        self._terminal(rel["id"])
        self.assertEqual(self.svc.suggest_version("rel-comp", "staging"), "1.0.1")

    def test_duplicate_success_conflict(self):
        first = self.svc.create(component="rel-comp", version="1.0.0", env="staging")
        self._terminal(first["id"])
        with self.assertRaises(Conflict):
            self.svc.create(component="rel-comp", version="1.0.0", env="staging")
        # A version that failed can be released again (the guard only blocks "already
        # succeeded")
        self.svc.create(component="rel-comp", version="0.9.0", env="staging")

    def test_env_selects_pipeline(self):
        rel = self.svc.create(component="rel-comp", env="prod")
        self.assertEqual(rel["env"], "prod")
        self.assertEqual(rel["params"]["deploy_target"], "prod")

    def test_default_flag_selects_pipeline(self):
        """With no env / pipeline it takes the default: true binding, not the first in the
        list."""
        rel = self.svc.create(component="rel-default", version="1.0.0")
        self.assertEqual(rel["env"], "prod")
        self.assertEqual(rel["params"]["deploy_target"], "prod")

    def test_pipeline_and_env_disambiguate_same_workflow(self):
        """When the same workflow is bound twice, pipeline alone hits the first one; only with
        env is it exact."""
        only_pipeline = self.svc.create(component="rel-default", version="1.0.1",
                                        pipeline="rel-echo")
        self.assertEqual(only_pipeline["env"], "staging")
        both = self.svc.create(component="rel-default", version="1.0.2",
                               pipeline="rel-echo", env="prod")
        self.assertEqual(both["env"], "prod")

    def test_explicit_env_beats_default_flag(self):
        rel = self.svc.create(component="rel-default", version="1.0.3", env="staging")
        self.assertEqual(rel["env"], "staging")

    def test_unknown_component_and_env(self):
        with self.assertRaises(NotFound):
            self.svc.create(component="nope-comp", version="1.0.0")
        with self.assertRaises(BadRequest):
            self.svc.create(component="rel-comp", version="1.0.0", env="no-such-env")
        with self.assertRaises(BadRequest):
            self.svc.create(component="rel-comp", version="1.0.0", pipeline="no-such-pipe")

    def test_invalid_version(self):
        with self.assertRaises(BadRequest):
            self.svc.create(component="rel-comp", version="1.0.0 with space")

    def test_user_params_cannot_override_ledger(self):
        rel = self.svc.create(component="rel-params", version="3.2.1", env="staging",
                              params={"version": "9.9.9", "extra": "x"})
        self.assertEqual(rel["params"]["version"], "3.2.1")
        self.assertEqual(rel["params"]["extra"], "x")

    def test_component_meta_exposes_template_values_and_branch(self):
        """Component template values and the chosen branch travel as one namespaced param.

        Workflows opt in by referencing `component_meta.custom.<key>`; nothing is prefilled
        into the workflow's own vars.
        """
        import uuid
        from clearflight import templating
        from clearflight.services.component_templates import ComponentTemplateService
        from clearflight.services.components import ComponentService

        suffix = uuid.uuid4().hex[:6]
        tpl = ComponentTemplateService(repos=repos()).create(
            f"rel-meta-{suffix}",
            fields=[{"key": "jdk", "label": "JDK", "type": "text"}])
        name = f"rel-meta-{suffix}"
        comp = ComponentService(repos=repos()).create(
            name, template=tpl["name"], custom={"jdk": "jdk21"},
            pipelines=[{"name": "rel-echo", "env": "staging"}])
        self.assertEqual(comp["custom"], {"jdk": "jdk21"})

        rel = self.svc.create(component=name, version="1.0.0", env="staging",
                              branch="release/2026")
        self.assertEqual(rel["params"]["component_meta"], {
            "name": name, "branch": "release/2026", "custom": {"jdk": "jdk21"}})
        self.assertEqual(templating.render_value(
            "{{ component_meta.custom.jdk }}", rel["params"]), "jdk21")
        self.assertEqual(templating.render_value(
            "{{ component_meta.custom.nope | default('fallback') }}", rel["params"]),
            "fallback")

        # Component metadata wins over caller-supplied params, like the ledger fields do.
        again = self.svc.create(
            component=name, version="1.0.1", env="staging",
            params={"component_meta": {"name": "spoof", "custom": {"jdk": "jdk8"}}})
        self.assertEqual(again["params"]["component_meta"]["name"], name)
        self.assertEqual(again["params"]["component_meta"]["custom"], {"jdk": "jdk21"})
        self.assertEqual(again["params"]["component_meta"]["branch"], "")

    def test_cancel_running_release(self):
        rel = self.svc.create(component="rel-slow-comp", version="0.1.0", env="dev")
        wait_until(lambda: repos().runs.get(rel["run_id"])["status"] == "running",
                   timeout=20, interval=0.1)
        canceled = self.svc.cancel(rel["id"], actor="tester")
        self.assertIn(canceled["status"], ("canceled", "running"))
        self.assertEqual(self._terminal(rel["id"], timeout=30), "canceled")

    def test_release_stats_without_delete(self):
        """The ledger is read-only: there is no service.delete, and stats still read fine."""
        rel = self.svc.create(component="rel-comp", version="1.0.0", env="staging")
        self._terminal(rel["id"])
        stats = self.svc.stats()
        self.assertGreaterEqual(stats["total"], 1)
        self.assertIn("components", stats)
        # Release records must persist: this is an audit ledger, not a cleanable run artifact
        self.assertIsNotNone(repos().releases.get(rel["id"]))
        self.assertFalse(hasattr(self.svc, "delete"), "the release ledger should offer no delete")

    def test_run_cleaned_release_still_listed(self):
        """After the run is cleaned up the ledger entry remains (FK ON DELETE SET NULL)."""
        rel = self.svc.create(component="rel-comp", version="1.0.0", env="staging")
        run_id = rel["run_id"]
        self._terminal(rel["id"])
        RunService(repos=repos()).delete(run_id, actor="tester")
        item = repos().releases.get(rel["id"])
        self.assertIsNotNone(item)
        self.assertIsNone(item["run_id"])
        self.assertEqual(item["status"], "success",
                         "with the run gone it should fall back to the snapshot status")
        with self.assertRaises(Conflict):
            self.svc.cancel(rel["id"])


class TestReleaseSearch(unittest.TestCase):
    """The ledger's search box: the four things a reader remembers about a release.

    Rows are inserted straight into the repository -- this is about the query, and starting a
    real run for each of them would make the case slower without testing anything more.
    """

    @classmethod
    def setUpClass(cls):
        # releases.run_id is a real foreign key; a pending run row is enough to hang a row on,
        # and it never executes.
        repos().runs.create("runsearch001", "deploy-web", "", {}, "local")
        repos().runs.create("runsearch002", "deploy-api", "", {}, "local")
        repo = repos().releases
        repo.create("search000001", "web-store", "2.3.4", "prod", "deploy-web", "",
                    "runsearch001", {})
        repo.create("search000002", "rate_100", "9.9.9", "prod", "deploy-api", "",
                    "runsearch002", {})
        cls.svc = ReleaseService(repos=repos())

    def ids(self, q):
        return [r["id"] for r in self.svc.list(limit=50, q=q)["items"]]

    def test_matches_the_version_the_component_the_pipeline_and_the_id(self):
        self.assertEqual(self.ids("2.3.4"), ["search000001"], "version")
        self.assertEqual(self.ids("web-sto"), ["search000001"], "component")
        self.assertEqual(self.ids("deploy-web"), ["search000001"], "pipeline")
        self.assertEqual(self.ids("search000001"), ["search000001"], "id")

    def test_case_does_not_matter(self):
        self.assertEqual(self.ids("WEB-STORE"), ["search000001"])

    def test_an_empty_search_is_every_row(self):
        self.assertEqual(len(self.ids("")), 2)
        self.assertEqual(len(self.ids("   ")), 2)

    def test_nothing_matches_returns_nothing(self):
        self.assertEqual(self.ids("no-such-release"), [])

    def test_wildcards_in_the_term_are_literal(self):
        """`_` is "any one character" in SQL: without escaping, `rate_1_0` would find `rate_100`
        and a lone `%` would answer with the whole ledger -- a search box that says "everything"
        reads as broken."""
        self.assertEqual(self.ids("rate_100"), ["search000002"], "the literal name")
        self.assertEqual(self.ids("rate_1_0"), [], "the underscore must not act as a wildcard")
        self.assertEqual(self.ids("%"), [], "a percent sign must not act as a wildcard")

    def test_search_narrows_the_page_without_losing_the_filters(self):
        """`q` is an AND with the other filters, not a replacement: a component select plus a
        search must mean both."""
        page = self.svc.list(limit=50, component="rate_100", q="9.9.9")
        self.assertEqual([r["id"] for r in page["items"]], ["search000002"])
        page = self.svc.list(limit=50, component="rate_100", q="2.3.4")
        self.assertEqual(page["items"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
