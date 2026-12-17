"""Request / response models for releases."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STATUS = ("pending", "running", "waiting", "success", "failed", "canceled", "timed_out")


class ReleaseCreateIn(BaseModel):
    """Create a release.

    extra=forbid: a mistyped field must fail immediately rather than be silently ignored
    and ship a wrong release.
    """

    model_config = ConfigDict(extra="forbid")

    component: str = Field(..., min_length=1, max_length=64, description="Component name")
    version: str = Field("", max_length=64,
                         description="Version number; empty uses the suggested one")
    env: str = Field("", max_length=32,
                     description="Binding label used to pick a workflow (optional)")
    pipeline: str = Field("", max_length=128,
                          description="Workflow name / display name / path")
    pipeline_id: str = Field("", max_length=32,
                             description="Binding id (most precise, wins over pipeline/env)")
    params: Dict[str, Any] = Field(default_factory=dict)
    branch: str = Field("", max_length=200,
                        description="Branch chosen in the release dialog; exposed as "
                                    "component_meta.branch (empty uses the component's branch)")
    backend: Optional[str] = Field(None, description="ansible / local / auto")

    @model_validator(mode="before")
    @classmethod
    def _no_auto_approve(cls, data: Any) -> Any:
        """Same removal notice as `RunCreateIn`: a release is a run, and its gates are
        declared in the pipeline, not waived by the caller."""
        if isinstance(data, dict) and "auto_approve_manual" in data:
            raise ValueError(
                "auto_approve_manual has been removed: approval is declared in the workflow. "
                "Write `trigger: manual` on the step (or at workflow level) and release it "
                "explicitly; a submission cannot skip a declared gate.")
        return data

    @field_validator("component", "version", "env", "pipeline", "pipeline_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()

    @field_validator("backend")
    @classmethod
    def _backend(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        v = v.strip().lower()
        if v not in ("ansible", "local", "auto"):
            raise ValueError("backend must be ansible / local / auto")
        return v

    @field_validator("params")
    @classmethod
    def _params(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        if v is None:
            return {}
        if not isinstance(v, dict):
            raise ValueError("params must be an object")
        if len(v) > 100:
            raise ValueError("params allows at most 100 keys")
        return v


class ReleaseOut(BaseModel):
    """Release ledger entry. status follows the linked run (falls back to the snapshot once
    the run is purged)."""

    model_config = ConfigDict(extra="allow")

    id: str
    component: str = ""
    version: str = ""
    env: str = "default"
    workflow: str = ""
    workflow_path: str = ""
    run_id: Optional[str] = None
    status: str = "pending"
    message: str = ""
    created_at: str = ""
    finished_at: Optional[str] = None
    duration_ms: Optional[int] = None
    stage_total: int = 0
    stage_done: int = 0
    created_by: str = ""
    # Free-form labels on this release ("hotfix", "rollback", "night-shift"). Rules shared with
    # component labels: see services/labels.py.
    tags: List[str] = Field(default_factory=list)
    params: Dict[str, Any] = Field(default_factory=dict)
    stages: List[Dict[str, Any]] = Field(default_factory=list)
    run: Optional[Dict[str, Any]] = None


class ReleaseStatsOut(BaseModel):
    counts: Dict[str, int] = Field(default_factory=dict)
    active: int = 0
    total: int = 0
    success_rate: float = 0.0
    components: int = 0


class LedgerColumnIn(BaseModel):
    """One configured stage column. Order is the array order, not a field."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    label: str = Field("", max_length=64, description="Overrides the stage display name")
    visible: bool = True

    @field_validator("name", "label")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()


class LedgerColumnsIn(BaseModel):
    """Whole-list replacement. An empty list resets the layout to the seeded default."""

    model_config = ConfigDict(extra="forbid")

    columns: List[LedgerColumnIn] = Field(default_factory=list, max_length=60)

    @model_validator(mode="after")
    def _unique(self) -> "LedgerColumnsIn":
        names = [c.name for c in self.columns]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"Duplicate columns: {', '.join(dup)}")
        if any(not c.name for c in self.columns):
            raise ValueError("Column name must not be empty")
        return self


class LedgerColumnOut(BaseModel):
    name: str
    label: str = ""
    display: str = Field("", description="stage.display from the newest run")
    position: int = 0
    visible: bool = True
    standard: bool = Field(False, description="Part of the built-in five-stage flow")
    seen: bool = Field(True, description="Appeared in at least one release of this application")


class LedgerColumnsOut(BaseModel):
    columns: List[LedgerColumnOut] = Field(default_factory=list)


class ReleaseTagsIn(BaseModel):
    """Bulk label write: add and/or remove on several releases in one call.

    `remove` exists for the API's sake (the UI only shows "add"); a single call may carry both,
    and removal wins over addition of the same label.
    """

    model_config = ConfigDict(extra="forbid")

    ids: List[str] = Field(default_factory=list, max_length=200,
                           description="Release ids (12 hex characters each)")
    add: List[str] = Field(default_factory=list, max_length=20)
    remove: List[str] = Field(default_factory=list, max_length=20)

    @field_validator("ids", "add", "remove")
    @classmethod
    def _strip(cls, v: List[str]) -> List[str]:
        return [(x or "").strip() for x in (v or [])]

    @model_validator(mode="after")
    def _something_to_do(self) -> "ReleaseTagsIn":
        if not [x for x in self.add if x] and not [x for x in self.remove if x]:
            raise ValueError("Specify at least one label to add or remove")
        return self


class ReleaseTagSkip(BaseModel):
    id: str
    reason: str


class ReleaseTagsOut(BaseModel):
    updated: int = 0
    unchanged: int = 0
    ids: List[str] = Field(default_factory=list)
    missing: List[str] = Field(default_factory=list)
    skipped: List[ReleaseTagSkip] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    removed: List[str] = Field(default_factory=list)


class ReleaseTagCount(BaseModel):
    tag: str
    count: int = 0


class ReleaseTagUsageOut(BaseModel):
    tags: List[ReleaseTagCount] = Field(default_factory=list)
