"""System / operations response models."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class HealthOut(BaseModel):
    status: str = "ok"
    version: str = ""
    uptime_seconds: float = 0
    schema_version: Optional[int] = None
    # P1-1: credential encryption state (mode/key_source/kdf/writable/reason), probe-visible
    crypto: Dict[str, Any] = Field(default_factory=dict)


class ReadyOut(BaseModel):
    ready: bool
    checks: Dict[str, Any] = Field(default_factory=dict)


class BackendOut(BaseModel):
    mode: str = "auto"
    effective: str = "local"
    ansible_available: bool = False
    ansible_version: str = ""
    ansible_reason: str = ""
    local_modules: List[str] = Field(default_factory=list)


class SystemInfoOut(BaseModel):
    """The boot handshake: the same fields for every caller (see `system.info`)."""

    model_config = ConfigDict(extra="allow")

    service: Dict[str, Any] = Field(default_factory=dict)
    settings: Dict[str, Any] = Field(default_factory=dict)
    backend: Dict[str, Any] = Field(default_factory=dict)
    database: Dict[str, Any] = Field(default_factory=dict)
    credentials: Dict[str, Any] = Field(default_factory=dict)


class SystemInventoryOut(SystemInfoOut):
    """The deployment inventory behind `require_system_admin` -- a separate model so the
    OpenAPI schema names the closed payload instead of describing one endpoint with two
    different answers."""


class MetricsOut(BaseModel):
    model_config = ConfigDict(extra="allow")


class CleanupOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    dry_run: bool = False
    scanned: int = 0
    deleted: List[str] = Field(default_factory=list)
    failed: List[Dict[str, str]] = Field(default_factory=list)
    duration_ms: int = 0
