#!/usr/bin/env bash
# Build the self-contained Noctalia plugin release archive from noctalia/ and
# the shared core (cybermap/, assets/, vendor/). This release is independent
# from the Docker/CasaOS release in docker/.
# Usage: scripts/package-noctalia.sh [output-dir]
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
plugin = root / "noctalia"

# (source path, archive path). The plugin archive is flat: Noctalia expects
# plugin.toml, cybermap/, assets/, vendor/ and scripts/ at the plugin root.
entries: list[tuple[Path, str]] = []
for name in ("plugin.toml", "service.luau", "layer.luau"):
    entries.append((plugin / name, name))
entries.append((root / "LICENSE", "LICENSE"))
entries.append((root / "README.md", "README.md"))
for name in (
    "launch.sh",
    "stop.sh",
    "install.sh",
    "uninstall.sh",
    "fetch-geoip.sh",
    "cybermap_stream.py",
):
    entries.append((plugin / "scripts" / name, f"scripts/{name}"))

for dirname, base in (
    ("translations", plugin / "translations"),
    ("cybermap", root / "cybermap"),
    ("assets", root / "assets"),
    ("vendor", root / "vendor"),
):
    if not base.is_dir():
        raise SystemExit(f"missing directory for Noctalia archive: {base}")
    for path in sorted(base.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            entries.append((path, f"{dirname}/{path.relative_to(base).as_posix()}"))

missing = [str(src) for src, _ in entries if not src.is_file()]
if missing:
    raise SystemExit("missing files for Noctalia archive: " + ", ".join(missing))

out.parent.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    for src, arcname in entries:
        archive.write(src, arcname)
print(f"Noctalia plugin archive written: {out}")
PY
