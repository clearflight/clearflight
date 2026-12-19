"""Migration registry.

`m0001_initial` is **frozen**: it is the layout every 2.15.x database was built from, and its
checksum is what tells an operator "this database was built by different code" instead of
letting the first INSERT fail with a missing column.

Since 2.15.2 the service runs against databases in the wild (deployed instances holding runs,
releases and audit rows), so a schema change can no longer mean "edit the baseline and rebuild":
that would throw those rows away. The rule is now:

* new columns / indexes that keep existing rows -> a **new additively-written migration**
  (`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`), registered below, never an edit to `m0001`;
* a change that cannot be expressed additively (renaming, retyping, dropping) is still a
  rebuild, and must say so in `docs/UPGRADE.md`.

A fresh database runs every migration in order, so `m0002` must remain idempotent even though
`m0001` already knows nothing about it.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, List

from ..core.config import Settings

from . import (m0001_initial, m0002_attempt_clock, m0003_artifact_label, m0004_release_tags,
               m0005_component_templates, m0006_ledger_templates, m0007_user_credentials,
               m0008_bootstrap_gate, m0009_component_build_file, m0010_scm_credential_rename,
               m0011_waiting_status, m0012_app_runner_uid, m0013_run_workflow_yaml,
               m0014_run_logs)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..core.db import Connection


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    upgrade: Callable[["Connection", Settings], None]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


MIGRATIONS: List[Migration] = [
    Migration(m0001_initial.VERSION, m0001_initial.NAME,
              _sha(m0001_initial.CHECKSUM_SOURCE), m0001_initial.upgrade),
    Migration(m0002_attempt_clock.VERSION, m0002_attempt_clock.NAME,
              _sha(m0002_attempt_clock.CHECKSUM_SOURCE), m0002_attempt_clock.upgrade),
    Migration(m0003_artifact_label.VERSION, m0003_artifact_label.NAME,
              _sha(m0003_artifact_label.CHECKSUM_SOURCE), m0003_artifact_label.upgrade),
    Migration(m0004_release_tags.VERSION, m0004_release_tags.NAME,
              _sha(m0004_release_tags.CHECKSUM_SOURCE), m0004_release_tags.upgrade),
    Migration(m0005_component_templates.VERSION, m0005_component_templates.NAME,
              _sha(m0005_component_templates.CHECKSUM_SOURCE),
              m0005_component_templates.upgrade),
    Migration(m0006_ledger_templates.VERSION, m0006_ledger_templates.NAME,
              _sha(m0006_ledger_templates.CHECKSUM_SOURCE), m0006_ledger_templates.upgrade),
    Migration(m0007_user_credentials.VERSION, m0007_user_credentials.NAME,
              _sha(m0007_user_credentials.CHECKSUM_SOURCE), m0007_user_credentials.upgrade),
    Migration(m0008_bootstrap_gate.VERSION, m0008_bootstrap_gate.NAME,
              _sha(m0008_bootstrap_gate.CHECKSUM_SOURCE), m0008_bootstrap_gate.upgrade),
    Migration(m0009_component_build_file.VERSION, m0009_component_build_file.NAME,
              _sha(m0009_component_build_file.CHECKSUM_SOURCE),
              m0009_component_build_file.upgrade),
    Migration(m0010_scm_credential_rename.VERSION, m0010_scm_credential_rename.NAME,
              _sha(m0010_scm_credential_rename.CHECKSUM_SOURCE),
              m0010_scm_credential_rename.upgrade),
    Migration(m0011_waiting_status.VERSION, m0011_waiting_status.NAME,
              _sha(m0011_waiting_status.CHECKSUM_SOURCE),
              m0011_waiting_status.upgrade),
    Migration(m0012_app_runner_uid.VERSION, m0012_app_runner_uid.NAME,
              _sha(m0012_app_runner_uid.CHECKSUM_SOURCE),
              m0012_app_runner_uid.upgrade),
    Migration(m0013_run_workflow_yaml.VERSION, m0013_run_workflow_yaml.NAME,
              _sha(m0013_run_workflow_yaml.CHECKSUM_SOURCE),
              m0013_run_workflow_yaml.upgrade),
    Migration(m0014_run_logs.VERSION, m0014_run_logs.NAME,
              _sha(m0014_run_logs.CHECKSUM_SOURCE),
              m0014_run_logs.upgrade),
]

LATEST_VERSION = max(m.version for m in MIGRATIONS)
