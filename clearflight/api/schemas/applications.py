"""Request / response models for applications (application/tenant)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

_APP_ID_RE = re.compile(r"^\d{6,15}$")


class ApplicationCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=6, max_length=15,
                    description="Application ID (6-15 digits, globally unique, user supplied)")
    name: str = Field(..., min_length=1, max_length=64,
                      description="Application name (unique)")
    secret: str = Field("", max_length=128,
                        description="Application access secret: once set, requests for this "
                                    "application need the X-Application-Secret header")
    # Workflow source (optional): when given, the repository is synced; otherwise the
    # server-side local directory is used
    workflow_repo: str = Field("", max_length=2048,
                               description="Git repository URL for workflows")
    workflow_branch: str = Field("main", max_length=200, description="Branch / tag / commit")
    workflow_subdir: str = Field("", max_length=200,
                                 description="Subdirectory in the repository holding workflows")
    scm_token: str = Field(
        "", max_length=1024,
        description="SCM access token for private repositories (optional). Stored as an scm "
                    "credential named after the repository host and bound to the application; "
                    "used for workflow sync and component refs / build-file reads.")
    scm_username: str = Field(
        "", max_length=100,
        description="Username that goes with scm_token (default: derived from the host: "
                    "x-access-token for GitHub, oauth2 for GitLab, git otherwise)")

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not _APP_ID_RE.match(v):
            raise ValueError("application ID must be 6-15 digits")
        return v

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        return (v or "").strip()


class ApplicationSecretIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: str = Field("", max_length=128,
                        description="New secret; an empty string clears it (passwordless access)")


class WorkflowRepoIn(BaseModel):
    """Git source configuration for workflows.

    An empty repo means "switch back to the server-side local directory"; branch/subdir/
    credential are then ignored.
    """
    model_config = ConfigDict(extra="forbid")

    repo: str = Field("", max_length=2048,
                      description="Git repository URL (http(s)/git/ssh/scp or a local "
                                  "absolute path)")
    branch: str = Field("main", max_length=200, description="Branch / tag / commit")
    subdir: str = Field("", max_length=200,
                        description="Subdirectory in the repository holding workflows "
                                    "(empty = repository root)")
    credential: str = Field("", max_length=100,
                            description="SCM credential name (required for private "
                                        "repositories; leave empty for public ones)")


class ApplicationOut(BaseModel):
    id: str
    name: str
    # The current user's role in this application (admin / developer); operator channels
    # see admin. This is where "roles belong to applications" lands: the same id may have
    # a different role for different users.
    role: str = ""
    has_secret: bool = False
    created_at: str = ""
    created_by: str = ""
    # Workflow source: git repository or the server-side local directory
    workflow_source: str = "local"
    workflow_repo: str = ""
    workflow_branch: str = ""
    workflow_subdir: str = ""
    scm_credential: str = ""
    workflow_rev: str = ""
    workflow_synced_at: str = ""
    workflow_sync_error: str = ""
    # Only present in the "create application" response: the new default client plus its
    # plaintext secret (shown once)
    client: Optional[Dict[str, Any]] = None


class WorkflowSyncOut(BaseModel):
    application_id: str = ""
    ok: bool = False
    rev: str = ""
    error: str = ""


def application_out(item: dict) -> ApplicationOut:
    """Internal row -> public model: never return the secret itself, only whether it is set."""
    data = {k: v for k, v in dict(item).items() if k != "secret"}
    data.setdefault("role", "")
    data.setdefault("scm_credential", "")
    data["has_secret"] = bool(item.get("secret"))
    data["workflow_source"] = "git" if (item.get("workflow_repo") or "").strip() else "local"
    return ApplicationOut(**data)


class ClientCreateIn(BaseModel):
    """Create an API client. `name` is only a human-readable purpose note."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field("", max_length=64)


class ClientOut(BaseModel):
    """Client summary. **Never contains the secret**; it is returned once in the create /
    rotate response only."""

    model_config = ConfigDict(extra="allow")

    client_id: str
    name: str = ""
    secret_hint: str = ""
    created_at: str = ""
    created_by: str = ""
    last_used_at: str = ""
    revoked: bool = False


class ClientTokenIn(BaseModel):
    """client_credentials: exchange client_id + secret for an access token."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(..., min_length=1, max_length=128)
    client_secret: str = Field(..., min_length=1, max_length=256)
    ttl: int = Field(3600, ge=60, le=86400)


class ClientTokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int = 3600
    application_id: str = ""
    client_id: str = ""
