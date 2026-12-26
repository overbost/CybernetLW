#!/usr/bin/env bash
# Disinstalla Cybermap Live Wallpaper da Noctalia.
#
# Uso: scripts/uninstall.sh [--purge]
#   --purge  elimina anche dati, log e database GeoIP scaricato
#            (${XDG_STATE_HOME:-~/.local/state}/noctalia/plugins/data/xkill/cybermap)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_ID="xkill/cybermap"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
TARGET="$DATA_HOME/noctalia/plugins/cybermap"
STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
DATA_DIR="$STATE_HOME/noctalia/plugins/data/$PLUGIN_ID"

PURGE=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    -h|--help)
      sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Opzione sconosciuta: $arg" >&2
      exit 2
      ;;
  esac
done

if command -v noctalia >/dev/null 2>&1; then
  echo "==> Disabilitazione plugin in Noctalia"
  noctalia msg plugins disable "$PLUGIN_ID" >/dev/null 2>&1 || true
fi

echo "==> Arresto del renderer"
bash "$ROOT/scripts/stop.sh" "$DATA_DIR" >/dev/null 2>&1 || true

if [ -L "$TARGET" ] && [ "$(readlink -f "$TARGET")" = "$(readlink -f "$ROOT")" ]; then
  echo "==> Rimozione symlink $TARGET"
  rm -f "$TARGET"
else
  echo "==> $TARGET non è un symlink a questo repository: nessuna modifica"
fi

if [ "$PURGE" -eq 1 ]; then
  echo "==> Rimozione dati, log e database GeoIP ($DATA_DIR)"
  rm -rf "$DATA_DIR"
else
  echo "Dati e database GeoIP mantenuti in $DATA_DIR (usa --purge per rimuoverli)."
fi
