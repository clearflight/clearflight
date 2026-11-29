"""Runtime workflow snapshot: pin down "which yml this run actually executed" inside the
run directory.

## Why it is needed

The engine holds the parsed Workflow object in memory, so "editing the yml does not affect a
running run" holds only **by accident**: as soon as you rerun, inspect the input spec of a
manual approval gate, or read a step's input definitions, you have to go back to disk -- and
what you read then is "now", not "then".

The snapshot solves this once and for all: when a run is submitted, the raw yml is copied to
`run_dir/workflow.yml`, and every later "look back at this run's definition" reads that copy,
with no further relation to the source directory.

## Snapshot boundaries (what it explicitly does not do)

It only snapshots **the workflow yml text itself**. Referenced files such as playbook /
template / src are not copied -- they are the workflow's "dependency assets", often large and
frequently binary, so the cost of copying is out of proportion to the benefit; for true
reproducibility the right answer is pinning a git rev in the workflow repository itself,
which this feature already supports, rather than piling a copy into the run directory. That
is why the rev is recorded alongside: yml content + rev is already enough to answer "which
version of what content did this run execute".
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional

from ..core.config import Settings
from ..core.logging import get_logger
from ..schema import Workflow, load_workflow_dict

_log = get_logger("clearflight.snapshot")

SNAPSHOT_NAME = "workflow.yml"


def snapshot_path(settings: Settings, run_id: str) -> Path:
    return Path(settings.run_dir(run_id)) / SNAPSHOT_NAME


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_snapshot(settings: Settings, run_id: str, text: str) -> str:
    """Write the raw yml to run_dir/workflow.yml and return its sha256 ('' for empty
    text)."""
    if not text:
        return ""
    target = snapshot_path(settings, run_id)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".yml.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
        return sha256_text(text)
    except OSError as exc:
        # The snapshot is an enhancement, not the main flow: on a write failure degrade to
        # "no snapshot", and never let it take down the submission
        _log.warning("Failed to write the workflow snapshot for run %s: %s", run_id, exc)
        return ""


def read_snapshot(settings: Settings, run_id: str) -> Optional[str]:
    try:
        return snapshot_path(settings, run_id).read_text(encoding="utf-8")
    except OSError:
        return None


def load_snapshot(settings: Settings, run_id: str,
                  source_path: str = "") -> Optional[Workflow]:
    """Rebuild the Workflow object from the snapshot; return None when there is no snapshot
    or it cannot be parsed.

    `source_path` is the path of the **original file**, not the snapshot path -- the engine
    resolves relative references such as playbooks via `Path(wf.path).parent`, and pointing
    that at run_dir would make all of them miss.
    """
    text = read_snapshot(settings, run_id)
    if not text:
        return None
    import yaml

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        _log.warning("Failed to parse the workflow snapshot for run %s: %s", run_id, exc)
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return load_workflow_dict(raw, source_path=source_path)
    except Exception as exc:
        _log.warning("Invalid workflow snapshot for run %s: %s", run_id, exc)
        return None
