"""clearflight.core.hostenv: the platform questions asked once, so no caller raises AttributeError.

Windows is a supported trial platform (start.bat / install.bat), not a second-class one: the
service must start, serve, and run simple shell steps there. These tests pin the three answers
that used to depend on `os.geteuid` / `shutil.chown` existing, which they do not on Windows.
"""
from __future__ import annotations

import os
import unittest

from clearflight.core import hostenv


class TestHostEnv(unittest.TestCase):

    def test_geteuid_is_an_integer_on_every_platform(self):
        self.assertIsInstance(hostenv.geteuid(), int)

    def test_is_root_agrees_with_geteuid(self):
        self.assertEqual(hostenv.geteuid() == 0, hostenv.is_root())

    def test_can_demote_requires_posix_and_root(self):
        # Not "root OR posix": dropping privileges needs both a uid to switch to and the
        # privilege to do it.
        self.assertEqual(hostenv.IS_POSIX and hostenv.is_root(), hostenv.can_demote())

    def test_chown_to_the_current_owner_is_a_no_op(self):
        if hostenv.IS_WINDOWS:
            self.skipTest("no ownership to compare on Windows")
        import pwd
        import tempfile
        from pathlib import Path

        me = pwd.getpwuid(os.geteuid()).pw_name
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f"
            path.write_text("x", encoding="utf-8")
            before = path.stat().st_uid
            hostenv.chown(path, user=me)
            self.assertEqual(before, path.stat().st_uid)

    def test_chown_of_an_unknown_user_raises_lookup_error(self):
        if hostenv.IS_WINDOWS:
            self.skipTest("Windows has no account database to look up")
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f"
            path.write_text("x", encoding="utf-8")
            with self.assertRaises(LookupError):
                hostenv.chown(path, user="no-such-user-clearflight-test")

    def test_chown_does_not_raise_when_the_platform_has_no_chown(self):
        # The real Windows behaviour: silently nothing, rather than AttributeError at the call
        # site inside Engine._chown.
        from unittest import mock

        with mock.patch.object(hostenv, "IS_WINDOWS", True):
            with mock.patch.object(hostenv, "shutil", create=True) as shutil_mod:
                hostenv.chown("/nonexistent/path", user="nobody")
                shutil_mod.chown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
