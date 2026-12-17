"""Request / response models for runs."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .common import AuditOut

STATUS = ("pending", "running", "waiting", "success", "failed", "skipped", "canceled",
          "timed_out", "manual")


class RunCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow: str = Field("", description="Workflow name")
    workflow_path: str = Field("", description="Workflow file path (either this or workflow)")
    params: Dict[str, Any] = Field(default_factory=dict)
    backend: Optional[str] = Field(None, description="ansible / local / auto")

    @model_validator(mode="before")
    @classmethod
    def _no_auto_approve(cls, data: Any) -> Any:
        """Reject the removed `auto_approve_manual` with an explanation instead of pydantic's
        "extra inputs are not permitted".

        Approval is a property of the workflow, not of the submission: a caller that could
        switch it off would be approving its own gate.
        """
        if isinstance(data, dict) and "auto_approve_manual" in data:
            raise ValueError(
                "auto_approve_manual has been removed: approval is declared in the workflow. "
                "Write `trigger: manual` on the step (or at workflow level) and release it "
                "explicitly; a submission cannot skip a declared gate.")
        return data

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


class RunOut(BaseModel):
    """Run detail / list item (extra=allow passes through nested stages/artifacts)."""

    model_config = ConfigDict(extra="allow")

    id: str
    workflow: str
    status: str
    backend: str = "local"
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    duration_ms: Optional[int] = None
    message: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    stages: List[Dict[str, Any]] = Field(default_factory=list)
    artifacts: List[Dict[str, Any]] = Field(default_factory=list)
    # Coordinates of the workflow snapshot used by this run (content in run_dir/workflow.yml)
    workflow_rev: Optional[str] = None
    workflow_sha256: Optional[str] = None
    workflow_path: Optional[str] = None
    # Initiator: display name / source (session / token / anonymous / client /
    # cli / schedule). Empty for old runs and calls without an identity - the frontend
    # hides the "initiated by" column accordingly.
    actor: str = ""
    actor_source: str = ""


class RunWorkflowOut(BaseModel):
    """The workflow snapshot this run actually used (raw text + git coordinates)."""

    run_id: str = ""
    workflow: str = ""
    rev: str = ""
    sha256: str = ""
    has_snapshot: bool = False
    content: str = ""


class ContextOut(BaseModel):
    """A run's context: hierarchical view tree + flat dict + item list."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    count: int = 0
    tree: Dict[str, Any] = Field(default_factory=dict,
                                 description="{vars, env, stages, steps}")
    flat: Dict[str, Any] = Field(default_factory=dict,
                                 description="Duplicates resolved to the highest seq")
    items: List[Dict[str, Any]] = Field(default_factory=list,
                                        description="Entries sorted by seq")


class ContextKeyOut(BaseModel):
    """Full value of a single context key (not affected by /context's truncate)."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    key: str
    scope: str = ""
    stage: str = ""
    step: str = ""
    status: str = ""
    seq: int = 0
    value: Any = None


class RerunTarget(BaseModel):
    stage: str
    step: str


class RerunIn(BaseModel):
    """Rerun request: locate the step by name (step_id embeds the stage name and index and
    is not URL-friendly)."""

    model_config = ConfigDict(extra="forbid")

    stage: str = Field(..., min_length=1, description="Stage name")
    step: str = Field(..., min_length=1, description="Step name")
    #: `all` reruns the step plus everything downstream (their output came from this step);
    #: `only` reruns just this step and leaves the rest, including their approvals, untouched.
    mode: Literal["all", "only"] = Field(
        "all", description="all = this step and its downstream; only = this step alone")


class RerunPlanOut(BaseModel):
    """Rerun impact: the target step plus downstream steps reset along with it."""

    run_id: str
    status: str = ""
    target: RerunTarget
    downstream: List[RerunTarget] = Field(default_factory=list)
    count: int = 0


class RerunOut(BaseModel):
    run_id: str
    accepted: bool = True
    mode: str = "all"
    target: RerunTarget
    downstream: List[RerunTarget] = Field(default_factory=list)
    count: int = 0


class StepInputSubmitIn(BaseModel):
    """Body submitted to a manual input gate.

    Only a single `values` dict: field names are declared by `step.inputs` in the workflow,
    the server validates strictly against those declarations and rejects undeclared keys.
    """

    model_config = ConfigDict(extra="forbid")

    values: Dict[str, Any] = Field(
        default_factory=dict,
        description="Field name -> value; names must match the keys declared in "
                    "step.inputs")


class StepInputFieldOut(BaseModel):
    """Spec of one input field (the frontend renders a control from it)."""

    key: str
    label: str = ""
    type: str = "string"
    required: bool = False
    default: Any = None
    value: Any = None
    placeholder: str = ""
    pattern: str = ""
    help: str = ""
    choices: List[str] = Field(default_factory=list)


class StepInputsOut(BaseModel):
    """A step's input spec plus submitted values (for echoing back)."""

    stage: str
    step: str
    status: str = ""
    spec: List[StepInputFieldOut] = Field(default_factory=list)
    values: Dict[str, Any] = Field(default_factory=dict)


class StepInputSubmitOut(BaseModel):
    """Receipt after a successful submit: `values` are the normalized values actually stored."""

    submitted: bool = True
    stage: str
    step: str
    values: Dict[str, Any] = Field(default_factory=dict)


class RunStatsOut(BaseModel):
    counts: Dict[str, int] = Field(default_factory=dict)
    active: int = 0
    total: int = 0
    success_rate: float = 0.0


class LogOut(BaseModel):
    run_id: str
    items: List[Dict[str, Any]] = Field(default_factory=list)


class ArtifactOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    run_id: str
    name: str
    rel_path: str
    size: int = 0
    kind: str = "binary"
    stage_id: Optional[str] = None
    step_id: Optional[str] = None
    sha256: Optional[str] = None
    created_at: str = ""


class ArtifactPreviewOut(BaseModel):
    content: str = ""
    truncated: bool = False
    size: int = 0


class RunAuditOut(BaseModel):
    """One page of a run's action trail (who started / cancelled / approved it)."""

    items: List[AuditOut] = Field(default_factory=list)
    has_more: bool = False
    next_cursor: Optional[str] = None
