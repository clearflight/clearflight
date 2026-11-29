"""Credential service: CRUD for types (schema + injectors) and instances (encrypted values),
plus runtime resolution and injection.

Three hard rules; do not break them when editing this file:
1. **Decryption happens only here**. The repository layer only touches ciphertext, and the API
   layer should not even read ciphertext directly -- in the inputs returned by the service,
   secret fields are always the placeholder `$encrypted$`.
2. **Audit records field names, never values**. `{"fields":[...], "secrets_changed":[...]}`;
   not even "the length of a changed field" is recorded.
3. **Resolved plaintext goes to exactly two places**: the step's environment variables /
   extra_vars, and 0600 temporary files; at the same time the plaintext is registered with
   redact so logs and stored results are masked automatically.

Injector semantics (aligned with AWX):
- `env`        -> environment variables
- `extra_vars` -> Ansible variables
- `file`       -> `{"template.key": "content template"}`, rendered into a 0600 temporary file,
                  whose path is referenced via `{{ clearflight.filename.template_key }}` (dots become
                  underscores), and also exposed as the environment variable
                  `CLEARFLIGHT_CRED_FILE_TEMPLATE_KEY`.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import redact
from ..core import crypto
from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core.metrics import incr
from ..credential_catalog import KINDS, MANAGED_IDS, SEED_TYPES
from ..repositories import Repositories, get_repositories
from ..repositories.credentials import Scope
from ..templating import ENV
from .errors import AppError, BadRequest, Conflict, NotFound

_log = get_logger("clearflight.credentials")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FIELD_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
FIELD_TYPES = ("string", "boolean", "number", "integer", "choice")

#: Placeholder the API returns to say "there is a value here, but you cannot see it"
#: (consistent with AWX)
PLACEHOLDER = "$encrypted$"


def _require_crypto_writable() -> None:
    """P1-1: enter a read-only degradation when encryption is unavailable -- reads work as
    usual, writes to secret fields are always refused."""
    if crypto.mode() != "fernet":
        raise AppError(
            f"Credential encryption is unavailable ({crypto.reason() or 'no key configured'}): "
            "switched to read-only degraded mode, refusing to write secret fields. Install "
            "cryptography or set CLEARFLIGHT_SECRET_KEY",
            code="crypto_unavailable", status=503)


@dataclass
class Resolved:
    """The output of one resolution: ready for the engine to use directly, never stored."""

    env: Dict[str, str] = field(default_factory=dict)
    extra_vars: Dict[str, Any] = field(default_factory=dict)
    files: Dict[str, str] = field(default_factory=dict)
    #: Plaintext view of credential fields {credential name: {field: value}}, for templates to
    #: reference as `{{ cred.<name>.<field> }}`. For duplicate names the later declaration wins
    #: (same override semantics as env/extra_vars). Besides the original-name key an
    #: underscore alias key is provided (`demo-api` -> `demo_api`), so credential names with
    #: hyphens also work with dot syntax.
    cred: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    secrets: List[str] = field(default_factory=list)
    used: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def merge(self, other: "Resolved") -> "Resolved":
        """Merge in order: the latter's same-named keys override the former's (a later
        declaration has higher priority)."""
        self.env.update(other.env)
        self.extra_vars.update(other.extra_vars)
        self.files.update(other.files)
        for name, fields in other.cred.items():
            self.cred.setdefault(name, {}).update(fields)
        self.secrets.extend(other.secrets)
        self.used.extend(other.used)
        self.warnings.extend(other.warnings)
        return self


class CredentialService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None,
                 application_id: str = "default"):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()
        self.application_id = application_id or "default"

    # ================================================================ status

    def status(self) -> Dict[str, Any]:
        """Encryption self-check: both the UI and the CLI rely on it to decide "can keys be
        stored safely"."""
        info = crypto.status()
        info["placeholder"] = PLACEHOLDER
        info["kinds"] = list(KINDS)
        return info

    # ================================================================ types

    def ensure_seeded(self) -> int:
        """Upsert the built-in types by name. Idempotent, safe to call blindly at startup.

        The built-in definitions live in credential_catalog.py rather than in a migration
        precisely so they can keep evolving: change a built-in type's fields or injectors and it
        takes effect on restart, without adding another migration.
        """
        from datetime import datetime, timezone

        changed = 0
        for spec in SEED_TYPES:
            row = self.repos.credential_types.get_by_name(spec["name"])
            if row is None:
                self.repos.credential_types.create(
                    type_id=spec["id"], name=spec["name"], kind=spec["kind"],
                    display=spec["display"], description=spec["description"],
                    inputs=spec["inputs"], injectors=spec["injectors"],
                    managed=1, created_by="system")
                changed += 1
                continue
            # Compare field by field before writing: avoid bumping updated_at on every startup
            # (and there is no need to fight for the write lock)
            if (row.get("kind") != spec["kind"]
                    or row.get("display") != spec["display"]
                    or row.get("description") != spec["description"]
                    or row.get("inputs") != spec["inputs"]
                    or row.get("injectors") != spec["injectors"]):
                self.repos.credential_types.update(
                    row["id"],
                    kind=spec["kind"], display=spec["display"],
                    description=spec["description"],
                    inputs_json=_dump_json(spec["inputs"]),
                    injectors_json=_dump_json(spec["injectors"]),
                    updated_at=datetime.now(timezone.utc).isoformat())
                changed += 1
        return changed

    def _app_scope(self) -> Scope:
        return Scope.app(self.application_id)

    def list_types(self, kind: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        items = self.repos.credential_types.list(kind=kind, limit=limit)
        counts = self.repos.credentials.counts_by_type_name(self._app_scope())
        for it in items:
            it["credential_count"] = int(counts.get(it["name"], 0))
        return items

    def get_type(self, name_or_id: str) -> Dict[str, Any]:
        row = (self.repos.credential_types.get(name_or_id)
               or self.repos.credential_types.get_by_name(name_or_id))
        if not row:
            raise NotFound(f"Credential type not found: {name_or_id}")
        row["credential_count"] = self.repos.credentials.count_by_type(row["id"])
        return row

    def _assert_display_free(self, display: str, *, exclude_id: str = "") -> None:
        """A display name is what the type dropdowns show, so it has to identify one type.

        Why (N1, 2.5.1): a QA script created fourteen types that all rendered as "QA", and the
        credential form's type select showed fourteen identical options -- no way to tell which one
        carried which fields. The names were unique (`qa-type-1696`), the labels were not, and
        nothing rejected them.
        """
        wanted = (display or "").strip().casefold()
        if not wanted:
            return
        for row in self.repos.credential_types.list(limit=500):
            if row["id"] == exclude_id:
                continue
            current = (row.get("display") or row.get("name") or "").strip().casefold()
            if current == wanted:
                raise Conflict(
                    f'A credential type is already displayed as "{display}" (name: {row["name"]});'
                    " pick a different display name")

    def create_type(self, name: str, kind: str = "custom", display: str = "",
                    description: str = "", inputs: Optional[Dict[str, Any]] = None,
                    injectors: Optional[Dict[str, Any]] = None,
                    actor: str = "", request_id: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise BadRequest("A type name may contain only letters, digits, . _ - and must "
                             "start with a letter or digit (max 64)")
        if name in MANAGED_IDS:
            raise Conflict(f"{name} is a built-in type name and is reserved")
        kind = (kind or "custom").strip()
        if kind not in KINDS:
            raise BadRequest(f"kind must be one of {', '.join(KINDS)}")
        if self.repos.credential_types.get_by_name(name):
            raise Conflict(f"Credential type already exists: {name}")

        self._assert_display_free(display or name)

        norm_inputs = _normalize_inputs(inputs)
        norm_injectors = _normalize_injectors(injectors)
        _check_injector_refs(norm_injectors, norm_inputs)

        type_id = _new_id()
        self.repos.credential_types.create(
            type_id=type_id, name=name, kind=kind,
            display=display or name, description=description or "",
            inputs=norm_inputs, injectors=norm_injectors,
            managed=0, created_by=actor)
        incr("credential_types_created")
        self._audit("credential_type.create", type_id, "credential_type", actor,
                    request_id, {"name": name, "kind": kind,
                                 "fields": [f["id"] for f in norm_inputs["fields"]]})
        return self.get_type(type_id)

    def update_type(self, name_or_id: str, display: Optional[str] = None,
                    description: Optional[str] = None,
                    inputs: Optional[Dict[str, Any]] = None,
                    injectors: Optional[Dict[str, Any]] = None,
                    actor: str = "", request_id: str = "") -> Dict[str, Any]:
        row = self._require_type(name_or_id)
        if row["managed"]:
            raise Conflict(f"{row['name']} is a built-in type and cannot be modified")
        fields: Dict[str, Any] = {}
        if display is not None:
            self._assert_display_free(display, exclude_id=row["id"])
            fields["display"] = display
        if description is not None:
            fields["description"] = description
        if inputs is not None:
            fields["inputs_json"] = _dump_json(_normalize_inputs(inputs))
        if injectors is not None:
            fields["injectors_json"] = _dump_json(_normalize_injectors(injectors))
        if not fields:
            return self.get_type(row["id"])

        if inputs is not None or injectors is not None:
            _check_injector_refs(
                _normalize_injectors(injectors) if injectors is not None else row["injectors"],
                _normalize_inputs(inputs) if inputs is not None else row["inputs"])
        # Types are **global**: changing fields / injectors immediately affects the credentials
        # every tenant is using, while delete_type had a "still in use" guard and update_type
        # previously did not (Phase-3 issue 12). Restricting edits to system administrators
        # reduced the risk, but before changing anything we must know how many are affected, so
        # leave a warning and write it to audit instead of modifying silently.
        affected = 0
        if inputs is not None or injectors is not None:
            affected = self.repos.credentials.count_by_type(row["id"])
            if affected:
                _log.warning("Credential type %s modified (injectors/inputs), affecting %d "
                             "credentials (shared across applications), actor %s",
                             row["name"], affected, actor or "-")
        self.repos.credential_types.update(row["id"], **fields)
        self._audit("credential_type.update", row["id"], "credential_type", actor,
                    request_id, {"name": row["name"], "fields": sorted(fields),
                                 "affected_credentials": affected})
        return self.get_type(row["id"])

    def delete_type(self, name_or_id: str, actor: str = "",
                    request_id: str = "") -> Dict[str, Any]:
        row = self._require_type(name_or_id)
        if row["managed"]:
            raise Conflict(f"{row['name']} is a built-in type and cannot be deleted")
        used = self.repos.credentials.count_by_type(row["id"])
        if used:
            # The foreign key is RESTRICT; give a comprehensible error up front
            raise Conflict(f"{used} credentials still use type {row['name']}, delete them "
                           f"first")
        self.repos.credential_types.delete(row["id"])
        incr("credential_types_deleted")
        self._audit("credential_type.delete", row["id"], "credential_type", actor,
                    request_id, {"name": row["name"]})
        return {"id": row["id"], "deleted": True}

    # ================================================================ credentials

    def list(self, limit: int = 20, cursor: str = "", type_name: str = "",
             q: str = "") -> Dict[str, Any]:
        limit = max(1, min(int(limit or 20), 100))
        page = self.repos.credentials.page(limit=limit, cursor=cursor or "",
                                           type_name=type_name or "", q=q or "",
                                           scope=self._app_scope())
        for it in page["items"]:
            it["inputs"] = self._public_inputs(it)
        return page

    def get(self, name_or_id: str) -> Dict[str, Any]:
        row = self._require(name_or_id)
        row["inputs"] = self._public_inputs(row)
        row["type"] = self._type_of(row)
        return row

    def create(self, name: str, type_name: str, inputs: Dict[str, Any],
               description: str = "", actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise BadRequest("A credential name may contain only letters, digits, . _ - and "
                             "must start with a letter or digit (max 64)")
        if self.repos.credentials.get_by_name(name, scope=self._app_scope()):
            raise Conflict(f"Credential already exists: {name}")
        type_row = self._require_type(type_name)

        stored, secret_ids = self._build_inputs(type_row, inputs or {}, None)
        _check_required(type_row["inputs"], stored)

        cred_id = _new_id()
        encrypted = bool(secret_ids)
        self.repos.credentials.create(
            cred_id=cred_id, name=name, type_id=type_row["id"],
            type_name=type_row["name"], inputs=stored,
            encrypted=encrypted,
            key_id=crypto.key_id() if encrypted else "",
            description=description or "", created_by=actor,
            application_id=self.application_id)
        incr("credentials_created", type=type_row["name"])
        # Field names only: presence, length and content of values never enter audit
        self._audit("credential.create", cred_id, "credential", actor, request_id,
                    {"type": type_row["name"],
                     "fields": sorted((inputs or {}).keys()),
                     "secrets_changed": sorted(secret_ids)})
        return self.get(cred_id)

    def update(self, name_or_id: str, inputs: Optional[Dict[str, Any]] = None,
               description: Optional[str] = None, rename: Optional[str] = None,
               actor: str = "", request_id: str = "") -> Dict[str, Any]:
        row = self._require(name_or_id)
        type_row = self._type_of(row)
        if type_row is None:
            raise Conflict(f"The type of credential {row['name']} no longer exists, cannot "
                           f"edit")
        changed_fields: Dict[str, Any] = {}
        if description is not None:
            changed_fields["description"] = description
        if rename:
            rename = rename.strip()
            if not NAME_RE.match(rename):
                raise BadRequest("A credential name may contain only letters, digits, . _ - "
                                 "and must start with a letter or digit (max 64)")
            if rename != row["name"] and self.repos.credentials.get_by_name(
                    rename, scope=self._app_scope()):
                raise Conflict(f"Credential name is taken: {rename}")
            changed_fields["name"] = rename

        secrets_changed: List[str] = []
        if inputs is not None:
            stored, secrets_changed = self._build_inputs(type_row, inputs, row)
            _check_required(type_row["inputs"], stored)
            changed_fields["inputs_json"] = _dump_json(stored)
            if secrets_changed:
                changed_fields["encrypted"] = 1
                changed_fields["key_id"] = crypto.key_id()

        if not changed_fields:
            return self.get(row["id"])
        self.repos.credentials.update(row["id"], **changed_fields)
        self._audit("credential.update", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", ""),
                     "fields": sorted((inputs or {}).keys()),
                     "secrets_changed": sorted(secrets_changed)})
        return self.get(row["id"])

    def delete(self, name_or_id: str, actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        row = self._require(name_or_id)
        self.repos.credentials.delete(row["id"])
        incr("credentials_deleted")
        self._audit("credential.delete", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", "")})
        return {"id": row["id"], "name": row["name"], "deleted": True}

    def stats(self) -> Dict[str, Any]:
        """Counts for the credentials page, all scoped to this application.

        `total` came from the per-application type breakdown while `encrypted` was a global
        `COUNT(*)` across every application, so the page could print "total 0, encrypted 1,
        plaintext -1" (UI-06). Both numbers must answer the same question; the subtraction is
        then a real remainder instead of an artefact.
        """
        counts = self.repos.credentials.counts_by_type_name(self._app_scope())
        total = sum(counts.values())
        encrypted = self.repos.credentials.count_scope(self._app_scope(), encrypted=True)
        # Guard the invariant rather than the display: if a row is encrypted in a way the
        # count above cannot see, the page must not print a negative number.
        encrypted = min(max(encrypted, 0), total)
        return {
            "total": total,
            "encrypted": encrypted,
            "plaintext": max(total - encrypted, 0),
            "by_type": counts,
            "types": len(self.repos.credential_types.list(limit=500)),
            "crypto": self.status(),
        }

    # ================================================================ personal credentials

    #: Personal credentials are the *person's*, not the tenant's: one Jira token follows its
    #: owner across every application they can open. That is why these methods take a user id
    #: and never an application id -- and why an administrator can delete one but never read it.

    def list_for_user(self, user_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        self._require_user(user_id)
        page = self.repos.credentials.page(limit=max(1, min(limit, 500)),
                                           scope=Scope.user(user_id))
        items = page["items"]
        for it in items:
            it["inputs"] = self._public_inputs(it)
            it["expired"] = _is_expired(it)
        return items

    def create_for_user(self, user_id: str, name: Optional[str] = None, type_name: str = "",
                        inputs: Dict[str, Any] = None, description: str = "",
                        expires_at: str = "", actor: str = "",
                        request_id: str = "") -> Dict[str, Any]:
        """Create one personal credential.

        `name` defaults to **the type name**, and that is the only thing the HTTP API ever
        passes: a personal credential is addressed as "my `api` token", so every person's row
        is reachable under the same name and a workflow can declare `user_credentials: [api]`
        without the team agreeing on a spelling. Passing an explicit name stays possible for
        internal callers (migrations, tests) — see `upsert_for_user` for the API path.
        """
        self._require_user(user_id)
        type_row = self._require_type(type_name)
        name = (name or "").strip() or type_row["name"]
        if not NAME_RE.match(name):
            raise BadRequest("A credential name may contain only letters, digits, . _ - and "
                             "must start with a letter or digit (max 64)")
        scope = Scope.user(user_id)
        if self.repos.credentials.get_by_name(name, scope=scope):
            raise Conflict(f"You already have a credential named {name}")
        stored, secret_ids = self._build_inputs(type_row, inputs or {}, None)
        _check_required(type_row["inputs"], stored)
        expiry = _normalize_expiry(expires_at)

        cred_id = _new_id()
        encrypted = bool(secret_ids)
        self.repos.credentials.create(
            cred_id=cred_id, name=name, type_id=type_row["id"],
            type_name=type_row["name"], inputs=stored, encrypted=encrypted,
            key_id=crypto.key_id() if encrypted else "",
            description=description or "", created_by=actor, scope=scope,
            expires_at=expiry)
        incr("user_credentials_created", type=type_row["name"])
        self._audit("credential.user.create", cred_id, "credential", actor, request_id,
                    {"type": type_row["name"], "owner_id": user_id,
                     "fields": sorted((inputs or {}).keys()),
                     "secrets_changed": sorted(secret_ids)},
                    application_id="")
        return self._public_user_row(self._require_user_row(user_id, cred_id))

    def upsert_for_user(self, user_id: str, type_name: str,
                        inputs: Optional[Dict[str, Any]] = None,
                        description: Optional[str] = None,
                        expires_at: Optional[str] = None,
                        actor: str = "", request_id: str = ""
                        ) -> Tuple[Dict[str, Any], bool]:
        """Create this person's credential for `type_name`, or update the row that exists.

        "One credential per person per type" is the whole point of naming them after the type,
        so a second POST for the same type is an update rather than a 409: the person is
        replacing their token, not registering a second identity. Returns `(row, created)` so
        the API can answer 201 vs 200.
        """
        type_row = self._require_type(type_name)
        existing = self.repos.credentials.get_by_name(
            type_row["name"], scope=Scope.user(user_id))
        if existing:
            return self.update_for_user(
                user_id, existing["id"], inputs=inputs,
                # None means "leave it alone"; an empty string from the form means "clear it",
                # which is why the two cases must not be collapsed with `or ""`.
                description=description, expires_at=expires_at,
                actor=actor, request_id=request_id), False
        return self.create_for_user(
            user_id, name=type_row["name"], type_name=type_name, inputs=inputs or {},
            description=description or "", expires_at=expires_at or "",
            actor=actor, request_id=request_id), True

    def update_for_user(self, user_id: str, name_or_id: str,
                        inputs: Optional[Dict[str, Any]] = None,
                        description: Optional[str] = None,
                        expires_at: Optional[str] = None,
                        rename: Optional[str] = None, actor: str = "",
                        request_id: str = "") -> Dict[str, Any]:
        row = self._require_user_row(user_id, name_or_id)
        type_row = self._type_of(row)
        if type_row is None:
            raise Conflict(f"The type of credential {row['name']} no longer exists, cannot "
                           f"edit")
        changed: Dict[str, Any] = {}
        if description is not None:
            changed["description"] = description
        if expires_at is not None:
            changed["expires_at"] = _normalize_expiry(expires_at)
        if rename:
            rename = rename.strip()
            if not NAME_RE.match(rename):
                raise BadRequest("A credential name may contain only letters, digits, . _ - "
                                 "and must start with a letter or digit (max 64)")
            # The name is the type, so renaming is not a supported edit: a row called `jira`
            # of type `api` would be unreachable from `user_credentials: [api]` and would
            # silently break every workflow that references it.
            if rename != row.get("type_name", ""):
                raise BadRequest(
                    f"A personal credential is named after its type and cannot be renamed "
                    f"({row['name']} is a {row.get('type_name', '')} credential); create a "
                    f"credential of another type instead")
            if rename != row["name"]:
                changed["name"] = rename

        secrets_changed: List[str] = []
        if inputs is not None:
            stored, secrets_changed = self._build_inputs(type_row, inputs, row)
            _check_required(type_row["inputs"], stored)
            changed["inputs_json"] = _dump_json(stored)
            if secrets_changed:
                changed["encrypted"] = 1
                changed["key_id"] = crypto.key_id()
        if not changed:
            return self._public_user_row(row)
        self.repos.credentials.update(row["id"], **changed)
        self._audit("credential.user.update", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", ""), "owner_id": user_id,
                     "fields": sorted((inputs or {}).keys()),
                     "secrets_changed": sorted(secrets_changed)},
                    application_id="")
        return self._public_user_row(self._require_user_row(user_id, row["id"]))

    def delete_for_user(self, user_id: str, name_or_id: str, actor: str = "",
                        request_id: str = "") -> Dict[str, Any]:
        row = self._require_user_row(user_id, name_or_id)
        self.repos.credentials.delete(row["id"])
        incr("user_credentials_deleted")
        self._audit("credential.user.delete", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", ""), "owner_id": user_id},
                    application_id="")
        return {"id": row["id"], "name": row["name"], "deleted": True}

    def status_for_user(self, user_id: str, names: List[str]) -> List[Dict[str, Any]]:
        """Pre-run check for the Run dialog: configured / missing / expired, per name."""
        self._require_user(user_id)
        names = _dedupe(names)
        if not names:
            return []
        rows = self.repos.credentials.get_many_by_name(names, scope=Scope.user(user_id))
        out: List[Dict[str, Any]] = []
        for name in names:
            row = rows.get(name)
            out.append({
                "name": name,
                "configured": row is not None,
                "type": (row or {}).get("type_name", ""),
                "expires_at": (row or {}).get("expires_at", ""),
                "expired": _is_expired(row) if row else False,
                "last_used_at": (row or {}).get("last_used_at", ""),
            })
        return out

    def delete_for_person(self, username: str, name: str, actor: str = "",
                          request_id: str = "") -> Dict[str, Any]:
        """Administrator offboarding / leak response: delete, never read.

        There is no reveal path for anybody, and this one deliberately does not grow a GET
        sibling that returns values: "the admin can take the token away" and "the admin can
        see the token" are different powers.
        """
        user = self.repos.users.get_by_username((username or "").strip())
        if not user:
            raise NotFound(f"User not found: {username}")
        row = self._require_user_row(user["id"], name)
        self.repos.credentials.delete(row["id"])
        incr("user_credentials_deleted")
        self._audit("credential.user.delete", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", ""), "owner_id": user["id"],
                     "by": "administrator"}, application_id="")
        return {"id": row["id"], "name": row["name"], "deleted": True}

    @staticmethod
    def _require_user(user_id: str) -> None:
        if not user_id:
            raise BadRequest(
                "Personal credentials belong to a signed-in account; this caller has no "
                "user identity (an operator token or anonymous access cannot own them)")

    def _require_user_row(self, user_id: str, name_or_id: str) -> Dict[str, Any]:
        self._require_user(user_id)
        scope = Scope.user(user_id)
        row = (self.repos.credentials.get(name_or_id, scope=scope)
               or self.repos.credentials.get_by_name(name_or_id, scope=scope))
        if not row:
            raise NotFound(f"Personal credential not found: {name_or_id}")
        return row

    def _public_user_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(row)
        item["inputs"] = self._public_inputs(row)
        item["type"] = self._type_of(row)
        item["expired"] = _is_expired(row)
        return item

    # ================================================================ runtime resolution

    def resolve(self, names: List[str], run_id: str = "",
                target_dir: Optional[Path] = None,
                register: bool = True,
                application_id: Optional[str] = None,
                user_names: Optional[List[str]] = None,
                user_id: str = "", user_label: str = "") -> Resolved:
        """Resolve a set of credential names into env / extra_vars / files ready to inject.

        `names` are application credentials; `user_names` are personal ones, resolved against
        `user_id` (the run's initiator). Both end up in the same `Resolved`, because a step
        does not care where a value came from -- but the lookup never crosses scopes: a name
        declared in `user_credentials` is looked up for that person only, and a missing one
        fails the step instead of falling back to the team's service account.

        This is the only place in the project that sees plaintext (besides rekey). Plaintext is
        never stored: it only goes into memory and 0600 temporary files, and is immediately
        registered with redact for log masking.
        """
        out = Resolved()
        names = _dedupe(names)
        user_names = _dedupe(user_names or [])
        if not names and not user_names:
            return out

        rows = self._load_rows(names, application_id=application_id) if names else {}
        user_rows = (self._load_user_rows(user_names, user_id, user_label)
                     if user_names else {})
        base_dir = Path(target_dir) if target_dir else self.settings.credentials_dir(run_id)
        wrote_any = False
        used_ids: List[str] = []

        for name in names + user_names:
            row = rows.get(name) or user_rows.get(name)
            if row is None:  # pragma: no cover - _load_* already raised
                raise NotFound(f"Credential not found: {name}")
            used_ids.append(row["id"])
            type_row = self._type_of(row)
            if type_row is None:
                raise BadRequest(
                    f"The type {row.get('type_name', '')} of credential {name} no longer exists")
            try:
                values = self._decrypt_inputs(type_row, row)
            except crypto.CredentialCryptoError as exc:
                raise BadRequest(f"Cannot decrypt credential {name}: {exc}") from exc

            for f in type_row["inputs"]["fields"]:
                if f.get("secret") and values.get(f["id"]):
                    out.secrets.append(str(values[f["id"]]))

            # Direct cred reference: {{ cred.<name>.<field> }} reads the plaintext of any field
            # of this credential. Both the original-name key and the underscore alias key are
            # provided, so hyphenated credential names (like demo-api) also work with the dot
            # syntax `{{ cred.demo_api.user }}` (Jinja dot syntax does not support `-`).
            out.cred[row["name"]] = dict(values)
            alias = _cred_alias(row["name"])
            if alias != row["name"]:
                out.cred.setdefault(alias, dict(values))

            # Run the file injector first: env / extra_vars templates may reference
            # af.filename.*
            file_ctx: Dict[str, str] = {}
            spec_files = type_row.get("injectors", {}).get("file") or {}
            for key, tmpl in spec_files.items():
                content = _render(tmpl, values)
                if not content:
                    continue
                if not content.endswith("\n"):
                    content += "\n"      # a PEM key without a trailing newline fails to parse
                path = base_dir / _safe_filename(row["name"], key)
                path.parent.mkdir(parents=True, exist_ok=True)
                _write_secret_file(path, content)
                wrote_any = True
                out.files[key] = str(path)
                file_ctx[key.replace(".", "_")] = str(path)
                file_ctx[key] = str(path)
                env_key = "CLEARFLIGHT_CRED_FILE_" + re.sub(r"[^A-Za-z0-9]", "_", key).upper()
                out.env[env_key] = str(path)

            ctx = dict(values)
            # `clearflight.filename.<key>` is the path of a rendered `file` injector. `tower` is
            # the AWX-compatible alias kept in `_check_injector_refs`; there is no `af` alias.
            ctx["clearflight"] = {"filename": file_ctx}

            for k, v in (type_row.get("injectors", {}).get("env") or {}).items():
                out.env[str(k)] = _render(v, ctx)
            for k, v in (type_row.get("injectors", {}).get("extra_vars") or {}).items():
                out.extra_vars[str(k)] = _render(v, ctx)
            out.used.append(name)

        if register and run_id:
            # force=True: these values come from explicit secret fields, so short values
            # (token/PIN/OTP) must be masked too
            redact.register(run_id, out.secrets, force=True)
        if used_ids:
            # "Last used" is what makes a stale personal token visible before it expires.
            # Best-effort: a failure here must never fail the step.
            self.repos.credentials.touch_used(used_ids)
        if wrote_any:
            out.warnings.append(
                f"{len(out.files)} credential files were written to {base_dir} (0600, removed "
                f"with the run directory when the run ends)")
        return out

    def verify(self, names: List[str], application_id: Optional[str] = None,
               user_names: Optional[List[str]] = None, user_id: str = "",
               user_label: str = "") -> List[str]:
        """Usability pre-check before a run: the name exists + the type still exists + the
        ciphertext decrypts (and a personal credential has not expired).

        No files are written and redact is not registered -- this is only a quick "is it
        usable" judgement.

        `application_id` must be the run's application: credentials are app-scoped, and a
        service instance built for "default" would otherwise report "not found" for a run in
        another application even though the run itself resolves it fine.

        Failure has to come **before the first step**, naming the owner: "jira is personal and
        qa-dev has not configured it" is actionable, while a 401 halfway through a deploy is
        not.
        """
        names = _dedupe(names)
        user_names = _dedupe(user_names or [])
        if not names and not user_names:
            return []
        rows = self._load_rows(names, application_id=application_id) if names else {}
        user_rows = (self._load_user_rows(user_names, user_id, user_label)
                     if user_names else {})
        for name in names + user_names:
            row = rows.get(name) or user_rows.get(name)
            type_row = self._type_of(row)
            if type_row is None:
                raise BadRequest(
                    f"The type {row.get('type_name', '')} of credential {name} no longer exists")
            try:
                self._decrypt_inputs(type_row, row)
            except crypto.CredentialCryptoError as exc:
                raise BadRequest(f"Cannot decrypt credential {name}: {exc}") from exc
        return names + [n for n in user_names if n not in names]

    def _load_rows(self, names: List[str],
                   application_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        rows = self.repos.credentials.get_many_by_name(
            names, scope=Scope.app(application_id or self.application_id))
        missing = [n for n in names if n not in rows]
        if missing:
            raise NotFound(f"Credential not found: {', '.join(missing)}")
        return rows

    def _load_user_rows(self, names: List[str], user_id: str,
                        user_label: str = "") -> Dict[str, Dict[str, Any]]:
        if not user_id:
            raise BadRequest(
                "Personal credentials need a signed-in user, and this run has no user "
                f"identity: {', '.join(names)}. A token, schedule or anonymous run cannot "
                "inherit somebody's personal credential.")
        rows = self.repos.credentials.get_many_by_name(names, scope=Scope.user(user_id))
        missing = [n for n in names if n not in rows]
        if missing:
            who = user_label or user_id
            # A person's rows are named after their type, so the usual cause of "I do have a
            # token!" is a workflow asking for `jira` while the person configured `api`.
            # Naming the rows they do have turns a dead end into one edit.
            hint = ""
            try:
                mine = sorted({r["name"] for r in self.repos.credentials.page(
                    limit=50, scope=Scope.user(user_id))["items"]})
            except Exception:      # pragma: no cover - reporting must not mask the cause
                mine = []
            if mine:
                hint = (f". Personal credentials are named after their type, so yours are: "
                        f"{', '.join(mine)}. Declare one of those in user_credentials, or add "
                        f"a {missing[0]!r} credential type")
            raise NotFound(
                f"Personal credential not configured: {', '.join(missing)} (owner: {who})"
                f"{hint}")
        for name in names:
            _assert_not_expired(rows[name], name)
        return rows

    def reveal(self, name_or_id: str, actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        """Explicitly fetch plaintext. For the CLI / troubleshooting only, and it is audited.

        The API layer does not expose this: once HTTP could return plaintext there would be one
        more path to "take every key with a single token".
        """
        row = self._require(name_or_id)
        type_row = self._type_of(row)
        if type_row is None:
            raise Conflict(f"The type of credential {row['name']} no longer exists")
        try:
            values = self._decrypt_inputs(type_row, row)
        except crypto.CredentialCryptoError as exc:
            raise BadRequest(f"Cannot decrypt credential {row['name']}: {exc}") from exc
        self._audit("credential.reveal", row["id"], "credential", actor, request_id,
                    {"type": row.get("type_name", ""),
                     "fields": sorted(k for k, v in values.items() if v)})
        return values

    def rekey(self, new_key: str, old_key: str, actor: str = "",
              request_id: str = "") -> Dict[str, Any]:
        """Rotate the key: decrypt with old_key, re-encrypt with new_key.

        Both keys are passed explicitly instead of read from the current config -- rotating must
        make it possible to "fit a new lock with the old key", otherwise once the config
        changes the old ciphertext can never be recovered.
        """
        from cryptography.fernet import Fernet

        try:
            Fernet(new_key.encode())
        except Exception as exc:
            raise BadRequest(f"The new key is not a valid Fernet key: {exc}") from exc

        new_id = crypto.key_id_for(new_key)
        ok, skipped, failed = 0, 0, 0
        # Rekey is a deployment-wide operation: every row, whichever application or person
        # holds it. Reading only the default application left other tenants on the old key.
        rows = self.repos.credentials.all_rows(limit=100000)
        for row in rows:
            type_row = self._type_of(row)
            if type_row is None:
                skipped += 1
                continue
            inputs = row.get("inputs") or {}
            touched = False
            for f in type_row["inputs"]["fields"]:
                fid = f["id"]
                if not f.get("secret") or not inputs.get(fid):
                    continue
                raw = inputs[fid]
                if not crypto.is_encrypted(raw):
                    continue                      # plain-mode value, no re-encryption needed
                try:
                    plain = crypto.decrypt_with(raw, old_key)
                    inputs[fid] = crypto.encrypt_with(plain, new_key)
                    touched = True
                except Exception:
                    failed += 1
                    continue
            if touched:
                self.repos.credentials.update(
                    row["id"], inputs_json=_dump_json(inputs), key_id=new_id)
                ok += 1
        self._audit("credential.rekey", "", "credential", actor, request_id,
                    {"re_encrypted": ok, "skipped": skipped, "failed": failed,
                     "new_key_id": new_id})
        return {"re_encrypted": ok, "skipped": skipped, "failed": failed,
                "new_key_id": new_id}

    # ================================================================ internals

    def _require(self, name_or_id: str) -> Dict[str, Any]:
        # The scope filter is in SQL: another tenant's row (or somebody's personal row) simply
        # does not match, so the ID cannot be used to probe what exists elsewhere and read /
        # update / delete all fail the same way.
        row = (self.repos.credentials.get(name_or_id, scope=self._app_scope())
               or self.repos.credentials.get_by_name(name_or_id, scope=self._app_scope()))
        if not row:
            raise NotFound(f"Credential not found: {name_or_id}")
        return row

    def _require_type(self, name_or_id: str) -> Dict[str, Any]:
        row = (self.repos.credential_types.get(name_or_id)
               or self.repos.credential_types.get_by_name(name_or_id))
        if not row:
            raise NotFound(f"Credential type not found: {name_or_id}")
        return row

    def _type_of(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if row.get("type_id"):
            t = self.repos.credential_types.get(row["type_id"])
            if t:
                return t
        if row.get("type_name"):
            return self.repos.credential_types.get_by_name(row["type_name"])
        return None

    def _build_inputs(self, type_row: Dict[str, Any], incoming: Dict[str, Any],
                      existing: Optional[Dict[str, Any]]
                      ) -> Tuple[Dict[str, Any], set]:
        """Inputs -> stored form. Secret fields are encrypted; `$encrypted$` means "keep the
        existing value"."""
        declared = {f["id"]: f for f in type_row["inputs"]["fields"]}
        # P1-1: when encryption is unavailable, refuse to write types containing secret fields
        # (read-only degradation, no silent plaintext)
        if any(bool(spec.get("secret")) for spec in declared.values()):
            _require_crypto_writable()
        unknown = [k for k in incoming if k not in declared]
        if unknown:
            raise BadRequest(
                f"Type {type_row['name']} has no such fields: {', '.join(sorted(unknown))}")

        old = (existing or {}).get("inputs") or {}
        stored: Dict[str, Any] = {}
        secrets_changed: set = set()

        for fid, spec in declared.items():
            is_secret = bool(spec.get("secret"))
            if fid in incoming:
                value = incoming[fid]
                # The placeholder means "I did not change this value", but it is still
                # re-wrapped with the current key below
                if is_secret and value == PLACEHOLDER:
                    stored[fid] = self._reenc(old.get(fid, ""), existing)
                    continue
                if value is None:
                    stored[fid] = ""
                elif isinstance(value, bool):
                    stored[fid] = value
                else:
                    stored[fid] = _validate_field(spec, value)
                if is_secret:
                    secrets_changed.add(fid)
                    stored[fid] = crypto.encrypt(stored[fid]) if stored[fid] else ""
                continue

            if existing is not None:
                # Partial update: untouched fields keep their value; secret fields are
                # re-wrapped along the way, preserving the invariant "one credential row maps
                # to exactly one key_id"
                stored[fid] = (self._reenc(old.get(fid, ""), existing) if is_secret
                               else old.get(fid, ""))
                continue
            stored[fid] = _validate_field(spec, spec.get("default", ""))
            if is_secret:
                secrets_changed.add(fid)
                stored[fid] = crypto.encrypt(stored[fid]) if stored[fid] else ""
        return stored, secrets_changed

    def _reenc(self, raw: Any, row: Optional[Dict[str, Any]]) -> str:
        """Re-wrap an existing secret value with the current key (keeps key_id single on
        update)."""
        if not raw:
            return ""
        try:
            return crypto.encrypt(crypto.decrypt(raw, (row or {}).get("key_id", "")))
        except crypto.CredentialCryptoError as exc:
            raise BadRequest(
                f"Cannot re-wrap the existing ciphertext with the current key: {exc}. Start "
                "with the original key before editing (see docs/UPGRADE.md)") from exc

    def _decrypt_inputs(self, type_row: Dict[str, Any],
                        row: Dict[str, Any]) -> Dict[str, Any]:
        """Stored form -> plaintext (in memory only)."""
        inputs = row.get("inputs") or {}
        out: Dict[str, Any] = {}
        for f in type_row["inputs"]["fields"]:
            fid = f["id"]
            raw = inputs.get(fid, "")
            if f.get("secret") and raw:
                raw = crypto.decrypt(raw, row.get("key_id", ""))
            out[fid] = "" if raw is None else raw
        return out

    def _public_inputs(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """External form: every secret field becomes the placeholder, plaintext never appears
        in an API response."""
        type_row = self._type_of(row)
        inputs = row.get("inputs") or {}
        if type_row is None:
            # The type was deleted: we cannot tell which fields are secret, so mask everything
            return {k: (PLACEHOLDER if v else "") for k, v in inputs.items()}
        out: Dict[str, Any] = {}
        for f in type_row["inputs"]["fields"]:
            fid = f["id"]
            value = inputs.get(fid, "")
            out[fid] = (PLACEHOLDER if value else "") if f.get("secret") else value
        return out

    def _audit(self, action: str, target_id: str, target_type: str, actor: str,
               request_id: str, details: Dict[str, Any],
               application_id: Optional[str] = None) -> None:
        # application_id must be passed explicitly: `record()` defaults to "default", so
        # credential changes made by other applications would all pile up under default
        # (visible after filtering the audit page by application). A personal credential
        # passes "" -- it is not any tenant's row.
        self.repos.audit.record(
            action=action, actor=actor, request_id=request_id,
            target_type=target_type, target_id=target_id,
            application_id=self.application_id if application_id is None else application_id,
            details=details)


# ---------------------------------------------------------------- helpers


def _new_id() -> str:
    import uuid

    return uuid.uuid4().hex[:12]


def _normalize_expiry(value: str) -> str:
    """Accept `YYYY-MM-DD` (what the date input sends) or a full ISO timestamp; store a date.

    An expiry is a warning, not a lock: a token that still works past its stated date is a
    credential the person forgot to update, and refusing to run would be worse than naming it.
    """
    from datetime import date

    text = (value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise BadRequest(f"Expiry must be a date (YYYY-MM-DD), got {value!r}") from exc


def _is_expired(row: Optional[Dict[str, Any]]) -> bool:
    from datetime import date

    raw = (row or {}).get("expires_at") or ""
    if not raw:
        return False
    try:
        return date.fromisoformat(str(raw)[:10]) < date.today()
    except ValueError:
        return False


def _assert_not_expired(row: Dict[str, Any], name: str) -> None:
    if _is_expired(row):
        raise BadRequest(
            f"Personal credential {name} expired on {row.get('expires_at')}; update it before "
            "starting another run")


def _dump_json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)


def _dedupe(names: List[str]) -> List[str]:
    out: List[str] = []
    for n in names or []:
        n = str(n).strip()
        if n and n not in out:
            out.append(n)
    return out


def _render(tmpl: Any, ctx: Dict[str, Any]) -> str:
    """Render an injector template.

    Deliberately no "scalar restoration" (templating.render_value would turn "0123" into 123):
    credential values must stay exactly as strings, otherwise leading zeros in a password or a
    purely numeric token would be silently altered.
    """
    if tmpl is None:
        return ""
    if not isinstance(tmpl, str):
        return str(tmpl)
    if "{{" not in tmpl and "{%" not in tmpl:
        return tmpl
    try:
        return ENV.from_string(tmpl).render(**ctx)
    except Exception as exc:
        raise BadRequest(f"Failed to render the injector template `{tmpl}`: {exc}") from exc


def _validate_field(spec: Dict[str, Any], value: Any) -> Any:
    ftype = spec.get("type") or "string"
    if ftype == "boolean":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on", "y", "t")
    if ftype in ("number", "integer"):
        try:
            return int(value) if ftype == "integer" else float(value)
        except (TypeError, ValueError) as exc:
            raise BadRequest(f"Field {spec['id']} requires a number, got {value!r}") from exc
    text = "" if value is None else str(value)
    choices = spec.get("choices") or []
    if choices and text and text not in choices:
        raise BadRequest(
            f"Field {spec['id']} must be one of {', '.join(map(str, choices))}")
    return text


def _normalize_inputs(inputs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    inputs = inputs or {}
    raw_fields = inputs.get("fields") or []
    if not isinstance(raw_fields, list):
        raise BadRequest("inputs.fields must be a list")
    fields: List[Dict[str, Any]] = []
    seen: set = set()
    for f in raw_fields:
        if not isinstance(f, dict) or not f.get("id"):
            raise BadRequest("Every item of inputs.fields must be an object with an id")
        fid = str(f["id"]).strip()
        if not FIELD_ID_RE.match(fid):
            raise BadRequest(
                f"Invalid field id `{fid}`: only letters, digits and underscores, and it must "
                "not start with a digit (it is referenced as a Jinja variable name inside "
                "injectors)")
        if fid in seen:
            raise BadRequest(f"Duplicate field id: {fid}")
        seen.add(fid)
        ftype = str(f.get("type") or "string")
        if ftype not in FIELD_TYPES:
            raise BadRequest(f"Field {fid} type must be one of {', '.join(FIELD_TYPES)}")
        if ftype == "choice" and not (f.get("choices") or []):
            raise BadRequest(f"Field {fid} is a choice and must provide choices")
        item = {
            "id": fid,
            "type": ftype,
            "label": str(f.get("label") or fid),
            "secret": bool(f.get("secret")),
        }
        for opt in ("help_text", "multiline", "choices", "default", "placeholder"):
            if f.get(opt) is not None:
                item[opt] = f[opt]
        fields.append(item)

    required = inputs.get("required") or []
    if not isinstance(required, list):
        raise BadRequest("inputs.required must be a list")
    bad = [r for r in required if r not in seen]
    if bad:
        raise BadRequest(f"required references unknown fields: {', '.join(map(str, bad))}")
    return {"fields": fields, "required": [str(r) for r in required]}


def _normalize_injectors(injectors: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    injectors = injectors or {}
    if not isinstance(injectors, dict):
        raise BadRequest("injectors must be an object")
    out: Dict[str, Any] = {}
    for section in ("env", "extra_vars", "file"):
        block = injectors.get(section) or {}
        if not isinstance(block, dict):
            raise BadRequest(f"injectors.{section} must be an object")
        if block:
            out[section] = {str(k): ("" if v is None else v) for k, v in block.items()}
    unknown = [k for k in injectors if k not in ("env", "extra_vars", "file")]
    if unknown:
        raise BadRequest(
            f"injectors only supports env / extra_vars / file, got: "
            f"{', '.join(sorted(unknown))}")
    return out


def _check_injector_refs(injectors: Dict[str, Any], inputs: Dict[str, Any]) -> None:
    """Referencing a nonexistent field in an injector is a common typo; report it here instead
    of letting it silently become an empty string at runtime."""
    known = {f["id"] for f in inputs["fields"]}
    for section in ("env", "extra_vars", "file"):
        for tmpl in (injectors.get(section) or {}).values():
            if not isinstance(tmpl, str):
                continue
            for ref in re.findall(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)", tmpl):
                if ref in ("clearflight", "tower"):
                    continue
                if ref not in known:
                    raise BadRequest(
                        f"injectors.{section} references an undefined field `{ref}` "
                        f"(available fields: {', '.join(sorted(known))})")


def _check_required(inputs: Dict[str, Any], stored: Dict[str, Any]) -> None:
    missing = [r for r in (inputs.get("required") or [])
               if not stored.get(r)]
    if missing:
        raise BadRequest(f"Missing required fields: {', '.join(missing)}")


def _cred_alias(name: str) -> str:
    """Jinja dot-syntax alias of a credential name: characters invalid in an identifier
    (including `-`) become underscores.

    `demo-api` -> `demo_api`, so `{{ cred.demo_api.user }}` resolves; the original-name key is
    still kept for exact references via `{{ cred['demo-api'].user }}`.
    """
    return re.sub(r"[^A-Za-z0-9_]", "_", name or "")


def _safe_filename(cred_name: str, key: str) -> str:
    raw = f"{cred_name}__{key}"
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)[:120]


def _write_secret_file(path: Path, content: str) -> None:
    """Write with 0600: a private key file must never be readable by other users on the
    machine."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
