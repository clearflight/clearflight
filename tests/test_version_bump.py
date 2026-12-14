"""clearflight_version_bump module tests: bump strategies, prefix handling, validation, docs.

Runs the real module through the local execution backend (args on stdin, one JSON object on
stdout), so the argument spec and the failure protocol are exercised, not just the arithmetic.
"""
from __future__ import annotations

import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _harness import MODULE_DIR, SETTINGS  # noqa: E402

REAL = ROOT / "modules" / "clearflight_version_bump.py"


def _ctx():
    from clearflight.backend_local import ExecContext
    ws = SETTINGS.data_dir.parent / "test_version_bump_ws"
    ws.mkdir(parents=True, exist_ok=True)
    return ExecContext(run_id="test-version-bump", workspace=str(ws), timeout=60)


def _install():
    shutil.copyfile(REAL, MODULE_DIR / "clearflight_version_bump.py")
    from clearflight import modules
    modules.service(refresh=True)


class TestVersionBump(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install()

    def _run(self, **args):
        from clearflight import backend_local
        return backend_local.execute("clearflight_version_bump", args, _ctx())

    def _ok(self, **args):
        res = self._run(**args)
        self.assertFalse(res.failed, res.msg)
        self.assertEqual(res.rc, 0)
        self.assertFalse(res.changed)
        return res.data

    def test_patch_is_the_default(self):
        data = self._ok(version="1.4.2")
        self.assertEqual(data["current_version"], "1.4.2")
        self.assertEqual(data["next_version"], "1.4.3")
        self.assertEqual(data["part"], "patch")

    def test_minor_zeroes_the_patch(self):
        data = self._ok(version="1.4.2", part="minor")
        self.assertEqual(data["next_version"], "1.5.0")
        self.assertEqual(data["part"], "minor")

    def test_major_zeroes_minor_and_patch(self):
        data = self._ok(version="1.4.2", part="major")
        self.assertEqual(data["next_version"], "2.0.0")
        self.assertEqual(data["part"], "major")

    def test_v_prefix_is_carried_over(self):
        self.assertEqual(self._ok(version="v1.4.2")["next_version"], "v1.4.3")
        self.assertEqual(self._ok(version="V1.4.2", part="major")["next_version"], "v2.0.0")

    def test_explicit_prefix_overrides_the_inferred_one(self):
        data = self._ok(version="v1.4.2", part="minor", prefix="release-")
        self.assertEqual(data["next_version"], "release-1.5.0")
        data = self._ok(version="v1.4.2", prefix="v")
        self.assertEqual(data["next_version"], "v1.4.3")

    def test_no_prefix_stays_without_one(self):
        self.assertEqual(self._ok(version="1.4.2")["next_version"], "1.4.3")

    def test_prerelease_and_build_metadata_are_dropped(self):
        data = self._ok(version="1.4.2-rc.1+build.7", part="patch")
        self.assertEqual(data["current_version"], "1.4.2")
        self.assertEqual(data["next_version"], "1.4.3")

    def test_leading_zeroes_are_normalized(self):
        data = self._ok(version="v01.02.03", part="minor")
        self.assertEqual(data["current_version"], "1.2.3")
        self.assertEqual(data["next_version"], "v1.3.0")

    def test_invalid_version_fails_with_a_readable_message(self):
        res = self._run(version="1.4")
        self.assertTrue(res.failed)
        self.assertIn("Cannot parse version", res.msg or "")

    def test_missing_version_fails(self):
        res = self._run()
        self.assertTrue(res.failed)
        self.assertIn("version", res.msg or "")

    def test_unknown_part_fails(self):
        res = self._run(version="1.4.2", part="micro")
        self.assertTrue(res.failed)
        self.assertIn("part must be one of", res.msg or "")

    def test_metadata_is_discoverable(self):
        from clearflight import modules
        modules.service(refresh=True)
        info = modules.find("clearflight_version_bump")
        self.assertIsNotNone(info)
        self.assertEqual(info.name, "clearflight_version_bump")
        self.assertTrue(info.syntax_ok)
        self.assertTrue(info.has_docs)
        self.assertIn("semantic version", info.short_description)


if __name__ == "__main__":
    unittest.main(verbosity=2)
