"""Request / response models for credentials.

Security constraints (do not break them when editing this file):
- **No Out model may ever expose plaintext**. Secret fields are always `$encrypted$` in
  responses; the service layer already redacts once, and this is the second gate - even if
  someone later accidentally returns plaintext from a service, this model layer will not
  serialize it (inputs is a Dict and relies on the service layer, so the real safeguard is
  the service's `_public_inputs`; this uncertainty is documented here on purpose).
- In models always use `extra=forbid`: a mistyped field must be a 400, not silently
  dropped and half a credential stored.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: Placeholder the API uses for "has a value but does not show it", same as AWX
PLACEHOLDER = "$encrypted$"


class CredentialFieldOut(BaseModel):
    """One input field definition of a type (the frontend renders forms from it)."""

    model_config = ConfigDict(extra="allow")

    id: str
    type: str = "string"
    label: str = ""
    secret: bool = False
    help_text: str = ""
    multiline: bool = False
    choices: List[str] = Field(default_factory=list)
    default: Any = ""


class CredentialInputsOut(BaseModel):
    fields: List[CredentialFieldOut] = Field(default_factory=list)
    required: List[str] = Field(default_factory=list)


class CredentialTypeOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    kind: str = "custom"
    display: str = ""
    description: str = ""
    managed: bool = False
    inputs: Dict[str, Any] = Field(default_factory=dict)
    injectors: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    credential_count: int = 0


class CredentialTypeCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    kind: str = "custom"
    display: str = ""
    description: str = ""
    inputs: Dict[str, Any] = Field(default_factory=dict)
    injectors: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("name", "kind", "display")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()


class CredentialTypeUpdateIn(BaseModel):
    """Partial update: only what you pass changes; managed types are not editable at all."""

    model_config = ConfigDict(extra="forbid")

    display: Optional[str] = None
    description: Optional[str] = None
    inputs: Optional[Dict[str, Any]] = None
    injectors: Optional[Dict[str, Any]] = None


class CredentialOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    type_id: Optional[str] = None
    type_name: str = ""
    description: str = ""
    inputs: Dict[str, Any] = Field(default_factory=dict)
    encrypted: bool = False
    key_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    created_by: str = ""
    #: `application` (the team's service account) or `user` (one person's own token)
    owner_type: str = "application"
    owner_id: str = ""
    expires_at: str = ""
    last_used_at: str = ""
    expired: bool = False
    #: Type definition (including field schema); the frontend form reads it directly to
    #: save a request
    type: Optional[CredentialTypeOut] = None


class CredentialCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    type: str = Field(..., min_length=1, max_length=64, description="Credential type name")
    inputs: Dict[str, Any] = Field(default_factory=dict)
    description: str = ""

    @field_validator("name", "type")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()


class CredentialUpdateIn(BaseModel):
    """Partial update. Passing `$encrypted$` for a secret field means "keep the current
    value"."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=64)
    description: Optional[str] = None
    inputs: Optional[Dict[str, Any]] = None
    #: Accepted and ignored: the credential form sends it (create and update share one
    #: payload), but a credential's type is immutable once created. Kept here so the form's
    #: update does not 422 on `extra="forbid"`.
    type: Optional[str] = Field(None, max_length=64,
                                description="Ignored: a credential's type cannot change")


class MyCredentialCreateIn(BaseModel):
    """A personal credential. No `owner` field: the owner is the session, always.

    `name` is accepted and **ignored**: a personal credential is named after its type, which
    is what makes `user_credentials: [api]` mean the same thing for every member. The field
    stays in the model so an older client that still sends one gets a credential, not a 422.
    """

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, max_length=64, description="Ignored: the type name wins")
    type: str = Field(..., min_length=1, max_length=64, description="Credential type name")
    inputs: Dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    expires_at: str = ""

    @field_validator("name", "type", "expires_at")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return (v or "").strip()


class MyCredentialUpdateIn(BaseModel):
    """Partial update. `name` is ignored for the same reason as in the create model."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, max_length=64, description="Ignored: not renameable")
    description: Optional[str] = None
    inputs: Optional[Dict[str, Any]] = None
    expires_at: Optional[str] = None
    #: Accepted and ignored: the credential form sends it (create and update share one
    #: payload), but a personal credential is named after and bound to its type.
    type: Optional[str] = Field(None, max_length=64,
                                description="Ignored: a personal credential's type cannot change")


class UserCredentialStatusOut(BaseModel):
    name: str
    configured: bool = False
    type: str = ""
    expires_at: str = ""
    expired: bool = False
    last_used_at: str = ""


class CredentialStatsOut(BaseModel):
    total: int = 0
    encrypted: int = 0
    plaintext: int = 0
    by_type: Dict[str, int] = Field(default_factory=dict)
    types: int = 0
    crypto: Dict[str, Any] = Field(default_factory=dict)


class CredentialCryptoOut(BaseModel):
    """Encryption self-check: the UI uses it to warn that storage is currently plaintext."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    mode: str = "plain"
    key_id: str = ""
    key_source: str = ""
    reason: str = ""
    library: str = ""
    placeholder: str = PLACEHOLDER
    kinds: List[str] = Field(default_factory=list)
