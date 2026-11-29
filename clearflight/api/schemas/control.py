"""Request / response models for controls (platform release rules).

The rules themselves are open-structured dicts (7 types share one table, see
`clearflight/services/policy.py`), so `List[Dict[str, Any]]` is used here instead of one pydantic
model per rule type - the real validation happens in `lint_rules()`, which can produce
more specific errors than pydantic (for example "require_step must specify a stage").
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ControlTemplateIn(BaseModel):
    """Save the template as a whole. `expected_version` is an optimistic lock: pass the
    version read last time."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)
    description: str = Field("", max_length=500)
    rules: List[Dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True
    enforcement: Literal["off", "warn", "block"] = "off"
    expected_version: Optional[int] = None


class ControlPatchIn(BaseModel):
    """Change only the on/off switch or enforcement, not the rules."""

    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = None
    enforcement: Optional[Literal["off", "warn", "block"]] = None


class ControlPreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: List[Dict[str, Any]] = Field(default_factory=list)


class ControlTemplateOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = ""
    name: str = ""
    description: str = ""
    version: int = 1
    enabled: bool = False
    enforcement: str = "off"
    rules: List[Dict[str, Any]] = Field(default_factory=list)
    created_by: str = ""
    updated_by: str = ""
    created_at: str = ""
    updated_at: str = ""


class ControlImportIn(BaseModel):
    """The policy as a YAML file. `expected_version` is the same optimistic lock the editor
    sends: importing a file onto a policy someone changed in the meantime is refused, not
    silently applied."""

    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(..., min_length=1, max_length=200_000)
    expected_version: Optional[int] = None


class ControlImportOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    template: ControlTemplateOut
    created: bool = False
