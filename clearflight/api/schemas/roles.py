"""Request / response models for roles."""
from __future__ import annotations

from typing import List

from pydantic import BaseModel, ConfigDict, Field


class RoleOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    display: str = ""
    description: str = ""
    builtin: bool = False
    #: Number of holders. Built-in roles count as the primary role, custom roles are
    #: counted from member_roles.
    holders: int = 0


class RoleCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=32,
                      description="Starts with a lowercase letter; lowercase letters / "
                                  "digits / _ / - allowed")
    display: str = Field("", max_length=64)
    description: str = Field("", max_length=200)


class MemberRolesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roles: List[str] = Field(default_factory=list,
                             description="Complete role set; containing admin means "
                                         "administrator")


class MemberRolesOut(BaseModel):
    user_id: str
    roles: List[str] = Field(default_factory=list)
