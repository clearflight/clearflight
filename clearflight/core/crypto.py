"""Credential encryption at rest (Fernet), with an optional dependency and fallback.

Design notes:
- **Optional dependency**: mirrors the backend_ansible pattern (`_CACHE` +
  `available()` + `reason()` + `version()`). If cryptography is missing or no key
  is available -> degrade to plain mode (**read-only**: legacy plaintext can be read
  but secret field writes are rejected by the service layer); startup is not
  refused but an ERROR is logged (P1-1).
- **Four key sources** (so multiple processes / replicas agree):
  1. `CLEARFLIGHT_SECRET_KEY` is a valid Fernet key -> use it directly (v1 ciphertext format)
  2. `CLEARFLIGHT_SECRET_KEY` is an arbitrary passphrase -> derive with PBKDF2-HMAC-SHA256
  3. Neither, but `<data_dir>/secret.key` exists -> read it (0600). If it exists but is
     not a valid Fernet key, startup is **refused**: overwriting it would silently make
     every stored credential undecryptable
  4. Neither -> generate one and write `<data_dir>/secret.key`. If the write fails the
     key stays in memory only (`source=ephemeral`): this process works, but a restart
     makes everything encrypted now unreadable. This is not a fallback to plaintext.
- **Passphrase-derived ciphertext format v2** (P1-1): `$encrypted$v2$<salt_b64url>$<fernet_token>`,
  **each value gets its own random salt** (replacing v1's global fixed salt); the salt
  is stored with the ciphertext, so any replica with the same passphrase can decrypt.
  Legacy v1 ciphertext (`$encrypted$<token>`, fixed-salt derivation) remains readable
  and is upgraded to v2 on write.
- **Loud error after a key change**: each credential row stores `key_id` (key/passphrase
  fingerprint); on decryption a mismatch raises `CredentialKeyMismatch` instead of an
  opaque Fernet exception.
- Ciphertext always carries the `$encrypted$` prefix; values without it are treated as
  plaintext and returned as-is, so plain and fernet mode data can coexist.
"""
from __future__ import annotations

import base64
import hashlib
import os
import threading
from typing import Any, Dict, Optional

from ..core.config import Settings, get_settings

PREFIX = "$encrypted$"
V2_PREFIX = "$encrypted$v2$"

_SALT_V1 = b"clearflight.fernet.v1"   # v1 fixed salt (only for decrypting old ciphertext)
_SALT_V2_LEN = 16                      # v2 per-value random salt length
_KDF_ROUNDS = 200_000

_CACHE: Dict[str, Any] = {}
_KEY_CACHE: Dict[str, Any] = {}
_KEY_LOCK = threading.Lock()


class CredentialCryptoError(Exception):
    """Credential encryption or decryption failed."""


class CredentialKeyMismatch(CredentialCryptoError):
    """The current key differs from the key used for encryption (different key_id)."""


# ---------------------------------------------------------------- optional dependency detection

def available() -> bool:
    """Whether cryptography is available."""
    if "ok" in _CACHE:
        return bool(_CACHE["ok"])
    ok = False
    reason = ""
    try:
        from cryptography.fernet import Fernet  # noqa: F401
        ok = True
    except Exception as exc:  # pragma: no cover - depends on the environment
        reason = f"cryptography unavailable: {exc}"
    _CACHE["ok"] = ok
    _CACHE["reason"] = reason
    return ok


def reason() -> str:
    """Reason it is unavailable (empty string when available)."""
    available()
    if _CACHE["ok"]:
        return ""
    return str(_CACHE.get("reason", "")) or "cryptography unavailable"


def version() -> str:
    try:
        from importlib.metadata import version as _v
        return f"cryptography {_v('cryptography')}"
    except Exception:
        return "unknown"


def reset_cache() -> None:
    """Clear the caches (after tests / a key change)."""
    _CACHE.clear()
    _KEY_CACHE.clear()


# ---------------------------------------------------------------- keys

def _as_fernet_key(raw: str) -> Optional[str]:
    """Return raw when it is itself a valid Fernet key, otherwise None."""
    if not raw:
        return None
    try:
        from cryptography.fernet import Fernet
        Fernet(raw.encode())
        return raw
    except Exception:
        return None


