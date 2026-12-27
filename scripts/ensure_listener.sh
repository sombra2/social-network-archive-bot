#!/usr/bin/env bash
# Cron-safe watchdog that keeps `bot.py listen` running in the background.
# Runs cleanly under macOS cron (inheriting cron's Full Disk Access to OneDrive).

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

mkdir -p "$REPO_DIR/logs" "$REPO_DIR/data"
PID_FILE="$REPO_DIR/data/listener.pid"
LOG_FILE="$REPO_DIR/logs/listener.log"

if [[ -f "$PID_FILE" ]]; then
  EXISTING_PID="$(tr -d '[:space:]' < "$PID_FILE" || true)"
  if [[ -n "$EXISTING_PID" ]] && kill -0 "$EXISTING_PID" 2>/dev/null; then
    if ps -p "$EXISTING_PID" -o args= 2>/dev/null | grep -q "bot.py listen"; then
      exit 0
    fi
  fi
fi

# Rotate listener.log if larger than ~2 MB
if [[ -f "$LOG_FILE" ]] && [[ "$(wc -c < "$LOG_FILE")" -gt 2097152 ]]; then
  mv "$LOG_FILE" "${LOG_FILE}.1"
fi

# bot.py listen logs to logs/listener.log via WatchedFileHandler; keep stdio off OneDrive
# so cloud-sync file eviction cannot leave FDs pointing at FileProvider's wharf/delete/.
nohup "$REPO_DIR/scripts/run_listener.sh" </dev/null >/dev/null 2>&1 &
