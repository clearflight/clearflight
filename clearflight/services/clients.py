"""Application API clients: issue credentials, exchange tokens, rotate and revoke.

One line of semantics: **holding the client_secret is equivalent to being an administrator
of that application**.

So every write operation here requires the application's admin, the secret appears only once
in the create / rotate response, and only its sha256 is kept in the database; revocation takes
effect immediately (token validation re-checks the client state).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Forbidden, NotFound, ServiceUnavailable

_log = get_logger("clearflight.services.clients")

CLIENT_PREFIX = "cid_"
SECRET_PREFIX = "cs_"
NAME_MAX = 64
#: How many unrevoked clients a single application may keep -- prevents scripts from
#: flooding the screen
MAX_CLIENTS_PER_APP = 20


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _hint(secret: str) -> str:
    """Keep only the first 6 characters: enough to tell "which key is this" in a list,
    not enough to guess."""
    return secret[:6]


def _new_id() -> str:
    return CLIENT_PREFIX + secrets.token_hex(12)


def _new_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


class ClientService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()

    # ------------------------------------------------------------ management

    def list(self, application_id: str) -> List[Dict[str, Any]]:
        rows = self.repos.clients.list_by_app(application_id)
        return [self._public(r) for r in rows]

    def create(self, application_id: str, name: str = "", actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        # The application must exist. Without this check the endpoint happily minted a
        # credential for any id the caller typed: the secret could never be used (the
        # tenant check rejects an unknown application), but it stayed in the table as a
        # row nobody could explain -- and a "create" that returns 201 is a promise.
        if not self.repos.applications.get(application_id):
            raise NotFound(f"Application not found: {application_id}")
        existing = self.repos.clients.list_by_app(application_id)
        if len(existing) >= MAX_CLIENTS_PER_APP:
            raise BadRequest(
                f"An application can have at most {MAX_CLIENTS_PER_APP} clients, "
                f"revoke unused ones first")

        client_id = _new_id()
        secret = _new_secret()
        name = (name or "").strip()[:NAME_MAX]
        self.repos.clients.create(client_id, application_id, name,
                                  _hash(secret), _hint(secret), created_by=actor)
        self._audit("client.create", application_id, client_id, actor, request_id,
                    {"name": name, "hint": _hint(secret)})
        _log.info("Application %s created API client %s (%s)", application_id, client_id,
                  name or "-")
        row = self.repos.clients.get(client_id) or {}
        return {**self._public(row), "client_secret": secret,
                "message": "client_secret is shown only once, save it now"}

    def rotate(self, application_id: str, client_id: str, actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        """Issue a new secret; the old one stops working at once (tokens are unaffected and
        live at most 1 hour)."""
        row = self._require(application_id, client_id)
        secret = _new_secret()
        self.repos.clients.set_secret(client_id, _hash(secret), _hint(secret))
        self._audit("client.rotate", application_id, client_id, actor, request_id,
                    {"hint": _hint(secret)})
        return {**self._public(dict(row, secret_hint=_hint(secret), revoked_at="")),
                "client_secret": secret,
                "message": "The old secret has been invalidated; the new secret is shown "
                           "only once"}

    def revoke(self, application_id: str, client_id: str, actor: str = "",
               request_id: str = "") -> Dict[str, Any]:
        row = self._require(application_id, client_id)
        self.repos.clients.revoke(client_id)
        self._audit("client.revoke", application_id, client_id, actor, request_id,
                    {"name": row.get("name") or ""})
        _log.info("Application %s revoked API client %s", application_id, client_id)
        return {"client_id": client_id, "revoked": True}

    # ------------------------------------------------------------ authentication

    def issue_token(self, client_id: str, client_secret: str,
                    ttl: int = 3600) -> Dict[str, Any]:
        """Exchange client_id + secret for a short-lived token.

        Every failure reports the same message: distinguishing "unknown id" from "wrong
        secret" would amount to handing out an enumeration endpoint.
        """
        from ..core import client_token

        row = self.repos.clients.get((client_id or "").strip())
        bad = Forbidden("client_id or client_secret is incorrect",
                        details={"code": "invalid_client"})
        if not row or row.get("revoked_at"):
            raise bad
        if not hmac.compare_digest(str(row.get("secret_hash") or ""),
                                   _hash((client_secret or "").strip())):
            raise bad
        self.repos.clients.touch(client_id)
        try:
            token = client_token.issue(client_id, row["application_id"], ttl=ttl)
        except client_token.ClientTokenUnavailable as exc:
            raise ServiceUnavailable(str(exc)) from exc
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": max(int(ttl), 60),
            "application_id": row["application_id"],
            "client_id": client_id,
        }

    def resolve_token(self, token: str) -> Optional[Dict[str, Any]]:
        """Validate the token and re-check that the client is still valid (revocation must
        take effect immediately)."""
        from ..core import client_token

        payload = client_token.verify(token)
        if not payload:
            return None
        row = self.repos.clients.get(payload["cid"])
        if not row or row.get("revoked_at"):
            return None
        if row.get("application_id") != payload.get("app"):
            return None
        return {"client_id": payload["cid"], "application_id": payload["app"],
                "name": row.get("name") or ""}

    # ------------------------------------------------------------ internals

    def _require(self, application_id: str, client_id: str) -> Dict[str, Any]:
        row = self.repos.clients.get(client_id)
        if not row or row.get("application_id") != application_id:
            raise NotFound(f"Client not found: {client_id}")
        return row

    @staticmethod
    def _public(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "client_id": row.get("id") or "",
            "name": row.get("name") or "",
            "secret_hint": row.get("secret_hint") or "",
            "created_at": row.get("created_at") or "",
            "created_by": row.get("created_by") or "",
            "last_used_at": row.get("last_used_at") or "",
            "revoked": bool(row.get("revoked_at")),
        }

    def _audit(self, action: str, app_id: str, client_id: str, actor: str,
               request_id: str, details: Dict[str, Any]) -> None:
        try:
            self.repos.audit.record(
                action=action, actor=actor, request_id=request_id,
                target_type="application_client", target_id=client_id,
                application_id=app_id, details=details)
        except Exception as exc:      # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)
