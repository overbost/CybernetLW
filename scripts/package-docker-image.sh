#!/usr/bin/env bash
# Build the Docker/CasaOS release image and save a Portainer-importable archive.
# Usage: scripts/package-docker-image.sh [--platform linux/amd64] [--dockerfile PATH] [output-dir]
# Output: dist/cybernetlw-docker-<version>-<arch>.tar.gz
# Defaults to docker/casaos/Dockerfile (PUID/PGID/TZ support, port-aware
# healthcheck); pass --dockerfile docker/Dockerfile for the minimal image.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLATFORM="linux/amd64"
DOCKERFILE="docker/casaos/Dockerfile"
OUT_DIR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --platform)
      PLATFORM="${2:?platform required}"
      shift 2
      ;;
    --dockerfile)
      DOCKERFILE="${2:?dockerfile required}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      OUT_DIR="$1"
      shift
      ;;
  esac
done

OUT_DIR="${OUT_DIR:-$ROOT/dist}"
VERSION="$(python3 - "$ROOT" <<'PY'
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from cybermap import __version__
print(__version__)
PY
)"

case "$PLATFORM" in
  linux/amd64|amd64|x86_64) PLATFORM="linux/amd64"; ARCH="amd64" ;;
  linux/arm64|arm64|aarch64) PLATFORM="linux/arm64"; ARCH="arm64" ;;
  *) echo "unsupported platform: $PLATFORM" >&2; exit 2 ;;
esac

IMAGE="ghcr.io/overbost/cybernetlw"
mkdir -p "$OUT_DIR"
ARCHIVE="$OUT_DIR/cybernetlw-docker-${ARCH}-${VERSION}.tar.gz"
case "$DOCKERFILE" in
  /*) ;;
  *) DOCKERFILE="$ROOT/$DOCKERFILE" ;;
esac

echo "Building ${IMAGE}:${VERSION} (${PLATFORM}) from ${DOCKERFILE#$ROOT/} ..."
docker buildx build --platform "$PLATFORM" --load \
  -f "$DOCKERFILE" \
  -t "${IMAGE}:${VERSION}" \
  -t "${IMAGE}:latest" \
  "$ROOT"

echo "Saving Portainer archive: $ARCHIVE"
docker save "${IMAGE}:${VERSION}" "${IMAGE}:latest" | gzip -1 > "$ARCHIVE"
ls -lh "$ARCHIVE"
