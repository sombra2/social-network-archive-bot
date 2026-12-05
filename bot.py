#!/usr/bin/env python3
"""Convenience entrypoint so users can run `python bot.py <command>` directly."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ig_reels_bot.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["--base-dir", str(ROOT), *sys.argv[1:]]))
