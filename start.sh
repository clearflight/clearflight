#!/usr/bin/env bash
# Start the ClearFlight web service
set -euo pipefail
cd "$(dirname "$0")"

PORT="${CLEARFLIGHT_PORT:-8899}"
HOST="${CLEARFLIGHT_HOST:-127.0.0.1}"

echo "==> Checking dependencies"
python3 -c "import fastapi, uvicorn, yaml, jinja2, psycopg" 2>/dev/null || {
  echo "Installing core dependencies…"
  pip3 install -q -r requirements.txt || {
    echo
    echo "pip3 could not install into this Python (on Debian/Ubuntu 3.12+ that is usually"
    echo "PEP 668, which protects the system interpreter). Use a virtualenv instead:"
    echo
    echo "  python3 -m venv .venv && . .venv/bin/activate"
    echo "  pip install -r requirements.txt"
    echo "  bash start.sh"
    exit 1
  }
}

python3 - <<'PY'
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
exec python3 -m clearflight --host "${HOST}" --port "${PORT}"
