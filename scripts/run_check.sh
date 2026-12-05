#!/usr/bin/env bash
# Cron-safe wrapper for `bot.py check`.
# Ensures Homebrew tools (ffmpeg/ffprobe) are on PATH and logs output cleanly.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

mkdir -p "$REPO_DIR/logs"
LOG_FILE="$REPO_DIR/logs/cron.log"

# Keep cron.log bounded (~1 MB) so it never grows unbounded
if [[ -f "$LOG_FILE" ]] && [[ "$(wc -c < "$LOG_FILE")" -gt 1048576 ]]; then
  mv "$LOG_FILE" "${LOG_FILE}.1"
fi

PYTHON_BIN="$REPO_DIR/venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

cd "$REPO_DIR"
exec "$PYTHON_BIN" "$REPO_DIR/bot.py" check "$@" >> "$LOG_FILE" 2>&1
