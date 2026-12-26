#!/usr/bin/env bash
# Download the free DB-IP IP-to-City Lite database (CC BY 4.0) used for local,
# offline geolocation of remote connection endpoints.
#
# Usage: fetch-geoip.sh [target-dir]
# Default target: ${XDG_STATE_HOME:-$HOME/.local/state}/noctalia/plugins/data/xkill/cybermap/geoip
set -euo pipefail

TARGET_DIR="${1:-${XDG_STATE_HOME:-$HOME/.local/state}/noctalia/plugins/data/xkill/cybermap/geoip}"
TARGET="$TARGET_DIR/dbip-city-lite.mmdb"
TMP_GZ="$TARGET_DIR/.dbip-city-lite.mmdb.gz.tmp"
TMP_DB="$TARGET_DIR/.dbip-city-lite.mmdb.tmp"

mkdir -p "$TARGET_DIR"

if [ -s "$TARGET" ]; then
  echo "GeoIP database already present: $TARGET"
  exit 0
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "error: curl is required to download the GeoIP database" >&2
  exit 1
fi

attempt() {
  local month="$1"
  local url="https://download.db-ip.com/free/dbip-city-lite-${month}.mmdb.gz"
  echo "Trying $url"
  if curl -fL --retry 2 --connect-timeout 15 --max-time 300 -sS -o "$TMP_GZ" "$url"; then
    if gzip -dc "$TMP_GZ" > "$TMP_DB" && [ -s "$TMP_DB" ]; then
      mv -f "$TMP_DB" "$TARGET"
      return 0
    fi
  fi
  return 1
}

# DB-IP publishes one archive per month. Try the current month, then the two
# previous ones so the script keeps working just after a month rollover.
for offset in 0 1 2 3; do
  month="$(date -d "-${offset} months" '+%Y-%m' 2>/dev/null || true)"
  if [ -n "$month" ] && attempt "$month"; then
    rm -f "$TMP_GZ" "$TMP_DB"
    echo "GeoIP database saved to $TARGET"
    echo "Attribution: IP Geolocation by DB-IP (https://db-ip.com) — CC BY 4.0"
    exit 0
  fi
done

rm -f "$TMP_GZ" "$TMP_DB"
echo "error: could not download the DB-IP City Lite database" >&2
exit 1