def _derive_v1(passphrase: str) -> str:
    """Passphrase -> Fernet key (v1: fixed salt). Only reads old ciphertext, never writes."""
    raw = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), _SALT_V1, _KDF_ROUNDS, 32)
    return base64.urlsafe_b64encode(raw).decode()


def _derive_v2(passphrase: str, salt: bytes) -> str:
    """Passphrase + random salt -> Fernet key (v2: per-value salt)."""
    raw = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, _KDF_ROUNDS, 32)
    return base64.urlsafe_b64encode(raw).decode()


def _read_key_file(path) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def _write_key_file(path, key: str, overwrite: bool = False) -> bool:
    # 0600: other users on the same host must not be able to read the key file.
    # O_EXCL by default so two callers racing to create the file cannot overwrite each
    # other's key (the loser re-reads the winner's); `overwrite` restores the old
    # truncate-and-replace behaviour for an explicit rekey.
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(key)
    return True


def _load_key(settings: Optional[Settings] = None) -> Dict[str, Any]:
    """Resolve the current key; on failure returns {"key": "", "source": "", "reason": ...}."""
    if "key" in _KEY_CACHE:
        return _KEY_CACHE  # type: ignore[return-value]

    with _KEY_LOCK:
        return _load_key_locked(settings)


def _load_key_locked(settings: Optional[Settings] = None) -> Dict[str, Any]:
    """Body of _load_key, always under _KEY_LOCK (double-checked by the caller)."""
    if "key" in _KEY_CACHE:
        return _KEY_CACHE  # type: ignore[return-value]

    s = settings or get_settings()
    out: Dict[str, Any] = {"key": "", "source": "", "reason": ""}

    if not available():
        out["reason"] = reason()
        _KEY_CACHE.update(out)
        return _KEY_CACHE  # type: ignore[return-value]

    raw = (s.secret_key or "").strip()
    if raw:
        direct = _as_fernet_key(raw)
        if direct:
            out.update(key=direct, source="env")
            _KEY_CACHE.update(out)
            return _KEY_CACHE  # type: ignore[return-value]
        # Passphrase source: keep `key` as the v1 derivation (for old ciphertext /
        # current_key compatibility); passphrase is used to write v2
        out.update(key=_derive_v1(raw), source="env-passphrase", passphrase=raw)
        _KEY_CACHE.update(out)
        return _KEY_CACHE  # type: ignore[return-value]

    path = s.secret_key_path
    if path.exists():
        # The file exists but cannot be used. Generating a new key here would overwrite it
        # and make every credential encrypted with the old one permanently undecryptable,
        # silently. Refuse instead: the operator restores the file or accepts losing it.
        try:
            k = _read_key_file(path)
        except OSError as exc:
            raise CredentialCryptoError(
                f"Cannot read the credential key file {path}: {exc}") from exc
        if not _as_fernet_key(k):
            raise CredentialCryptoError(
                f"{path} does not contain a valid Fernet key. Refusing to replace it: "
                "a new key would make every stored credential undecryptable. "
                "Restore it from backup, or delete it and re-enter the credentials.")
        out.update(key=k, source="file")
        _KEY_CACHE.update(out)
        return _KEY_CACHE  # type: ignore[return-value]

    # Nothing configured -> generate one and persist it (set CLEARFLIGHT_SECRET_KEY explicitly
    # for multi-replica deployments)
    try:
        from cryptography.fernet import Fernet
        k = Fernet.generate_key().decode()
    except Exception as exc:
        out["reason"] = out["reason"] or f"Failed to generate key: {exc}"
        _KEY_CACHE.update(out)
        return _KEY_CACHE  # type: ignore[return-value]

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not _write_key_file(path, k):
            # Another thread/process created the file first; adopt its key so every caller
            # in this process converges on one key instead of splitting on two.
            k = _read_key_file(path)
        out.update(key=k, source="generated")
    except Exception as exc:
        # Read-only filesystem: this process can still encrypt and decrypt, but a restart
        # generates a different key -> anything encrypted now is unreadable afterwards.
        # This is NOT a fallback to plaintext.
        out.update(key=k, source="ephemeral",
                   reason=f"Key could not be persisted ({exc}); ciphertext written now will be "
                          "unreadable after a restart")
    _KEY_CACHE.update(out)
    return _KEY_CACHE  # type: ignore[return-value]


