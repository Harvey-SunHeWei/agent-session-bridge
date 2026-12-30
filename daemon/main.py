#!/usr/bin/env python3
"""CLI entrypoint for agent-session-bridge local daemon."""

from __future__ import annotations

import sys
from pathlib import Path

_DAEMON_ROOT = str(Path(__file__).resolve().parent)
if _DAEMON_ROOT not in sys.path:
    sys.path.insert(0, _DAEMON_ROOT)

from core.engine import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
