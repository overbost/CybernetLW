# syntax=docker/dockerfile:1
FROM debian:bookworm-slim

LABEL org.opencontainers.image.title="CybernetLW" \
      org.opencontainers.image.description="Cybermap cyberpunk network live map — web visualization server" \
      org.opencontainers.image.source="https://github.com/overbost/CybernetLW" \
      org.opencontainers.image.version="0.2.0" \
      org.opencontainers.image.licenses="MIT"

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fontconfig \
        gzip \
        iproute2 \
        python3 \
        python3-cairo \
        python3-numpy \
        python3-pil \
        tini \
    && rm -rf /var/lib/apt/lists/*

# Runtime configuration. Override these from Docker/CasaOS/compose without
# rebuilding the image; change the default password before exposing the app.
ENV LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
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
COPY docker/docker-entrypoint.sh /usr/local/bin/cybermap-entrypoint

RUN chmod +x /app/scripts/cybermap_web.py /app/scripts/fetch-geoip.sh /usr/local/bin/cybermap-entrypoint

USER cybermap
EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${CYBERMAP_WEB_PORT:-8080}/healthz" >/dev/null || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/cybermap-entrypoint"]
CMD ["python3", "-B", "/app/scripts/cybermap_web.py", "--plugin-dir", "/app", "--data-dir", "/data"]
