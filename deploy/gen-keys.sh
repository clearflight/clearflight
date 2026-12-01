#!/usr/bin/env bash
#
# Generate the two ClearFlight keys, and say exactly where they are used.
#
#   deploy/gen-keys.sh                    print both keys (export lines on stdout)
#   deploy/gen-keys.sh --write            write the missing ones into /etc/clearflight/env
#   deploy/gen-keys.sh --write FILE       ... into FILE
#   deploy/gen-keys.sh --write --force    replace existing values (rotation)
#
# Why two keys: credential encryption and token signing answer different questions and must not
# share a secret. See `--help`, or docs/credentials.md ("Two keys, two jobs").
set -euo pipefail

DEFAULT_ENV="${ENV_FILE:-/etc/clearflight/env}"
TARGET="$DEFAULT_ENV"
MODE="print"
FORCE=0

die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }
say() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
note() { printf '    %s\n' "$*" >&2; }

usage() {
  cat <<'TXT'
Generate the two ClearFlight keys.

  CLEARFLIGHT_SECRET_KEY        credential encryption key (Fernet, or a passphrase
                                derived with PBKDF2-HMAC-SHA256)
  CLEARFLIGHT_CLIENT_TOKEN_KEY  HMAC signing key for application API tokens (cfc1.…)

They are deliberately separate: a deployment without `cryptography` has no credential key
(plain mode), and token signatures must not degrade to a public constant in that case.

Where each one is read from, in order

  1. the environment — systemd loads /etc/clearflight/env via EnvironmentFile=
  2. <data_dir>/secret.key and <data_dir>/client_token.key
  3. generated on first use (single instance only; replicas would disagree)

Usage

  deploy/gen-keys.sh                     print both keys as export lines
  deploy/gen-keys.sh --write             write missing keys to /etc/clearflight/env
  deploy/gen-keys.sh --write FILE        write to FILE instead
  deploy/gen-keys.sh --write --force     replace existing values (rotation)

  --write is idempotent: a key that is already set and non-empty is kept, so it is safe to
  rerun (install.sh does). A key that is missing from the env file but present on disk
  (<data_dir>/secret.key, <data_dir>/client_token.key) is *adopted*, not regenerated --
  otherwise naming a fresh key in the environment would orphan every stored credential.
  --force is the only way to change a key, and it has consequences:
    * rotating SECRET_KEY makes existing credential ciphertext unreadable until re-encrypted
      (CredentialService.rekey); rotate CLIENT_TOKEN_KEY and only tokens in flight die (1 h).
    * every replica must use the same values, or tokens issued by one are rejected by another.
    * back both keys up, separately from the database.

After writing: systemctl restart clearflight
TXT
}

TARGET_GIVEN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --write) MODE="write" ;;
    --force) FORCE=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown argument: $1 (try --help)" ;;
    *) TARGET="$1"; TARGET_GIVEN=1 ;;
  esac
  shift
done
if [[ "$MODE" == "print" && $TARGET_GIVEN -eq 1 ]]; then
  die "a file path needs --write (e.g. --write $TARGET)"
fi

# Prefer the virtualenv created by install.sh (it has `cryptography`), fall back to any python3:
# the keys are just random bytes, so the script never requires a third-party package.
PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x "${APP_DIR:-/opt/clearflight}/.venv/bin/python" ]]; then
    PY="${APP_DIR:-/opt/clearflight}/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PY="$(command -v python3)"
  else
    die "python3 not found (needed only to produce random bytes)"
  fi
fi

new_secret() {
  local key
  key="$("$PY" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' 2>/dev/null || true)"
  [[ -n "$key" ]] || key="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(48))')"
  printf '%s' "$key"
}

new_token() {
  "$PY" -c 'import secrets; print(secrets.token_urlsafe(48))'
}

# SHA-256 prefix, the same shape as crypto.key_id(): lets two replicas compare keys without
# either one printing a secret.
fingerprint() {
  "$PY" -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:12])' "$1"
}

has_value() {
  [[ -f "$TARGET" ]] && sed -nE "s/^[[:space:]]*$1=(.+)$/\1/p" "$TARGET" | grep -q .
}

current_value() {
  sed -nE "s/^[[:space:]]*$1=(.*)$/\1/p" "$TARGET" | tail -1
}

