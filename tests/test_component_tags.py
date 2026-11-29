"""Component labels (`tags:`) written in bulk from the list view.

Why this has its own file: labels are classification metadata with no git equivalent, so the
bulk action is the only way to write them. These cases pin the four things that make the batch
button safe to press:

* every label lands on the row (the only store since 3.1.0),
* adding a label that is already there writes nothing (no revision bump, no "changed" toast),
* an invalid label rejects the **whole** request before any component is touched,
* a missing / concurrently edited component is reported, not silently dropped.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS, repos, write_workflow  # noqa: E402

from clearflight.services.components import ComponentService  # noqa: E402
from clearflight.services.errors import BadRequest, NotFound  # noqa: E402

WF = """
name: tag-wf
stages:
  - name: build
    steps:
      - {name: x, module: shell, args: {cmd: "echo x"}}
"""


def _svc(app_id: str = "default") -> ComponentService:
    return ComponentService(SETTINGS, repos(), application_id=app_id)


class TestBulkComponentTags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        write_workflow(WF, name="tag-wf")

    def _create(self, name: str):
        return _svc().create(name, display=name, pipelines=[{"name": "tag-wf"}])

    # ------------------------------------------------------------ happy path

    def test_labels_reach_the_row(self):
        self._create("tag-a")
        self._create("tag-b")

        got = _svc().add_tags(["tag-a", "tag-b"], add=["prod", "core"])

        self.assertEqual(got["updated"], 2, got)
        self.assertEqual(got["unchanged"], 0)
        self.assertEqual(sorted(got["names"]), ["tag-a", "tag-b"])
        for name in ("tag-a", "tag-b"):
            self.assertEqual(sorted(_svc().get(name)["tags"]), sorted(["prod", "core"]))

    def test_ids_are_normalised(self):
        """`#prod` and `# Prod` are the same label; the spelling of the first one wins."""
        self._create("tag-ids")
        got = _svc().add_tags(["tag-ids"], add=["#prod", "prod", "Prod"])
        self.assertEqual(got["tags"], ["prod"], "a duplicate tag keeps only the first")
        self.assertEqual(_svc().get("tag-ids")["tags"], ["prod"])

    def test_metadata_edit_keeps_labels(self):
        """A metadata update must not drop the labels stored on the row."""
        self._create("tag-mirror")
        svc = _svc()
        svc.add_tags(["tag-mirror"], add=["prod"])
        item = svc.update("tag-mirror", display="edited name")
        self.assertEqual(item["display"], "edited name")
        self.assertEqual(_svc().get("tag-mirror")["tags"], ["prod"])

    def test_remove_one_label(self):
        self._create("tag-remove")
        svc = _svc()
        svc.add_tags(["tag-remove"], add=["prod", "web"])
        got = svc.add_tags(["tag-remove"], remove=["web"])
        self.assertEqual(got["updated"], 1, got)
        self.assertEqual(_svc().get("tag-remove")["tags"], ["prod"])

    def test_remove_wins_over_add_in_one_request(self):
        self._create("tag-conflict")
        got = _svc().add_tags(["tag-conflict"], add=["web"], remove=["web"])
        self.assertEqual(got["updated"], 0, "the same tag added and removed: the removal wins")
        self.assertEqual(_svc().get("tag-conflict")["tags"], [])

    # ------------------------------------------------------------ no-ops

    def test_same_label_twice_writes_nothing(self):
        self._create("tag-idem")
        svc = _svc()
        first = svc.add_tags(["tag-idem"], add=["prod"])
        self.assertEqual(first["updated"], 1)
        stamp = svc.get("tag-idem")["mtime_ns"]

        second = svc.add_tags(["tag-idem"], add=["prod"])
        self.assertEqual(second["updated"], 0)
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(svc.get("tag-idem")["mtime_ns"], stamp,
                         "no change means no revision bump, or the page assumes someone edited it")

    # ------------------------------------------------------------ rejected

    def test_label_with_space_is_rejected(self):
        self._create("tag-bad")
        with self.assertRaises(BadRequest):
            _svc().add_tags(["tag-bad"], add=["core api"])

    def test_label_too_long_is_rejected(self):
        self._create("tag-long")
        with self.assertRaises(BadRequest):
            _svc().add_tags(["tag-long"], add=["x" * 33])

    def test_empty_request_is_rejected(self):
        self._create("tag-empty")
        with self.assertRaises(BadRequest):
            _svc().add_tags(["tag-empty"], add=[], remove=[])

    def test_bad_label_touches_nothing(self):
        """Validation runs first: the good label must not land while the bad one is refused."""
        self._create("tag-atomic-a")
        self._create("tag-atomic-b")
        with self.assertRaises(BadRequest):
            _svc().add_tags(["tag-atomic-a", "tag-atomic-b"], add=["ok", "not ok"])
        self.assertEqual(_svc().get("tag-atomic-a")["tags"], [])
        self.assertEqual(_svc().get("tag-atomic-b")["tags"], [])

    def test_limit_is_enforced(self):
        self._create("tag-full")
        _svc().add_tags(["tag-full"], add=[f"t{i}" for i in range(20)])
        got = _svc().add_tags(["tag-full"], add=["one-more"])
        self.assertEqual(got["updated"], 0)
        self.assertEqual(got["skipped"][0]["name"], "tag-full")
        self.assertIn("20", got["skipped"][0]["reason"])
        self.assertEqual(len(_svc().get("tag-full")["tags"]), 20)

    # ------------------------------------------------------------ selection edges

    def test_missing_components_are_reported(self):
        self._create("tag-partial")
        got = _svc().add_tags(["tag-partial", "nope-nope"], add=["prod"])
        self.assertEqual(got["updated"], 1)
        self.assertEqual(got["missing"], ["nope-nope"])

    def test_all_missing_is_a_404(self):
        with self.assertRaises(NotFound):
            _svc().add_tags(["nope-one", "nope-two"], add=["prod"])

    def test_duplicate_names_in_selection_are_counted_once(self):
        self._create("tag-dup")
        got = _svc().add_tags(["tag-dup", "tag-dup"], add=["prod"])
        self.assertEqual(got["updated"], 1, got)
        self.assertEqual(got["names"], ["tag-dup"])

    def test_labels_belong_to_one_application(self):
        self._create("tag-mine")
        other = _svc("tag-tenant")
        with self.assertRaises(NotFound):
            other.add_tags(["tag-mine"], add=["prod"])
        self.assertEqual(_svc().get("tag-mine")["tags"], [])


if __name__ == "__main__":
    unittest.main()
