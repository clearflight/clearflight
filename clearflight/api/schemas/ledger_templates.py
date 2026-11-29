"""Run ledger template request/response models.

Structure only: key patterns, enumerations and length limits. Semantics -- which section a
field belongs to, whether `pick` applies to this source, whether a `run` field is whitelisted --
live in `services/ledger_templates.py`, because they need the whole schema and the same rules
apply to any future import path.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["run", "var", "context", "input", "report", "artifact", "literal"]
Format = Literal["text", "number", "status", "time", "duration", "bytes", "link", "code", "json"]


class LedgerSectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,40}$")
    label: str = Field(..., min_length=1, max_length=60)
    description: str = Field("", max_length=200)
    columns: Literal[1, 2] = 2


class LedgerFieldIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,40}$")
    label: str = Field(..., min_length=1, max_length=60)
    source: Source
    ref: str = Field("", max_length=300)
    stage: str = Field("", max_length=64)
    step: str = Field("", max_length=64)
    pick: str = Field("", max_length=20)
    format: Format = "text"
    fallback: str = Field("dash", max_length=40)
    section: str = Field("", max_length=40)
    width: Literal["full", "half"] = "half"
    emphasis: bool = False
    help: str = Field("", max_length=200)


class LedgerTemplateCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    workflow: str = Field(..., min_length=1, max_length=128,
                          description="The pipeline this ledger is for; one template per workflow")
    display: str = Field("", max_length=120)
    description: str = Field("", max_length=500)
    sections: List[LedgerSectionIn] = Field(default_factory=list, max_length=12)
    fields: List[LedgerFieldIn] = Field(default_factory=list, max_length=40)


class LedgerTemplateUpdateIn(BaseModel):
    """Replace the schema in place. `None` leaves a value untouched."""

    model_config = ConfigDict(extra="forbid")

    workflow: Optional[str] = Field(None, min_length=1, max_length=128)
    display: Optional[str] = Field(None, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    sections: Optional[List[LedgerSectionIn]] = Field(None, max_length=12)
    fields: Optional[List[LedgerFieldIn]] = Field(None, max_length=40)
    expected_mtime_ns: Optional[str] = None


class LedgerTemplateOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    display: str = ""
    description: str = ""
    workflow: str = ""
    sections: List[Dict[str, Any]] = Field(default_factory=list)
    fields: List[Dict[str, Any]] = Field(default_factory=list)
    field_count: int = 0
    section_count: int = 0
    mtime_ns: str = "0"
    created_at: str = ""
    created_by: str = ""
    updated_at: str = ""
    updated_by: str = ""


class LedgerSuggestOut(BaseModel):
    workflow: str = ""
    vars: List[str] = Field(default_factory=list)
    run_fields: List[str] = Field(default_factory=list)
    context: List[Dict[str, Any]] = Field(default_factory=list)
    artifacts: List[Dict[str, Any]] = Field(default_factory=list)
    stages: List[Dict[str, Any]] = Field(default_factory=list)
    sample_run_id: str = ""


class LedgerPreviewIn(BaseModel):
    """An unsaved draft, rendered against a sample run by the same code path as the tab."""

    model_config = ConfigDict(extra="forbid")

    workflow: str = Field("", max_length=128)
    run_id: str = Field("", max_length=32)
    sections: List[LedgerSectionIn] = Field(default_factory=list, max_length=12)
    fields: List[LedgerFieldIn] = Field(default_factory=list, max_length=40)


class LedgerImportIn(BaseModel):
    """A template YAML. `template_id` replaces that template's schema; empty creates a new one."""

    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(..., min_length=1, max_length=200_000)
    template_id: str = Field("", max_length=32)
    expected_mtime_ns: Optional[str] = None


class LedgerImportOut(BaseModel):
    template: LedgerTemplateOut
    created: bool = False