# The directory the service was actually using: an explicit CLEARFLIGHT_DATA_DIR wins, then the
# line in the env file, then the installer default. Needed because an older installation may hold
# its keys there and not in the environment -- adopting those bytes is the difference between
# "the env now names the key" and "every stored credential is undecryptable".
data_dir() {
  local dir="${CLEARFLIGHT_DATA_DIR:-${DATA_DIR:-}}"
  if [[ -z "$dir" ]]; then
    dir="$(sed -nE 's/^[[:space:]]*CLEARFLIGHT_DATA_DIR=(.*)$/\1/p' "$TARGET" | tail -1)"
  fi
  printf '%s' "${dir:-/var/lib/clearflight}"
}

# Value already on disk for one of the keys, or nothing. Trailing newline and stray spaces are
# trimmed: the file is read with .strip() by the app, an env line must match that byte for byte.
disk_key() {
  local file="$(data_dir)/$1"
  if [[ -s "$file" ]]; then
    tr -d '[:space:]' < "$file"
  fi
}

upsert() {
  local key="$1" value="$2"
  "$PY" - "$TARGET" "$key" "$value" <<'PY'
import pathlib
import sys

path, key, value = sys.argv[1], sys.argv[2], sys.argv[3]
target = pathlib.Path(path)
lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
out, found = [], False
for line in lines:
    if line.strip().startswith(key + "="):
        out.append(f"{key}={value}")
        found = True
    else:
        out.append(line)
if not found:
    if out and out[-1].strip():
        out.append("")
    out.append(f"{key}={value}")
target.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
}

if [[ "$MODE" == "print" ]]; then
  SECRET="$(new_secret)"
  TOKEN="$(new_token)"
  printf 'CLEARFLIGHT_SECRET_KEY=%s\n' "$SECRET"
  printf 'CLEARFLIGHT_CLIENT_TOKEN_KEY=%s\n' "$TOKEN"
  note "credential encryption: $(fingerprint "$SECRET")"
  note "token signing:         $(fingerprint "$TOKEN")"
  note "put both in the environment file (systemd EnvironmentFile=), then restart the service"
  exit 0
fi

# --write
mkdir -p "$(dirname "$TARGET")"
if [[ ! -f "$TARGET" ]]; then
  umask 077
  : > "$TARGET"
fi
chmod 600 "$TARGET"

SECRET_STATE="kept"
if [[ $FORCE -eq 1 ]] || ! has_value CLEARFLIGHT_SECRET_KEY; then
  if [[ $FORCE -eq 0 && -n "$(disk_key secret.key)" ]]; then
    SECRET="$(disk_key secret.key)"
    SECRET_STATE="adopted"
  else
    SECRET="$(new_secret)"
    SECRET_STATE="written"
  fi
  upsert CLEARFLIGHT_SECRET_KEY "$SECRET"
else
  SECRET="$(current_value CLEARFLIGHT_SECRET_KEY)"
fi

TOKEN_STATE="kept"
if [[ $FORCE -eq 1 ]] || ! has_value CLEARFLIGHT_CLIENT_TOKEN_KEY; then
  if [[ $FORCE -eq 0 && -n "$(disk_key client_token.key)" ]]; then
    TOKEN="$(disk_key client_token.key)"
    TOKEN_STATE="adopted"
  else
    TOKEN="$(new_token)"
    TOKEN_STATE="written"
  fi
  upsert CLEARFLIGHT_CLIENT_TOKEN_KEY "$TOKEN"
else
  TOKEN="$(current_value CLEARFLIGHT_CLIENT_TOKEN_KEY)"
fi

say "$TARGET (0600)"
printf '    %-30s %-8s fp %s\n' CLEARFLIGHT_SECRET_KEY "$SECRET_STATE" "$(fingerprint "$SECRET")" >&2
printf '    %-30s %-8s fp %s\n' CLEARFLIGHT_CLIENT_TOKEN_KEY "$TOKEN_STATE" "$(fingerprint "$TOKEN")" >&2
if [[ "$SECRET_STATE" == "kept" && "$TOKEN_STATE" == "kept" && $FORCE -eq 0 ]]; then
  note "both keys were already set; nothing changed (use --force to rotate)"
fi
if [[ "$SECRET_STATE" == "adopted" || "$TOKEN_STATE" == "adopted" ]]; then
  note "adopted = copied from $(data_dir) instead of generating a new one,"
  note "          so data encrypted with the old key stays readable"
fi
note "read from the environment: systemd EnvironmentFile=, or 'set -a; . $TARGET; set +a'"
note "apply with: systemctl restart clearflight"
note "same values on every replica; back them up away from the database"
