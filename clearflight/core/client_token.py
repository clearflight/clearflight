"""Access tokens for application API clients (stateless HMAC).

Format: `cfc1.<base64url(payload)>.<base64url(signature)>`

payload = `{"cid": <client_id>, "app": <application_id>, "exp": <unix seconds>}`

Why no JWT library: we only need "issue + verify signature + expiry", one HMAC is
enough and it is one dependency less; it is also stateless, so no expired sessions to
clean up.

The signing key is independent of the credential master key. It is read from
`CLEARFLIGHT_CLIENT_TOKEN_KEY` or `<data_dir>/client_token.key`, and generated there on first
use when neither exists -- so a missing credential key (plain mode) never degrades the token
signature to a public constant. Rotating it invalidates all issued tokens; they only live 1
hour, so reissuing once is enough, and the payoff is "no extra session table".
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any, Dict, Optional

PREFIX = "cfc1"
DEFAULT_TTL = 3600


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


_TOKEN_KEY_CACHE: Dict[str, str] = {}
_TOKEN_KEY_LOCK = threading.Lock()


class ClientTokenUnavailable(Exception):
    """No client-token signing key could be resolved.

    Defensive only: the loader generates a key when none is configured, so a normal
    process never raises this. It exists so that "no key" fails closed instead of
    silently signing with a constant.
    """


def _load_token_key() -> str:
    """Resolve the client-token signing key: env -> file -> generated (persisted 0600).

    Unlike the credential key there is no plain-mode fallback and no dependency on
    `cryptography`: the key is random bytes used as an HMAC secret, so it can always be
    produced with the standard library. The result is cached for the process lifetime.
    """
    if "key" in _TOKEN_KEY_CACHE:
        return _TOKEN_KEY_CACHE["key"]

    with _TOKEN_KEY_LOCK:
        if "key" in _TOKEN_KEY_CACHE:
            return _TOKEN_KEY_CACHE["key"]

        from .config import get_settings

        s = get_settings()
        raw = (s.client_token_key or "").strip()
        if raw:
            _TOKEN_KEY_CACHE["key"] = raw
            return raw

        path = s.client_token_key_path
        if path.exists():
            try:
                raw = path.read_text(encoding="utf-8").strip()
            except OSError:
                raw = ""
            if raw:
                _TOKEN_KEY_CACHE["key"] = raw
                return raw

        key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                # Another thread/process created the file first; adopt its key so issued
                # tokens stay verifiable across every caller in this process.
                key = path.read_text(encoding="utf-8").strip()
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(key)
        except OSError:
            # Read-only filesystem: the in-memory key still signs for this process; tokens
            # issued now become invalid on restart, which is safe, just inconvenient.
            pass
        _TOKEN_KEY_CACHE["key"] = key
        return key


def reset_token_key_cache() -> None:
    """Clear the key cache (tests / an explicit key change)."""
    _TOKEN_KEY_CACHE.clear()


def key_source() -> str:
    """Where the signing key comes from -- `env`, `file`, or `generated`.

    Read-only on purpose: the boot handshake calls it, and a health check must not create the
    key as a side effect. `generated` means nothing is configured, so every process invents its
    own key on first use -- correct for a single instance, and the reason two replicas that do
    not share `<data_dir>` reject each other's tokens.
    """
    from .config import get_settings

    s = get_settings()
    if (s.client_token_key or "").strip():
        return "env"
    try:
        path = s.client_token_key_path
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return "file"
    except OSError:
        pass
    return "generated"


def _key() -> bytes:
    raw = _load_token_key()
    if not raw:
        raise ClientTokenUnavailable(
            "No client-token signing key is configured and one could not be generated")
    return hashlib.sha256((PREFIX + ":" + raw).encode("utf-8")).digest()


def _sign(body: str) -> str:
    return _b64(hmac.new(_key(), body.encode("ascii"), hashlib.sha256).digest())


def issue(client_id: str, application_id: str, ttl: int = DEFAULT_TTL) -> str:
    payload = {"cid": client_id, "app": application_id,
               "exp": int(time.time()) + max(int(ttl), 60)}
    body = f"{PREFIX}.{_b64(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    return f"{body}.{_sign(body)}"


def verify(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature and expiry and return the payload; None if any step fails."""
    parts = (token or "").split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        return None
    body = f"{parts[0]}.{parts[1]}"
    try:
        expected = _sign(body)
    except ClientTokenUnavailable:
        return None
    if not hmac.compare_digest(expected, parts[2]):
        return None
    try:
        payload = json.loads(_unb64(parts[1]))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return None
    if exp < int(time.time()):
        return None
    if not payload.get("cid") or not payload.get("app"):
        return None
    return payload
