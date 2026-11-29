"""2.9.3 review 🟡7: every execution path needs the same output bound.

The single-line fix landed only in `clearflight_python_script`. The generic executor and custom
modules had the same hole:

    limit = 1 048 576, input = 2 000 000 chars without a newline
    python_script:  captured=1048576   ok
    generic_stream: captured=2000000   <- `iter(pipe.readline, "")` reads the line first

`_run_module_file()` was worse: `subprocess.run(capture_output=True)` has no limit at all, and it
checked `cancel` only before the start, so a cancelled run kept the module alive until it ended.

Both now go through `_pump()`, the bounded reader.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _harness import SETTINGS  # noqa: E402

from clearflight.backend_local import ExecContext, _run_module_file, _stream  # noqa: E402

LIMIT = 1_048_576


class TestOutputBounds(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="af-out-ws-"))
        self._saved = SETTINGS.max_output_bytes
        SETTINGS.max_output_bytes = LIMIT
        self.lines = []

    def tearDown(self):
        SETTINGS.max_output_bytes = self._saved

    def _ctx(self, **over):
        ctx = ExecContext(run_id="r", workspace=str(self.ws),
                          on_line=lambda stream, line: self.lines.append((stream, line)),
                          **over)
        return ctx

    # ------------------------------------------------------------ generic stream

    def test_generic_stream_caps_a_single_huge_line(self):
        rc, out, err = _stream(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2_000_000)"],
            self._ctx(), cwd=str(self.ws))
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(out), LIMIT, f"captured {len(out)} chars")
        self.assertGreater(len(out), LIMIT // 2, "the cap must not throw the output away entirely")

    def test_generic_stream_does_not_forward_the_whole_line_to_the_log(self):
        _stream([sys.executable, "-c", "import sys; sys.stdout.write('x' * 2_000_000)"],
                self._ctx(), cwd=str(self.ws))
        biggest = max((len(line) for stream, line in self.lines if stream == "stdout"), default=0)
        self.assertLessEqual(biggest, LIMIT)
        self.assertTrue(any("truncated" in line for _s, line in self.lines),
                        "a truncated stream must say so in the log")

    def test_normal_output_is_untouched(self):
        rc, out, _err = _stream([sys.executable, "-c", "print('hello'); print('world')"],
                                self._ctx(), cwd=str(self.ws))
        self.assertEqual(rc, 0)
        self.assertEqual(out, "hello\nworld\n")

    # ------------------------------------------------------------ custom module

    def test_custom_module_output_is_capped(self):
        module = Path(tempfile.mkdtemp(prefix="af-out-mod-")) / "noisy.py"
        module.write_text("print('x' * 2_000_000)\n", encoding="utf-8")
        res = _run_module_file(str(module), {}, self._ctx())
        self.assertLessEqual(len(res.stdout), LIMIT, f"captured {len(res.stdout)} chars")

    def test_custom_module_cancel_during_the_run(self):
        """Cancel used to be checked only before the start: the module ran to completion."""
        module = Path(tempfile.mkdtemp(prefix="af-out-mod-")) / "slow.py"
        module.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        cancel = threading.Event()
        ctx = self._ctx(cancel=cancel, timeout=120)
        threading.Timer(0.5, cancel.set).start()
        started = time.time()
        res = _run_module_file(str(module), {}, ctx)
        elapsed = time.time() - started
        self.assertTrue(res.failed)
        self.assertIn("cancel", str(res.msg).lower())
        self.assertLess(elapsed, 20, f"took {elapsed:.1f}s -- the module was not killed")


if __name__ == "__main__":
    unittest.main()
