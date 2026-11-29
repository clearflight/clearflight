"""Child process used by `test_scheduling.py` to simulate `kill -9`.

It submits one workflow, writes the run id to the output file, and then does nothing: the point
is to be killed *while a step is running*, so the parent can check that a restarted instance
picks the run up from the row state instead of starting over (or leaving it `running` for good).

Everything is file-based on purpose -- the parent must never block on a pipe reading from a
process it is about to kill.

Not collected as a test (`unittest discover` only matches `test*.py`).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clearflight.core.config import reload_settings      # noqa: E402
from clearflight.engine import Engine                     # noqa: E402
from clearflight.repositories import bootstrap            # noqa: E402
from clearflight.schema import load_workflow_file         # noqa: E402


def main() -> None:
    workflow_path, out_path = sys.argv[1], sys.argv[2]
    settings = reload_settings()
    settings.ensure_dirs()
    engine = Engine(settings=settings, repos=bootstrap(settings))
    run_id = engine.submit(load_workflow_file(workflow_path))
    Path(out_path).write_text(run_id, encoding="utf-8")
    # Wait to be killed. Long enough that the parent's kill lands mid-step.
    time.sleep(300)


if __name__ == "__main__":
    main()
