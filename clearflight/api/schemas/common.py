"""Shared response models."""
from __future__ import annotations

from typing import Any, Dict, Generic, List, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """Cursor pagination: an empty next_cursor means there is no next page."""

    items: List[T] = Field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False
    total: Optional[int] = None


class Ok(BaseModel):
    ok: bool = True
    message: str = ""


class StageStepOut(BaseModel):
    model_config = ConfigDict(extra="allow")


class AuditOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    created_at: str
    action: str
    actor: str
    outcome: str
    target_type: str = ""
    target_id: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)
