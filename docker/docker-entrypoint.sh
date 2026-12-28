#!/bin/sh
# Container entrypoint: optionally download the offline GeoIP database into
# the persistent /data volume, then exec the web server (keeps PID 1 signals
# clean through tini).
set -eu

DATA_DIR="${CYBERMAP_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR" 2>/dev/null || true

case "${CYBERMAP_FETCH_GEOIP:-0}" in
  1|true|TRUE|yes|YES|on|ON)
    if [ ! -s "$DATA_DIR/geoip/dbip-city-lite.mmdb" ]; then
      echo "[entrypoint] downloading DB-IP City Lite GeoIP database into $DATA_DIR/geoip ..." >&2
      if ! /app/scripts/fetch-geoip.sh "$DATA_DIR/geoip"; then
        echo "[entrypoint] warning: GeoIP download failed; continuing without the database (raw IPs only)" >&2
      fi
    fi
    ;;
esac

exec "$@"
