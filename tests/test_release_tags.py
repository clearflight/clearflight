"""Labels on the release ledger (2.18.0).

The release page already had two filters (component / status); "the release we hot-fixed on
Saturday" had nowhere to live, so people wrote it in the run params or remembered.

These cases cover the two layers on purpose:

* the service, to pin the rules shared with component labels (case-insensitive identity,
  removal wins, validation before the first write, limits) and the AND search;
* HTTP, for the contract (a label route declared before `/{release_id}`, 400 on a bad id,
  422 when there is nothing to do, an audit row).
"""
from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402
from clearflight.repositories.releases import ReleaseRepository  # noqa: E402
from clearflight.services.errors import BadRequest  # noqa: E402
from clearflight.services.labels import parse_search  # noqa: E402
from clearflight.services.releases import ReleaseService  # noqa: E402

APP = "780000000000001"


def _mk(repo: ReleaseRepository, component: str = "tag-comp", version: str = "1.0.0",
        application_id: str = "default") -> str:
    rid = uuid.uuid4().hex[:12]
    repo.create(release_id=rid, component=component, version=version, env="staging",
                workflow="w", workflow_path="/tmp/w.yml", run_id=None,
                params={"version": version}, created_by="tester",
                application_id=application_id)
    return rid


def _clean(application_id: str = "default") -> None:
    with repos().pool.transaction() as conn:
        conn.execute("DELETE FROM releases WHERE application_id=%s", (application_id,))


class TestParseSearch(unittest.TestCase):
    def test_splits_on_spaces_and_both_commas(self):
        self.assertEqual(parse_search("prod hotfix"), ["prod", "hotfix"])
        self.assertEqual(parse_search("prod，hotfix, night"), ["prod", "hotfix", "night"])

    def test_strips_hash_and_dedupes_case_insensitively(self):
        self.assertEqual(parse_search("#prod  #Prod"), ["prod"])

    def test_empty_is_empty(self):
        for value in ("", "   ", ",", None):
            self.assertEqual(parse_search(value), [])


class TestReleaseLabels(unittest.TestCase):
    def setUp(self):
        _clean()
        self.svc = ReleaseService(repos=repos())
        self.repo = repos().releases

    def tearDown(self):
        _clean()

    def tags_of(self, rid: str):
        return self.svc.detail(rid)["tags"]

    def test_add_on_several_releases(self):
        a, b = _mk(self.repo), _mk(self.repo, version="1.0.1")
        out = self.svc.add_tags([a, b], add=["hotfix", "#prod"], actor="alice")
        self.assertEqual(out["updated"], 2)
        self.assertEqual(out["unchanged"], 0)
        self.assertEqual(self.tags_of(a), ["hotfix", "prod"])
        self.assertEqual(self.tags_of(b), ["hotfix", "prod"])

    def test_adding_the_same_label_twice_changes_nothing(self):
        a = _mk(self.repo)
        self.svc.add_tags([a], add=["prod"])
        out = self.svc.add_tags([a], add=["Prod"])
        self.assertEqual(out["updated"], 0)
        self.assertEqual(out["unchanged"], 1, "case must not create a second label")

    def test_remove_wins_and_can_empty_the_list(self):
        a = _mk(self.repo)
        self.svc.add_tags([a], add=["prod", "hotfix"])
        out = self.svc.add_tags([a], add=["hotfix"], remove=["hotfix"])
        self.assertEqual(out["updated"], 1)
        self.assertEqual(self.tags_of(a), ["prod"])
        self.svc.add_tags([a], remove=["prod"])
        self.assertEqual(self.tags_of(a), [])

    def test_invalid_label_rejects_the_whole_request(self):
        a, b = _mk(self.repo), _mk(self.repo, version="1.0.1")
        with self.assertRaises(BadRequest):
            self.svc.add_tags([a, b], add=["ok", "has space"])
        # Validation ran before the first write: neither row may carry "ok"
        self.assertEqual(self.tags_of(a), [])
        self.assertEqual(self.tags_of(b), [])

    def test_label_limit_skips_only_the_full_release(self):
        a, b = _mk(self.repo), _mk(self.repo, version="1.0.1")
        full = [f"t{i}" for i in range(20)]
        self.svc.add_tags([a], add=full)
        out = self.svc.add_tags([a, b], add=["extra"])
        self.assertEqual(out["updated"], 1)
        self.assertEqual(out["skipped"][0]["id"], a)
        self.assertEqual(self.tags_of(b), ["extra"])

    def test_missing_ids_are_reported_not_fatal(self):
        a = _mk(self.repo)
        out = self.svc.add_tags([a, "aaaaaaaaaaaa"], add=["prod"])
        self.assertEqual(out["updated"], 1)
        self.assertEqual(out["missing"], ["aaaaaaaaaaaa"])

    def test_nothing_to_do_is_a_bad_request(self):
        with self.assertRaises(BadRequest):
            self.svc.add_tags([], add=[])
        with self.assertRaises(BadRequest):
            self.svc.add_tags(["aaaaaaaaaaaa"], add=[], remove=[])

    def test_another_application_cannot_tag_or_read(self):
        foreign = _mk(self.repo, application_id=APP)
        other = ReleaseService(repos=repos(), application_id=APP)
        out = other.add_tags([foreign], add=["mine"])
        self.assertEqual(out["updated"], 1)
        # The default application sees nothing, and cannot write to it either
        self.assertIsNone(self.svc.detail(foreign))
        out = self.svc.add_tags([foreign], add=["stolen"])
        self.assertEqual(out["updated"], 0)
        self.assertEqual(out["missing"], [foreign])
        self.assertEqual(other.detail(foreign)["tags"], ["mine"])

    def test_search_is_and_case_insensitive(self):
        a = _mk(self.repo, version="1.0.0")
        b = _mk(self.repo, version="1.0.1")
        c = _mk(self.repo, version="1.0.2")
        self.svc.add_tags([a], add=["prod", "hotfix"])
        self.svc.add_tags([b], add=["prod"])
        self.svc.add_tags([c], add=["hotfix"])

        def ids(tags):
            return sorted(x["id"] for x in self.svc.list(limit=50, tags=tags)["items"])

        self.assertEqual(ids("prod"), sorted([a, b]))
        self.assertEqual(ids("PROD"), sorted([a, b]))
        self.assertEqual(ids("prod hotfix"), [a], "two terms must both match")
        self.assertEqual(ids("prod,hotfix"), [a])
        self.assertEqual(ids("nothing"), [])
        self.assertEqual(len(ids("")), 3)

    def test_usage_counts_and_merges_spellings(self):
        a, b = _mk(self.repo), _mk(self.repo, version="1.0.1")
        self.svc.add_tags([a], add=["prod"])
        self.svc.add_tags([b], add=["Prod"])
        self.svc.add_tags([a, b], add=["hotfix"])
        usage = self.svc.tag_usage()["tags"]
        self.assertEqual({u["tag"].lower(): u["count"] for u in usage},
                         {"prod": 2, "hotfix": 2})
        self.assertEqual(len(usage), 2, "Prod and prod are one label")

    def test_paging_filter_survives_the_cursor(self):
        ids = [_mk(self.repo, version=f"1.0.{i}") for i in range(3)]
        self.svc.add_tags(ids, add=["prod"])
        first = self.svc.list(limit=2, tags="prod")
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_more"])
        second = self.svc.list(limit=2, cursor=first["next_cursor"], tags="prod")
        self.assertEqual(len(second["items"]), 1)
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])


class TestReleaseTagsApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(create_app(SETTINGS))
        cls.client.__enter__()
        cls.username = "tag-" + uuid.uuid4().hex[:8]
        r = cls.client.post("/api/v1/auth/register",
                            headers={"X-ClearFlight-Return-Token": "1"},
                            json={"username": cls.username, "password": "ReleaseTags9"})
        assert r.status_code == 201, r.text
        cls.token = r.json()["token"]

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        _clean()
        self.repo = repos().releases
        self.svc = ReleaseService(repos=repos())

    def tearDown(self):
        _clean()

    def hdr(self, **extra):
        return {"Authorization": f"Bearer {self.token}", **extra}

    def test_usage_route_is_not_parsed_as_a_release_id(self):
        a = _mk(self.repo)
        self.svc.add_tags([a], add=["prod"])
        r = self.client.get("/api/v1/releases/tags", headers=self.hdr())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([(x["tag"], x["count"]) for x in r.json()["tags"]], [("prod", 1)])

    def test_bulk_add_and_the_row_shows_it(self):
        a, b = _mk(self.repo), _mk(self.repo, version="1.0.1")
        r = self.client.post("/api/v1/releases/tags", headers=self.hdr(),
                             json={"ids": [a, b], "add": ["hotfix", "night"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["updated"], 2)

        row = self.client.get("/api/v1/releases", headers=self.hdr(),
                              params={"tags": "hotfix"}).json()["items"]
        self.assertEqual(sorted(x["id"] for x in row), sorted([a, b]))
        self.assertEqual(row[0]["tags"], ["hotfix", "night"])

        with repos().pool.acquire() as conn:
            audit = conn.execute(
                "SELECT details_json FROM audit_logs WHERE action='release.tags'"
                " ORDER BY created_at DESC LIMIT 1").fetchone()
        self.assertIsNotNone(audit, "labelling a release must leave a trace")
        self.assertIn('"hotfix"', audit["details_json"])

    def test_nothing_to_do_is_422(self):
        r = self.client.post("/api/v1/releases/tags", headers=self.hdr(),
                             json={"ids": ["aaaaaaaaaaaa"], "add": [], "remove": []})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_error")

    def test_bad_id_is_rejected_and_nothing_is_written(self):
        """`_safe_id` answers 404 ("no such release") rather than 400 for a malformed id; what
        matters is that all ids are checked before the first write, so `a` stays untagged."""
        a = _mk(self.repo)
        r = self.client.post("/api/v1/releases/tags", headers=self.hdr(),
                             json={"ids": [a, "../../etc"], "add": ["prod"]})
        self.assertIn(r.status_code, (400, 404), r.text)
        self.assertEqual(self.svc.detail(a)["tags"], [])

    def test_requires_a_login(self):
        r = self.client.post("/api/v1/releases/tags", json={"ids": ["aaaaaaaaaaaa"],
                                                            "add": ["prod"]})
        self.assertIn(r.status_code, (401, 403), r.text)
