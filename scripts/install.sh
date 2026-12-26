#!/usr/bin/env bash
# Installa (o aggiorna) Cybermap Live Wallpaper in Noctalia.
#
# Uso: scripts/install.sh [--no-geoip] [--no-enable]
#   --no-geoip   non scaricare il database DB-IP City Lite
#   --no-enable  non abilitare il plugin in Noctalia
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_ID="xkill/cybermap"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
PLUGINS_DIR="$DATA_HOME/noctalia/plugins"
TARGET="$PLUGINS_DIR/cybermap"
STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
DATA_DIR="$STATE_HOME/noctalia/plugins/data/$PLUGIN_ID"

WANT_GEOIP=1
WANT_ENABLE=1

for arg in "$@"; do
  case "$arg" in
    --no-geoip) WANT_GEOIP=0 ;;
    --no-enable) WANT_ENABLE=0 ;;
    -h|--help)
      sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Opzione sconosciuta: $arg" >&2
      exit 2
      ;;
  esac
done

echo "==> Verifica dipendenze"
missing=0
for bin in python3 ss curl; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "  manca: $bin" >&2
    missing=1
  fi
done
if command -v python3 >/dev/null 2>&1; then
  if ! python3 - <<'PY'
import cairo  # noqa: F401
import numpy  # noqa: F401
from PIL import Image  # noqa: F401
PY
  then
    echo "  mancano moduli Python (pycairo, numpy, Pillow)." >&2
    echo "  Debian/Ubuntu: sudo apt install python3-cairo python3-numpy python3-pil iproute2 curl" >&2
    echo "  Fedora:        sudo dnf install python3-cairo python3-numpy python3-pillow iproute2 curl" >&2
    echo "  Arch:          sudo pacman -S python-cairo python-numpy python-pillow iproute2 curl" >&2
    missing=1
  fi
fi
if [ "$missing" -ne 0 ]; then
  echo "Installa le dipendenze mancanti e riprova." >&2
  exit 1
fi
echo "  ok"

echo "==> Collegamento del plugin in $TARGET"
mkdir -p "$PLUGINS_DIR"
if [ "$TARGET" = "$ROOT" ]; then
  echo "  il plugin è già nella directory plugin di Noctalia"
elif [ -L "$TARGET" ]; then
  ln -sfn "$ROOT" "$TARGET"
  echo "  symlink aggiornato -> $ROOT"
elif [ -e "$TARGET" ]; then
  echo "  errore: $TARGET esiste e non è un symlink. Spostalo o rimuovilo e riprova." >&2
  exit 1
else
  ln -s "$ROOT" "$TARGET"
  echo "  symlink creato -> $ROOT"
fi
chmod +x "$ROOT/scripts/"*.sh "$ROOT/scripts/cybermap_stream.py" 2>/dev/null || true

if [ "$WANT_GEOIP" -eq 1 ]; then
  echo "==> Database GeoIP offline (DB-IP City Lite, ~125 MB)"
  bash "$ROOT/scripts/fetch-geoip.sh"
else
  echo "==> Database GeoIP saltato (--no-geoip): le connessioni resteranno senza città"
fi

if command -v noctalia >/dev/null 2>&1; then
  echo "==> Lint del plugin"
  noctalia plugins lint "$ROOT"
  if [ "$WANT_ENABLE" -eq 1 ]; then
    echo "==> Abilitazione plugin in Noctalia"
    noctalia msg plugins enable "$PLUGIN_ID" || true
    sleep 2
    if [ -e "$DATA_DIR/cybermap.sock" ]; then
      echo "  renderer attivo (socket: $DATA_DIR/cybermap.sock)"
    else
      echo "  il renderer non è ancora partito: controlla $DATA_DIR/cybermap.log"
    fi
  else
    echo "  abilitazione saltata (--no-enable): esegui 'noctalia msg plugins enable $PLUGIN_ID'"
  fi
else
  echo "==> Noctalia non trovato nel PATH: abilita il plugin dall'interfaccia di Noctalia"
fi

cat <<EOF

Fatto. Impostazioni: Noctalia -> Impostazioni -> Plugin -> Cybermap Live Wallpaper.
Log del renderer: $DATA_DIR/cybermap.log
EOF
