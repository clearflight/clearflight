"""Custom module response models (a read-only projection of modules/*.py, never stored)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class ModuleOut(BaseModel):
    """Module card. extra=allow passes through metadata added later."""

    model_config = ConfigDict(extra="allow")

    name: str
    path: str = ""
    dir: str = ""
    kind: str = "python"
    interpreter: str = ""
    short_description: str = ""
    has_docs: bool = False
    syntax_ok: bool = True
    size: int = 0
    mtime_ns: int = 0
    relative_path: str = ""
    executable: bool = True


class ModuleDetailOut(ModuleOut):
    """Module detail: additionally carries DOCUMENTATION / EXAMPLES / RETURN and source."""

    documentation: Optional[Dict[str, Any]] = None
    returns: Optional[Dict[str, Any]] = None
    examples: str = ""
    source: str = ""
    source_truncated: bool = False


class ModuleListOut(BaseModel):
    items: List[ModuleOut] = Field(default_factory=list)
    total: int = 0
    module_dirs: List[str] = Field(default_factory=list)


class ReloadOut(BaseModel):
    reloaded: bool = True
    total: int = 0
