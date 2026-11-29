"""Component template request/response models.

A template is an application-scoped field schema: an ordered list of typed fields that a
component's `custom` values are validated against. The definitions are stored as one JSON
column, so `fields` is a plain list rather than a nested CRUD resource.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

FieldType = Literal["text", "textarea", "number", "select", "radio", "multiselect",
                    "checkbox", "date", "url", "tags", "json"]


class TemplateOptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(..., min_length=1, max_length=120)
    label: str = Field("", max_length=120)


class TemplateFieldIn(BaseModel):
    """One field definition.

    Only structure is validated here (pattern of `key`, allowed `type`, length limits).
    Semantics -- duplicate keys, options for a select, a default that matches the type, a
    regular expression that compiles -- live in `services/component_templates.py`, because
    they need the whole list and the same rules apply to seed/import paths that do not go
    through this model.
    """

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,40}$",
                     description="Stable JSON key; cannot be renamed later")
    label: str = Field(..., min_length=1, max_length=60)
    type: FieldType
    required: bool = False
    default: Any = None
    options: List[TemplateOptionIn] = Field(default_factory=list)
    placeholder: str = Field("", max_length=120)
    help: str = Field("", max_length=200)
    group: str = Field("", max_length=40)
    show_on_card: bool = False
    width: Literal["full", "half"] = "full"
    max_length: Optional[int] = Field(None, ge=1, le=8000)
    pattern: Optional[str] = Field(None, max_length=200)
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = Field(None, gt=0)
    max_items: Optional[int] = Field(None, ge=1, le=100)
    unit: str = Field("", max_length=20)


class ComponentTemplateCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64,
                      description="Stable, application-unique; used in the exported yml")
    display: str = Field("", max_length=120)
    description: str = Field("", max_length=500)
    fields: List[TemplateFieldIn] = Field(default_factory=list, max_length=40)


class ComponentTemplateUpdateIn(BaseModel):
    """Replace metadata / schema in place. `None` leaves a value untouched."""

    model_config = ConfigDict(extra="forbid")

    display: Optional[str] = Field(None, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    fields: Optional[List[TemplateFieldIn]] = Field(None, max_length=40)
    # Confirms a change that would lose data (removed / retyped fields with values)
    force: bool = False
    expected_mtime_ns: Optional[str] = None


class ComponentTemplateOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    display: str = ""
    description: str = ""
    fields: List[Dict[str, Any]] = Field(default_factory=list)
    mtime_ns: str = "0"
    # Number of components using this template (computed on list, not a column)
    usage: int = 0
    created_at: str = ""
    created_by: str = ""
    updated_at: str = ""
    updated_by: str = ""


class ComponentTemplateImportIn(BaseModel):
    """A template YAML. `template_id` replaces that template's schema; empty creates a new one.

    `force` is the same confirmation the editor sends: a replace that would remove or retype a
    field that components have filled in is refused first, and only proceeds when asked twice.
    """

    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(..., min_length=1, max_length=200_000)
    template_id: str = Field("", max_length=32)
    expected_mtime_ns: Optional[str] = None
    force: bool = False


class ComponentTemplateImportOut(BaseModel):
    template: ComponentTemplateOut
    created: bool = False


class TemplateCheckIn(BaseModel):
    """A proposed schema, checked against the components that already use the template."""

    model_config = ConfigDict(extra="forbid")

    fields: List[TemplateFieldIn] = Field(default_factory=list, max_length=40)


class TemplateBlockingOut(BaseModel):
    component: str
    field: str
    # `removed` = the field is gone; `type_changed` = its value cannot be reinterpreted
    reason: str


class TemplateCheckOut(BaseModel):
    safe: bool
    blocking: List[TemplateBlockingOut] = Field(default_factory=list)
    components_total: int = 0


class TemplateComponentOut(BaseModel):
    name: str
    display: str = ""
    custom: Dict[str, Any] = Field(default_factory=dict)
    issues: List[Dict[str, str]] = Field(default_factory=list)


class TemplateUsageOut(BaseModel):
    template: ComponentTemplateOut
    components: List[TemplateComponentOut] = Field(default_factory=list)
    total: int = 0
