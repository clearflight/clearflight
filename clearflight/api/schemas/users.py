"""Request / response models for users, login and application members.

`UserOut` has no role - a role belongs to the "person x application" membership, see
`MemberOut`. A person's role can only be answered together with an application.
"""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=200)


class RegisterIn(BaseModel):
    """Self-registration. Joins the default application as its administrator and logs in."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=200)
    display_name: str = Field("", max_length=64)


class AppRoleOut(BaseModel):
    """One application this person belongs to, and their role in it."""

    id: str
    name: str = ""
    role: str = "developer"


class UserOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    username: str
    display_name: str = ""
    disabled: bool = False
    # The single system-level boolean: may manage system-wide controls (unrelated to
    # in-application roles)
    is_system_admin: bool = False
    created_at: str = ""
    updated_at: str = ""
    last_login_at: str = ""
    # Only populated in /auth/me and /auth/login: the frontend drives navigation and the
    # application switcher from it
    apps: Optional[List[AppRoleOut]] = None


class SystemAdminIn(BaseModel):
    """Grant / revoke system administrator."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class LoginOut(BaseModel):
    #: Empty unless the caller sent `X-ClearFlight-Return-Token: 1`: the browser session is the
    #: HttpOnly `clearflight_session` cookie, and a second readable copy of it only adds exposure.
    token: str = ""
    expires_in: int
    user: UserOut


class UserCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=200)
    display_name: str = Field("", max_length=64)
    role: str = Field("developer",
                      description="Role within that application: admin / developer")
    application_id: str = Field("default", max_length=64,
                                description="Which application to join")


class UserUpdateIn(BaseModel):
    """Account-level partial update. **No role** - change roles via the members endpoints."""

    model_config = ConfigDict(extra="forbid")

    display_name: Optional[str] = None
    disabled: Optional[bool] = None
    password: Optional[str] = Field(None, min_length=8, max_length=200)


class PasswordIn(BaseModel):
    """A user changing their own password."""

    model_config = ConfigDict(extra="forbid")

    old_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=8, max_length=200)


class MemberOut(BaseModel):
    """One membership."""

    user_id: str
    username: str
    display_name: str = ""
    role: str = "developer"
    #: Full role set (primary role + custom roles), used to render chips in the UI
    roles: List[str] = Field(default_factory=list)
    disabled: bool = False
    created_at: str = ""
    created_by: str = ""
    last_login_at: str = ""


class MemberIn(BaseModel):
    """Add an existing user to an application. username must be a registered account."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=64)
    role: str = Field("developer", description="admin / developer")


class MemberRoleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str = Field(..., description="admin / developer")