def key_id_for(key: str) -> str:
    """Fingerprint of any key/passphrase (used by rekey: compute the old and new ids).

    Fernet key -> first 12 chars of sha256 (v1 semantics, compatible with stored rows);
    passphrase -> `p:` + first 10 chars of sha256.
    """
    if not key:
        return ""
    if _as_fernet_key(key):
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return "p:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def key_id() -> str:
    """Current "write" fingerprint; empty string means plain mode. A passphrase source
    reports the passphrase fingerprint (the key_id of v2 rows)."""
    info = _load_key()
    if info.get("passphrase"):
        return key_id_for(info["passphrase"])
    return key_id_for(info.get("key") or "")


def mode() -> str:
    return "fernet" if _load_key().get("key") else "plain"


def current_key() -> str:
    """Raw text of the effective Fernet key (default for rekey's --old-key). Empty = plain mode."""
    return str(_load_key().get("key") or "")


def verify_key_file(settings: Optional[Settings] = None) -> None:
    """Fail fast at startup when a key file exists but cannot be used.

    Only checks the file path; an explicit CLEARFLIGHT_SECRET_KEY always wins and is not validated
    here. Raises CredentialCryptoError so bootstrap refuses to start instead of letting
    the service come up with credentials that can never be decrypted.
    """
    s = settings or get_settings()
    if (s.secret_key or "").strip():
        return
    path = s.secret_key_path
    if not path.exists():
        return
    try:
        k = _read_key_file(path)
    except OSError as exc:
        raise CredentialCryptoError(
            f"Cannot read the credential key file {path}: {exc}") from exc
    if not _as_fernet_key(k):
        raise CredentialCryptoError(
            f"{path} does not contain a valid Fernet key. Refusing to start: a new key "
            "would make every stored credential undecryptable. Restore it from backup, "
            "or delete it and re-enter the credentials.")


def status() -> Dict[str, Any]:
    try:
        info = _load_key()
    except CredentialCryptoError as exc:
        # Health still answers, but reports the problem instead of masking it
        return {"enabled": False, "mode": "error", "key_id": "", "key_source": "",
                "kdf": "", "writable": False, "reason": str(exc),
                "library": version() if available() else ""}
    return {
        "enabled": mode() == "fernet",
        "mode": mode(),
        "key_id": key_id(),
        "key_source": info.get("source", ""),
        "kdf": ("v2-random-salt" if info.get("passphrase")
                else ("v1-static-salt" if info.get("key") else "")),
        "writable": mode() == "fernet",
        "reason": info.get("reason", ""),
        "library": version() if available() else "",
    }


def generate_key() -> str:
    """Generate a new Fernet key (used when rotating CLEARFLIGHT_SECRET_KEY)."""
    if not available():
        raise CredentialCryptoError(f"Unable to generate key: {reason()}")
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode()


def write_key(key: str, settings: Optional[Settings] = None, force: bool = False) -> str:
    """Write key to <data_dir>/secret.key and return the path."""
    s = settings or get_settings()
    path = s.secret_key_path
    if path.exists() and not force:
        raise CredentialCryptoError(
            f"{path} already exists; use --force to overwrite (old ciphertext will break)")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_key_file(path, key, overwrite=True)
    return str(path)


# ---------------------------------------------------------------- encryption / decryption

