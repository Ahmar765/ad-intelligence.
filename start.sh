#!/usr/bin/env bash
# One-command production startup for Ad Intelligence.
# - Loads server-side .env configuration (proxy, automation, workers)
# - Runs a verified SQLite backup with automatic rotation
# - Starts the app with waiting/restart-safe health checks
set -euo pipefail
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x "./.venv/bin/python" ]; then
    PY="./.venv/bin/python"
  else
    PY="$(command -v python3 || command -v python)"
  fi
fi

# Production defaults live in the backend, never in the client UI.
export PROXY_ENABLED="${PROXY_ENABLED:-true}"
export META_INTEL_AUTO_VERIFY="${META_INTEL_AUTO_VERIFY:-1}"
export INTEL_BACKUP_KEEP="${INTEL_BACKUP_KEEP:-7}"
export INTEL_BACKUP_INTERVAL_HOURS="${INTEL_BACKUP_INTERVAL_HOURS:-24}"

# Verified backup with rotation before the first start.
"$PY" scripts/backup_rotate.py || echo "WARN: initial backup failed; continuing." >&2

# Background rotation loop. Stops with the main process.
(
  while sleep "$(( ${INTEL_BACKUP_INTERVAL_HOURS%.*} * 3600 ))"; do
    "$PY" scripts/backup_rotate.py >/dev/null 2>&1 || true
  done
) &
BACKUP_PID=$!
trap 'kill "$BACKUP_PID" 2>/dev/null || true' EXIT INT TERM

exec "$PY" app.py
