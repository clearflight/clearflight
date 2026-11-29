"""Request / response models for workflows."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class StageOut(BaseModel):
    name: str
    display: str = ""
    needs: List[str] = Field(default_factory=list)
    #: Tri-state: null = follow the global switch CLEARFLIGHT_STAGE_PARALLEL_DEFAULT
    parallel: Optional[bool] = None
    #: Effective value: a null parallel is resolved to True / False by the global switch,
    #: ready for the UI to display
    parallel_effective: bool = True
    when: str | None = None
    steps: List[Dict[str, Any]] = Field(default_factory=list)


class WorkflowOut(BaseModel):
    name: str
    description: str = ""
    version: str = "1"
    path: str = ""
    stages: List[StageOut] = Field(default_factory=list)
    on_failure: List[str] = Field(default_factory=list)
    total_steps: int = 0
    vars: Dict[str, Any] = Field(default_factory=dict)
    #: Names the workflow declares under `user_credentials:`, so the Run dialog can check
    #: "do I have them" before starting instead of failing at preflight.
    user_credentials: List[str] = Field(default_factory=list)


class ValidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field("", description="YAML text")


class ValidateOut(BaseModel):
    valid: bool
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    workflow: Dict[str, Any] | None = None
