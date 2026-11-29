"""Request / response models for schedules."""
from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field


class ScheduleCreateIn(BaseModel):
    """Create a schedule.

    `kind=release` uses component / pipeline / version_mode; `kind=run` uses workflow.
    Both field sets share one model and the service layer validates by kind and clears the
    irrelevant fields - splitting into two endpoints would force the frontend to submit two
    different forms by type, which is more convoluted.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    cron: str = Field(..., min_length=1, max_length=120,
                      description="5-field cron (local time)")
    kind: str = Field("release", pattern="^(release|run)$")
    enabled: bool = True

    # kind=release
    component: str = Field("", max_length=64)
    pipeline: str = Field("", max_length=120,
                          description="Workflow name; empty = the component default workflow")
    pipeline_id: str = Field("", max_length=32)
    version_mode: str = Field("patch", pattern="^(patch|fixed)$")
    version: str = Field("", max_length=64,
                         description="Required when version_mode=fixed")

    # kind=run
    workflow: str = Field("", max_length=200)

    params: Dict[str, Any] = Field(default_factory=dict)


class ScheduleUpdateIn(BaseModel):
    """Partial update: omitted fields stay unchanged."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=64)
    cron: Optional[str] = Field(None, min_length=1, max_length=120)
    kind: Optional[str] = Field(None, pattern="^(release|run)$")
    component: Optional[str] = Field(None, max_length=64)
    pipeline: Optional[str] = Field(None, max_length=120)
    pipeline_id: Optional[str] = Field(None, max_length=32)
    version_mode: Optional[str] = Field(None, pattern="^(patch|fixed)$")
    version: Optional[str] = Field(None, max_length=64)
    workflow: Optional[str] = Field(None, max_length=200)
    params: Optional[Dict[str, Any]] = None


class ScheduleOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    enabled: bool = True
    kind: str = "release"
    component: str = ""
    pipeline: str = ""
    pipeline_id: str = ""
    #: Display label of the bound pipeline ("Staging release" / "release-pipeline · prod"), resolved on
    #: read. Not stored: it follows the component binding, which the schedule only points at.
    pipeline_label: str = ""
    version_mode: str = "patch"
    version: str = ""
    workflow: str = ""
    workflow_path: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    cron: str = ""
    cron_text: str = ""
    next_run_at: str = ""
    last_run_at: str = ""
    last_run_id: str = ""
    last_status: str = ""
    last_error: str = ""
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""


class ScheduleRunOut(BaseModel):
    schedule_id: str
    run_id: str = ""
    status: str = ""
    error: str = ""
