#!/usr/bin/env python3
"""Cybermap companion launcher.

Keeps vendor imports self-contained: the project root and ``vendor/`` are added
to sys.path before importing the package, so it works both from the repository
and from ``~/.local/share/noctalia/plugins/cybermap``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
