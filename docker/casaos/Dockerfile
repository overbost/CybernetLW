# syntax=docker/dockerfile:1
# CasaOS-specific image for CybernetLW / Cybermap web mode.
#
# Differences from ../Dockerfile (the generic web image):
# - supports PUID / PGID / TZ (CasaOS app convention) and fixes /data ownership
#   at startup, so bind mounts such as /DATA/AppData/cybermap/data work;
# - the entrypoint starts as root only to prepare the data directory, then drops
#   privileges to the unprivileged `cybermap` user through gosu;
# - includes tzdata so TZ actually affects the clock/date in the HUD;
# - healthcheck follows CYBERMAP_WEB_PORT if overridden in CasaOS.
#
# Build from the repository root:
#   docker build -f docker/casaos/Dockerfile -t ghcr.io/overbost/cybernetlw:latest .
FROM debian:bookworm-slim

LABEL org.opencontainers.image.title="CybernetLW (CasaOS)" \
      org.opencontainers.image.description="Cybermap cyberpunk network live map — web visualization server for CasaOS" \
      org.opencontainers.image.source="https://github.com/overbost/CybernetLW" \
      org.opencontainers.image.version="0.2.0" \
      org.opencontainers.image.licenses="MIT"

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fontconfig \
        gosu \
        gzip \
        iproute2 \
        python3 \
        python3-cairo \
        python3-numpy \
        python3-pil \
        tini \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

# Runtime configuration. Override from CasaOS / compose without rebuilding.
# Change CYBERMAP_PASSWORD before exposing the web UI!
ENV LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC \
    PUID=1000 \
    PGID=1000 \
    CYBERMAP_DATA_DIR=/data \
    CYBERMAP_WEB_HOST=0.0.0.0 \
    CYBERMAP_WEB_PORT=8080 \
    CYBERMAP_AUTH=on \
    CYBERMAP_USER=admin \
    CYBERMAP_PASSWORD=changeme \
    CYBERMAP_DEMO_MODE=1 \
    CYBERMAP_WIDTH=1920 \
    CYBERMAP_HEIGHT=1080 \
    CYBERMAP_FPS=15 \
    CYBERMAP_PALETTE=netrunner \
    CYBERMAP_MOTION=normal \
    CYBERMAP_SHOW_FEED=1 \
    CYBERMAP_SHOW_GRID=1 \
    CYBERMAP_SHOW_DAY_NIGHT=1 \
    CYBERMAP_SCANLINES=1 \
    CYBERMAP_JPEG_QUALITY=75 \
    CYBERMAP_MAX_WIDTH=1920 \
    CYBERMAP_MAX_PIXELS=2073600 \
    CYBERMAP_MAX_STREAMS=4 \
    CYBERMAP_IDLE_SECONDS=8 \
    CYBERMAP_FETCH_GEOIP=0 \
    CYBERMAP_HOME_LABEL="FRANKFURT // DE" \
    CYBERMAP_HOME_LAT=50.1109 \
    CYBERMAP_HOME_LON=8.6821

RUN groupadd --gid 1000 cybermap \
    && useradd --uid 1000 --gid cybermap --home-dir /data --no-create-home --shell /usr/sbin/nologin cybermap \
    && mkdir -p /app /data \
    && chown cybermap:cybermap /data

WORKDIR /app

# Shared core and release-specific Docker files (build context is repo root).
COPY cybermap ./cybermap
COPY vendor ./vendor
COPY assets ./assets
COPY docker/scripts/cybermap_web.py docker/scripts/fetch-geoip.sh ./scripts/

RUN chmod +x /app/scripts/cybermap_web.py /app/scripts/fetch-geoip.sh \
    && cat > /usr/local/bin/cybermap-entrypoint <<'ENTRYPOINT'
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
ENTRYPOINT

RUN chmod +x /usr/local/bin/cybermap-entrypoint

# Entrypoint starts as root, prepares /data (PUID/PGID) and drops to cybermap.
EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${CYBERMAP_WEB_PORT:-8080}/healthz" >/dev/null || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/cybermap-entrypoint"]
CMD ["python3", "-B", "/app/scripts/cybermap_web.py", "--plugin-dir", "/app", "--data-dir", "/data"]
