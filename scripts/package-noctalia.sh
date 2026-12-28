#!/usr/bin/env bash
# Build the Noctalia plugin release archive (separate from the Docker image
# release). Usage: scripts/package-noctalia.sh [output-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-$ROOT/dist}"
VERSION="$(python3 - "$ROOT" <<'PY'
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from cybermap import __version__
print(__version__)
PY
)"

mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/cybermap-noctalia-${VERSION}.zip"

python3 - "$ROOT" "$OUT" <<'PY'
import sys
import zipfile
from pathlib import Path

root = Path(sys.argv[1])
out = Path(sys.argv[2])

root_files = [
    "plugin.toml",
    "service.luau",
    "layer.luau",
    "LICENSE",
    "README.md",
]
dirs = ["assets", "translations", "vendor"]
scripts = [
    "scripts/launch.sh",
    "scripts/stop.sh",
    "scripts/install.sh",
    "scripts/uninstall.sh",
    "scripts/fetch-geoip.sh",
    "scripts/cybermap_stream.py",
]
cybermap_files = [
    "cybermap/__init__.py",
    "cybermap/app.py",
    "cybermap/config.py",
    "cybermap/fonts.py",
    "cybermap/geo.py",
    "cybermap/geoip.py",
    "cybermap/network.py",
    "cybermap/palettes.py",
    "cybermap/render.py",
    "cybermap/server.py",
]
files: list[Path] = [root / p for p in root_files + scripts + cybermap_files]
for dirname in dirs:
    base = root / dirname
    if base.is_dir():
        for path in sorted(base.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                files.append(path)

missing = [str(p) for p in files if not p.is_file()]
if missing:
    raise SystemExit("missing files for Noctalia archive: " + ", ".join(missing))

out.parent.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    for path in files:
        archive.write(path, path.relative_to(root).as_posix())
print(f"Noctalia plugin archive written: {out}")
PY
