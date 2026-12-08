#!/usr/bin/env bash
#
# Run the operator's optional pre-start hook before ClearFlight starts or restarts.
#
# This script is deployed with the code and is the single place that locates and
# executes the hook, so every way of starting the service (systemd, ./start.sh,
# ./start_publish.sh) behaves identically.
#
# The hook itself lives OUTSIDE the deployed code on purpose: `install.sh` rsyncs
# with --delete, so anything an operator edits under /opt/clearflight would be
# wiped on the next upgrade. Keep custom pre-start actions in the file below (the
# default), or point CLEARFLIGHT_PRE_START_SCRIPT at your own file.
#
#   default:   /etc/clearflight/pre-start.sh
#   override:  CLEARFLIGHT_PRE_START_SCRIPT=/path/to/your-hook.sh
#
# Semantics (deliberately fail-closed):
#   * hook file absent     -> exit 0, the start proceeds
#   * hook file present    -> run with `bash` (no chmod needed on the hook)
#   * hook exits non-zero  -> this script exits non-zero and the start is aborted;
#                             a broken hook is never silently ignored. For a
#                             best-effort step, add `|| true` inside the hook.
set -euo pipefail

HOOK="${CLEARFLIGHT_PRE_START_SCRIPT:-/etc/clearflight/pre-start.sh}"

if [[ ! -f "$HOOK" ]]; then
    exit 0
fi

echo "==> clearflight pre-start hook: $HOOK" >&2
exec /bin/bash "$HOOK"
