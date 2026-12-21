#!/usr/bin/env bash
# LaunchAgent-safe wrapper for `bot.py listen`.
# Ensures Homebrew tools (ffmpeg/ffprobe) are on PATH and runs in the foreground for launchd.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

mkdir -p "$REPO_DIR/logs"

PYTHON_BIN="$REPO_DIR/venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

cd "$REPO_DIR"
exec "$PYTHON_BIN" "$REPO_DIR/bot.py" listen "$@"
