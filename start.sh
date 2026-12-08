#!/usr/bin/env bash
# Start the ClearFlight web service
set -euo pipefail
cd "$(dirname "$0")"

# Operator pre-start hook (optional): sourced so `export` inside it is visible to
# the service process. A non-zero exit aborts the start (fail-closed).
HOOK="${CLEARFLIGHT_PRE_START_SCRIPT:-/etc/clearflight/pre-start.sh}"
if [ -f "$HOOK" ]; then
    echo "==> clearflight pre-start hook: $HOOK"
    # shellcheck disable=SC1090
    . "$HOOK"
fi

# Python interpreter: the deployed venv (systemd production) when present, else the
# system interpreter (quick local trial).
if [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
else
    PY="python3"
fi

PORT="${CLEARFLIGHT_PORT:-8899}"
HOST="${CLEARFLIGHT_HOST:-127.0.0.1}"

echo "==> Checking dependencies"
"$PY" -c "import fastapi, uvicorn, yaml, jinja2, psycopg" 2>/dev/null || {
  echo
  echo "Missing core dependencies. A production service must not reach the network on its"
  echo "start path, so this script does not install anything. Install once, with pinned"
  echo "versions and hashes, then start:"
  echo
  echo "  python3 -m venv .venv && . .venv/bin/activate"
  echo "  pip install --require-hashes -r requirements.lock"
  echo "  bash start.sh"
  echo
  echo "(On Debian/Ubuntu 3.12+ this is PEP 668; the venv above is the supported path.)"
  exit 1
}

"$PY" - <<'PY'
import importlib.util as u
# find_spec only resolves the package, it never executes it: importing ansible-core would pull
# GPL code into this process. See NOTICE.
if u.find_spec("ansible_runner") and u.find_spec("ansible"):
    print("==> Execution backend: ansible-runner (real Ansible module execution)")
else:
    print("==> No ansible detected; falling back to the built-in module executor")
    print("    For the real thing: pip3 install ansible-core ansible-runner")
PY

echo "==> Serving on http://${HOST}:${PORT}"
exec "$PY" -m clearflight --host "${HOST}" --port "${PORT}"
