#!/bin/sh
# CasaOS entrypoint: apply PUID/PGID to the unprivileged `cybermap` user, fix
# ownership of the persistent /data volume (works with CasaOS bind mounts such
# as /DATA/AppData/cybermap/data), optionally download the offline GeoIP
# database, then drop root and exec the web server through gosu.
set -eu

DATA_DIR="${CYBERMAP_DATA_DIR:-/data}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

log() {
  echo "[casaos-entrypoint] $*" >&2
}

valid_id() {
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
    *) [ "$1" -ge 1 ] && [ "$1" -le 65535 ] ;;
  esac
}

if ! valid_id "$PUID" || ! valid_id "$PGID"; then
  log "warning: invalid PUID='$PUID' / PGID='$PGID' (must be 1-65535); falling back to 1000:1000"
  PUID=1000
  PGID=1000
fi

if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"

  if [ "$PUID" != "1000" ]; then
    if ! usermod -o -u "$PUID" cybermap >/dev/null 2>&1; then
      log "error: could not set uid of cybermap to $PUID"
      exit 1
    fi
  fi
  if [ "$PGID" != "1000" ]; then
    if ! groupmod -o -g "$PGID" cybermap >/dev/null 2>&1; then
      log "error: could not set gid of cybermap to $PGID"
      exit 1
    fi
    usermod -g "$PGID" cybermap >/dev/null 2>&1 || true
  fi
fi

case "${CYBERMAP_FETCH_GEOIP:-0}" in
  1|true|TRUE|yes|YES|on|ON)
    if [ ! -s "$DATA_DIR/geoip/dbip-city-lite.mmdb" ]; then
      log "downloading DB-IP City Lite GeoIP database into $DATA_DIR/geoip ..."
      if ! /app/scripts/fetch-geoip.sh "$DATA_DIR/geoip"; then
        log "warning: GeoIP download failed; continuing without the database (raw IPs only)"
      fi
    fi
    ;;
esac

if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"
  if ! chown -R "$PUID:$PGID" "$DATA_DIR" 2>/dev/null; then
    log "warning: could not chown $DATA_DIR to $PUID:$PGID (check volume permissions)"
  fi
  exec gosu cybermap "$@"
fi

# Already running as a non-root user (for example compose `user:` override).
mkdir -p "$DATA_DIR" 2>/dev/null || log "warning: $DATA_DIR is not writable by uid $(id -u)"
exec "$@"