def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def is_v2(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(V2_PREFIX)


def _encrypt_v2(value: Any, passphrase: str) -> str:
    """Passphrase-source encryption: random salt per value,
    format `$encrypted$v2$<salt_b64>$<token>`."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text:
        return text
    from cryptography.fernet import Fernet
    salt = os.urandom(_SALT_V2_LEN)
    key = _derive_v2(passphrase, salt)
    token = Fernet(key).encrypt(text.encode("utf-8")).decode()
    return V2_PREFIX + base64.urlsafe_b64encode(salt).decode() + "$" + token


def _decrypt_v2(value: str, passphrase: str) -> str:
    """v2 ciphertext -> plaintext: the salt comes from the ciphertext itself, so any
    replica holding the passphrase can decrypt."""
    rest = value[len(V2_PREFIX):]
    salt_b64, sep, token = rest.partition("$")
    if not sep or not salt_b64 or not token:
        raise CredentialCryptoError("Corrupt v2 ciphertext format")
    from cryptography.fernet import Fernet, InvalidToken
    try:
        salt = base64.urlsafe_b64decode(salt_b64.encode())
        key = _derive_v2(passphrase, salt)
        return Fernet(key).decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise CredentialKeyMismatch(
            "Decryption failed: passphrase differs from the one used to encrypt") from exc
    except CredentialCryptoError:
        raise
    except Exception as exc:
        raise CredentialCryptoError(f"Decryption failed: {exc}") from exc


def encrypt_with(value: Any, key: str) -> str:
    """Encrypt with the given key/passphrase (used by rekey). Empty key = plain mode,
    returned as-is.

    A valid Fernet key -> v1 format; otherwise treated as a passphrase -> v2 format
    (random salt).
    """
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text or not key:
        return text
    if not _as_fernet_key(key):
        return _encrypt_v2(text, key)
    from cryptography.fernet import Fernet
    try:
        return PREFIX + Fernet(key).encrypt(text.encode("utf-8")).decode()
    except Exception as exc:
        raise CredentialCryptoError(f"Encryption failed: {exc}") from exc


def decrypt_with(value: Any, key: str) -> str:
    """Decrypt with the given key/passphrase (used by rekey). Values without the
    prefix are returned as-is.

    v1 ciphertext: decrypted directly with a Fernet key; a passphrase is derived with
    the v1 fixed salt first.
    v2 ciphertext: requires a passphrase (the salt is in the ciphertext); a Fernet key
    cannot decrypt it.
    """
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text or not text.startswith(PREFIX):
        return text
    if not key:
        raise CredentialCryptoError("This value is ciphertext but no key is available")
    if is_v2(text):
        if _as_fernet_key(key):
            raise CredentialCryptoError(
                "This value was encrypted with a passphrase-derived key (v2); "
                "provide the passphrase, not a Fernet key")
        return _decrypt_v2(text, key)
    from cryptography.fernet import Fernet, InvalidToken
    fkey = key if _as_fernet_key(key) else _derive_v1(key)
    try:
        return Fernet(fkey).decrypt(text[len(PREFIX):].encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise CredentialKeyMismatch(
            "Decryption failed: key differs from the one used to encrypt") from exc
    except Exception as exc:
        raise CredentialCryptoError(f"Decryption failed: {exc}") from exc


def encrypt(value: Any) -> str:
    """Encrypt; plain mode or an empty value is returned as-is (without the prefix). A
    passphrase source uses v2 with a random salt."""
    info = _load_key()
    if info.get("passphrase"):
        return _encrypt_v2(value, info["passphrase"])
    return encrypt_with(value, info.get("key") or "")


def decrypt(value: Any, row_key_id: str = "") -> str:
    """Decrypt; values without the $encrypted$ prefix are returned as-is. The key and
    fingerprint are chosen by ciphertext version."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text or not text.startswith(PREFIX):
        return text

    info = _load_key()

    if is_v2(text):
        pp = info.get("passphrase") or ""
        if not pp:
            raise CredentialCryptoError(
                "This credential was encrypted with a passphrase-derived key (v2), "
                "but the service was not started with a passphrase "
                "(CLEARFLIGHT_SECRET_KEY must be the same passphrase)")
        cur = key_id()
        if row_key_id and row_key_id != cur:
            raise CredentialKeyMismatch(
                f"Key mismatch: this credential was encrypted with key_id={row_key_id}, "
                f"current key_id={cur}. "
                "Start with the original passphrase, or rebuild the data directory (docs/UPGRADE.md)")
        try:
            return _decrypt_v2(text, pp)
        except CredentialKeyMismatch as exc:
            raise CredentialKeyMismatch(
                f"Decryption failed (key_id={cur}): {exc}") from exc

    key = info.get("key") or ""
    if not key:
        raise CredentialCryptoError(
            f"This credential is encrypted but cannot be decrypted now "
            f"({info.get('reason') or reason()}); "
            "install cryptography or set CLEARFLIGHT_SECRET_KEY")

    cur = key_id_for(key)  # v1 semantics: with a passphrase source, key is the v1 derived key
    if row_key_id and row_key_id != cur:
        raise CredentialKeyMismatch(
            f"Key mismatch: this credential was encrypted with key_id={row_key_id}, "
            f"current key_id={cur}. "
            "Start with the original key, or rebuild the data directory (docs/UPGRADE.md)")

    try:
        return decrypt_with(text, key)
    except CredentialKeyMismatch as exc:
        raise CredentialKeyMismatch(
            f"Decryption failed (key_id={cur}): {exc}") from exc
