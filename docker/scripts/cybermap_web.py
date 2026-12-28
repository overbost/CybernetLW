#!/usr/bin/env python3
"""Cybermap web visualization launcher.

Keeps vendor imports self-contained: the project root and ``vendor/`` are added
to sys.path before importing the package, so it works from the repository
checkout as well as inside the Docker image.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for candidate in (HERE.parent, HERE.parent.parent, HERE.parent.parent.parent):
    if (candidate / "cybermap").is_dir() and (candidate / "vendor").is_dir():
        ROOT = candidate
        break
sys.dont_write_bytecode = True
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.web import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
