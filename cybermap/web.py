"""Authenticated HTTP server for the browser-based Cybermap visualization.

Reuses the telemetry sources and cairo renderer from the Noctalia wallpaper:

* ``/``             responsive full-viewport web page (Basic Auth protected)
* ``/stream.mjpg``  MJPEG stream rendered at the browser's viewport size
* ``/snapshot.jpg`` single JPEG frame at ``?w=&h=`` (Basic Auth protected)
* ``/healthz``      unauthenticated JSON health probe for Docker/CasaOS

Viewport sizes are clamped to a configurable maximum and rendered natively by
the renderer (not merely stretched), while streams with identical dimensions
are shared between clients. Telemetry is collected once and fanned out to all
active renderers.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import io
import json
import logging
import math
import os
import signal
import threading
import time
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import (
    Config,
    DEFAULT_HOME_LABEL,
    DEFAULT_HOME_LAT,
    DEFAULT_HOME_LON,
    MAX_STREAM_PIXELS,
    MAX_STREAM_SIDE,
    apply_overrides,
    classify_stream_size,
)
from .fonts import configure_fonts
from .geoip import GeoResolver, find_geoip_db
from .network import Telemetry

logger = logging.getLogger("cybermap.web")

MIN_VIEWPORT_SIDE = 160
DEFAULT_MAX_WIDTH = 1920
DEFAULT_MAX_PIXELS = 1920 * 1080
DEFAULT_JPEG_QUALITY = 75
DEFAULT_IDLE_SECONDS = 8.0
DEFAULT_MAX_STREAMS = 4


# ---------------------------------------------------------------------------
# Settings and size handling
# ---------------------------------------------------------------------------

def _parse_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    return default


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    return value


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _env_value(env, name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _env_value(env, name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) else default


@dataclass
class WebSettings:
    host: str = "0.0.0.0"
    port: int = 8080
    auth_enabled: bool = True
    username: str = "admin"
    password: str = ""
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    max_width: int = DEFAULT_MAX_WIDTH
    max_pixels: int = DEFAULT_MAX_PIXELS
    max_streams: int = DEFAULT_MAX_STREAMS
    idle_seconds: float = DEFAULT_IDLE_SECONDS

    def validate(self) -> "WebSettings":
        self.username = (self.username or "").strip()
        if self.auth_enabled:
            if not self.username:
                raise ValueError("CYBERMAP_USER must not be empty when authentication is enabled")
            if ":" in self.username:
                raise ValueError("CYBERMAP_USER must not contain ':' (HTTP Basic Auth restriction)")
            if not self.password:
                raise ValueError(
                    "CYBERMAP_PASSWORD is required when authentication is enabled "
                    "(set CYBERMAP_PASSWORD or use CYBERMAP_AUTH=off)"
                )
        self.port = int(self.port)
        if not (0 <= self.port <= 65535):
            raise ValueError("port must be between 0 and 65535")
        self.host = (self.host or "0.0.0.0").strip() or "0.0.0.0"
        self.jpeg_quality = max(20, min(95, int(self.jpeg_quality)))
        self.max_width = max(MIN_VIEWPORT_SIDE, min(MAX_STREAM_SIDE, int(self.max_width)))
        self.max_pixels = max(
            MIN_VIEWPORT_SIDE * MIN_VIEWPORT_SIDE,
            min(MAX_STREAM_PIXELS, int(self.max_pixels)),
        )
        self.max_streams = max(1, min(16, int(self.max_streams)))
        self.idle_seconds = max(0.5, min(120.0, float(self.idle_seconds)))
        return self


def normalize_viewport_size(
    width: int | str | None,
    height: int | str | None,
    *,
    max_width: int = DEFAULT_MAX_WIDTH,
    max_pixels: int = DEFAULT_MAX_PIXELS,
    default_width: int = 1920,
    default_height: int = 1080,
) -> tuple[int, int]:
    """Clamp a requested browser viewport to safe, even renderer dimensions.

    Aspect ratio is preserved while enforcing ``max_width``, the stream side
    limit and the pixel budget. Invalid or missing values fall back to the
    configured default size.
    """
    try:
        w = int(float(width)) if width not in (None, "") else 0
        h = int(float(height)) if height not in (None, "") else 0
    except (TypeError, ValueError):
        w = h = 0
    if w <= 0 or h <= 0:
        w, h = int(default_width), int(default_height)
    w = max(MIN_VIEWPORT_SIDE, min(MAX_STREAM_SIDE, w))
    h = max(MIN_VIEWPORT_SIDE, min(MAX_STREAM_SIDE, h))
    max_width = max(MIN_VIEWPORT_SIDE, min(MAX_STREAM_SIDE, int(max_width)))
    max_pixels = max(MIN_VIEWPORT_SIDE * MIN_VIEWPORT_SIDE, min(MAX_STREAM_PIXELS, int(max_pixels)))

    sw, sh = float(w), float(h)
    scale = min(1.0, max_width / sw, MAX_STREAM_SIDE / sw, MAX_STREAM_SIDE / sh)
    if sw * sh * scale * scale > max_pixels:
        scale = min(scale, math.sqrt(max_pixels / (sw * sh)))
    nw = max(2, int(sw * scale) // 2 * 2)
    nh = max(2, int(sh * scale) // 2 * 2)
    # Defensive guard against any rounding edge case.
    while nw > max_width or nh > MAX_STREAM_SIDE or nw * nh > max_pixels:
        scale *= 0.98
        nw = max(2, int(sw * scale) // 2 * 2)
        nh = max(2, int(sh * scale) // 2 * 2)
    return nw, nh


def load_config(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    cfg = Config.load(getattr(args, "config", None))
    overrides: dict[str, Any] = {}

    def set_str(key: str, env_name: str) -> None:
        raw = env.get(env_name)
        if raw is not None and raw.strip() != "":
            overrides[key] = raw.strip()

    def set_int(key: str, env_name: str) -> None:
        raw = env.get(env_name)
        if raw is not None and raw.strip() != "":
            try:
                overrides[key] = int(float(raw.strip()))
            except ValueError:
                pass

    def set_float(key: str, env_name: str) -> None:
        raw = env.get(env_name)
        if raw is not None and raw.strip() != "":
            try:
                value = float(raw.strip())
            except ValueError:
                return
            if math.isfinite(value):
                overrides[key] = value

    def set_bool(key: str, env_name: str) -> None:
        if env_name in env and str(env.get(env_name)).strip() != "":
            overrides[key] = _parse_bool(env.get(env_name), getattr(cfg, key))

    for key in ("width", "height", "fps"):
        set_int(key, f"CYBERMAP_{key.upper()}")
    set_str("palette", "CYBERMAP_PALETTE")
    set_str("motion", "CYBERMAP_MOTION")
    set_str("home_label", "CYBERMAP_HOME_LABEL")
    set_str("geoip_db", "CYBERMAP_GEOIP_DB")
    for key in ("home_lat", "home_lon", "poll_interval"):
        set_float(key, f"CYBERMAP_{key.upper()}")
    for key in ("demo_mode", "show_feed", "show_grid", "show_day_night", "scanlines"):
        set_bool(key, f"CYBERMAP_{key.upper()}")
    set_int("min_event_bytes", "CYBERMAP_MIN_EVENT_BYTES")

    # Explicit CLI flags win over environment and config file.
    cli: dict[str, Any] = {
        "width": getattr(args, "width", None),
        "height": getattr(args, "height", None),
        "fps": getattr(args, "fps", None),
        "palette": getattr(args, "palette", None),
        "motion": getattr(args, "motion", None),
        "geoip_db": getattr(args, "geoip_db", None),
        "poll_interval": getattr(args, "poll_interval", None),
    }
    if getattr(args, "demo", False):
        cli["demo_mode"] = True
    if getattr(args, "live", False):
        cli["demo_mode"] = False
    overrides.update({k: v for k, v in cli.items() if v is not None})
    return apply_overrides(cfg, overrides)


def load_settings(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> WebSettings:
    env = os.environ if env is None else env
    auth_enabled = _parse_bool(env.get("CYBERMAP_AUTH"), True)
    if getattr(args, "no_auth", False):
        auth_enabled = False
    username = getattr(args, "user", None) or env.get("CYBERMAP_USER") or "admin"
    password: str | None = getattr(args, "password", None)
    if password is None:
        password = env.get("CYBERMAP_PASSWORD")
    if not password:
        pw_file = env.get("CYBERMAP_PASSWORD_FILE")
        if pw_file:
            try:
                password = Path(pw_file).read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                raise ValueError(f"cannot read CYBERMAP_PASSWORD_FILE: {exc}") from exc
    settings = WebSettings(
        host=getattr(args, "host", None) or env.get("CYBERMAP_WEB_HOST") or "0.0.0.0",
        port=(
            getattr(args, "port", None)
            if getattr(args, "port", None) is not None
            else _env_int(env, "CYBERMAP_WEB_PORT", 8080)
        ),
        auth_enabled=auth_enabled,
        username=str(username),
        password=password or "",
        jpeg_quality=(
            getattr(args, "jpeg_quality", None)
            if getattr(args, "jpeg_quality", None) is not None
            else _env_int(env, "CYBERMAP_JPEG_QUALITY", DEFAULT_JPEG_QUALITY)
        ),
        max_width=(
            getattr(args, "max_width", None)
            if getattr(args, "max_width", None) is not None
            else _env_int(env, "CYBERMAP_MAX_WIDTH", DEFAULT_MAX_WIDTH)
        ),
        max_pixels=(
            getattr(args, "max_pixels", None)
            if getattr(args, "max_pixels", None) is not None
            else _env_int(env, "CYBERMAP_MAX_PIXELS", DEFAULT_MAX_PIXELS)
        ),
        max_streams=(
            getattr(args, "max_streams", None)
            if getattr(args, "max_streams", None) is not None
            else _env_int(env, "CYBERMAP_MAX_STREAMS", DEFAULT_MAX_STREAMS)
        ),
        idle_seconds=(
            getattr(args, "idle_seconds", None)
            if getattr(args, "idle_seconds", None) is not None
            else _env_float(env, "CYBERMAP_IDLE_SECONDS", DEFAULT_IDLE_SECONDS)
        ),
    )
    return settings.validate()


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------

def check_basic_auth(header: str | None, username: str, password: str) -> bool:
    """Constant-time HTTP Basic Auth check (both fields always compared)."""
    if not header:
        return False
    scheme, _, encoded = header.strip().partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    try:
        text = decoded.decode("utf-8")
    except UnicodeDecodeError:
        return False
    user, sep, passwd = text.partition(":")
    if not sep:
        return False
    user_ok = hmac.compare_digest(user.encode("utf-8"), str(username).encode("utf-8"))
    pass_ok = hmac.compare_digest(passwd.encode("utf-8"), str(password).encode("utf-8"))
    return bool(user_ok & pass_ok)


# ---------------------------------------------------------------------------
# Frame encoding and render hub
# ---------------------------------------------------------------------------

def encode_jpeg(frame: bytes, width: int, height: int, quality: int = DEFAULT_JPEG_QUALITY) -> bytes:
    from PIL import Image

    image = Image.frombuffer("RGBA", (width, height), frame, "raw", "RGBA", 0, 1).convert("RGB")
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=int(quality), optimize=False)
    return out.getvalue()


class _StreamState:
    def __init__(self, size: tuple[int, int], renderer: Any, quality: int):
        self.size = size
        self.width, self.height = size
        self.renderer = renderer
        self.quality = quality
        self.condition = threading.Condition()
        self.latest_jpeg: bytes | None = None
        self.version = 0
        self.subscribers = 0
        self.last_used = time.monotonic()
        self.closed = False

    def publish(self, jpeg: bytes) -> None:
        with self.condition:
            self.latest_jpeg = jpeg
            self.version += 1
            self.condition.notify_all()

    def wait_frame(self, after_version: int, timeout: float) -> tuple[bytes | None, int]:
        with self.condition:
            if self.closed:
                return None, self.version
            if self.latest_jpeg is None or self.version <= after_version:
                self.condition.wait_for(
                    lambda: self.closed
                    or (self.latest_jpeg is not None and self.version > after_version),
                    timeout=timeout,
                )
            if self.closed or self.latest_jpeg is None or self.version <= after_version:
                return None, self.version
            return self.latest_jpeg, self.version

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify_all()


class StreamHub:
    """Single telemetry collector fanning frames out to per-size renderers."""

    def __init__(
        self,
        cfg: Config,
        settings: WebSettings,
        plugin_dir: str | Path,
        data_dir: str | Path,
        resolver: GeoResolver,
    ):
        from .app import make_source

        self.cfg = cfg
        self.settings = settings
        self.plugin_dir = Path(plugin_dir)
        self.data_dir = Path(data_dir)
        self.resolver = resolver
        self.telemetry = Telemetry()
        self.source = make_source(cfg, self.telemetry, resolver)
        self._start_time = time.monotonic()
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown = threading.Event()
        self._streams: dict[tuple[int, int], _StreamState] = {}
        self._render_thread = threading.Thread(
            target=self._render_loop, name="cybermap-web-render", daemon=True
        )
        self._error_times: dict[tuple[int, int], float] = {}

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown.is_set()

    def start(self) -> None:
        self.source.start()
        self._render_thread.start()

    def stop(self) -> None:
        self._shutdown.set()
        self._wake.set()
        try:
            self.source.stop()
        except Exception:
            pass
        with self._lock:
            states = list(self._streams.values())
        for state in states:
            state.close()
        if self._render_thread.is_alive():
            self._render_thread.join(timeout=3.0)

    def _make_renderer(self, size: tuple[int, int]):
        from .render import Renderer

        rcfg = replace(self.cfg, width=size[0], height=size[1])
        rcfg.normalize()
        return Renderer(
            rcfg,
            self.plugin_dir,
            geo_ok=bool(self.resolver.available or rcfg.demo_mode),
            start_time=self._start_time,
        )

    def _normalize(self, width: int | str | None, height: int | str | None) -> tuple[int, int]:
        return normalize_viewport_size(
            width,
            height,
            max_width=self.settings.max_width,
            max_pixels=self.settings.max_pixels,
            default_width=self.cfg.width,
            default_height=self.cfg.height,
        )

    def _prune_idle_locked(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for key, state in list(self._streams.items()):
            if state.subscribers <= 0 and now - state.last_used >= self.settings.idle_seconds:
                self._streams.pop(key, None)
                state.close()

    @staticmethod
    def _size_distance(a: tuple[int, int], b: tuple[int, int]) -> float:
        ar_a = math.log(a[0] / max(1, a[1]))
        ar_b = math.log(b[0] / max(1, b[1]))
        area_a = math.log(max(1, a[0] * a[1]))
        area_b = math.log(max(1, b[0] * b[1]))
        return abs(ar_a - ar_b) + 0.10 * abs(area_a - area_b)

    def subscribe(self, width: int | str | None, height: int | str | None) -> tuple[_StreamState, tuple[int, int]]:
        size = self._normalize(width, height)
        with self._lock:
            self._prune_idle_locked()
            state = self._streams.get(size)
            if state is None:
                active = [s for s in self._streams.values() if s.subscribers > 0]
                if len(active) >= self.settings.max_streams:
                    state = min(active, key=lambda s: self._size_distance(s.size, size))
                    size = state.size
                else:
                    renderer = self._make_renderer(size)
                    state = _StreamState(size, renderer, self.settings.jpeg_quality)
                    self._streams[size] = state
            state.subscribers += 1
            state.last_used = time.monotonic()
        self._wake.set()
        return state, size

    def unsubscribe(self, state: _StreamState) -> None:
        with self._lock:
            state.subscribers = max(0, state.subscribers - 1)
            state.last_used = time.monotonic()
        self._wake.set()

    def snapshot_jpeg(self, width: int | str | None, height: int | str | None) -> bytes:
        size = self._normalize(width, height)
        with self._lock:
            state = self._streams.get(size)
            latest = state.latest_jpeg if state is not None and state.subscribers > 0 else None
        if latest is not None:
            return latest
        renderer = self._make_renderer(size)
        now = time.monotonic()
        snap = self.telemetry.snapshot()
        frame = renderer.render(now, 0.0, snap, [], wall=time.time())
        return encode_jpeg(frame, size[0], size[1], self.settings.jpeg_quality)

    def active_streams(self) -> list[dict[str, int]]:
        with self._lock:
            return [
                {
                    "width": s.width,
                    "height": s.height,
                    "subscribers": s.subscribers,
                    "fps": int(self.cfg.fps),
                }
                for s in self._streams.values()
                if s.subscribers > 0
            ]

    def stream_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._streams.values() if s.subscribers > 0)

    def cached_stream_count(self) -> int:
        with self._lock:
            return len(self._streams)

    def _render_loop(self) -> None:
        frame_interval = 1.0 / max(1, int(self.cfg.fps))
        next_frame = time.monotonic()
        last_now = next_frame
        while not self._shutdown.is_set():
            with self._lock:
                self._prune_idle_locked()
                active = [s for s in self._streams.values() if s.subscribers > 0]
            if not active:
                # No viewers: drop queued demo/live events and idle cheaply.
                self.telemetry.drain_events()
                self._wake.wait(0.25)
                self._wake.clear()
                next_frame = time.monotonic()
                last_now = next_frame
                continue
            now = time.monotonic()
            dt = min(0.25, max(0.0, now - last_now))
            last_now = now
            snap = self.telemetry.snapshot()
            events = self.telemetry.drain_events()
            wall = time.time()
            for state in active:
                if state.subscribers <= 0:
                    continue
                try:
                    frame = state.renderer.render(now, dt, snap, events, wall=wall)
                    jpeg = encode_jpeg(frame, state.width, state.height, state.quality)
                    state.publish(jpeg)
                    self._error_times.pop(state.size, None)
                except Exception as exc:  # keep the stream alive on transient errors
                    last = self._error_times.get(state.size, 0.0)
                    if time.monotonic() - last > 5.0:
                        logger.error("render error at %dx%d: %s: %s", state.width, state.height, type(exc).__name__, exc)
                        self._error_times[state.size] = time.monotonic()
            next_frame += frame_interval
            delay = next_frame - time.monotonic()
            if delay > 0.0:
                self._shutdown.wait(delay)
            else:
                next_frame = time.monotonic()


# ---------------------------------------------------------------------------
# HTTP application
# ---------------------------------------------------------------------------

PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Cybermap // Live Network Telemetry</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%23070b14'/%3E%3Ccircle cx='16' cy='16' r='10' fill='none' stroke='%2300f0ff' stroke-width='2'/%3E%3Ccircle cx='16' cy='16' r='3' fill='%23fcee0a'/%3E%3C/svg%3E">
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden; background: #05070d;
    overscroll-behavior: none;
  }
  #stage {
    position: fixed; inset: 0; width: 100vw; height: 100vh; height: 100dvh;
    background: #05070d; overflow: hidden;
  }
  #view {
    position: absolute; inset: 0; width: 100%; height: 100%;
    object-fit: fill; display: block; user-select: none; -webkit-user-drag: none;
    background: #05070d;
  }
  #overlay {
    position: absolute; inset: 0; z-index: 2;
    display: flex; flex-direction: column; gap: 14px;
    align-items: center; justify-content: center;
    background: rgba(5, 7, 13, .86);
    color: #00f0ff; font: 13px/1.2 "Share Tech Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    letter-spacing: .18em; text-align: center; padding: 24px;
    transition: opacity .25s ease;
  }
  #overlay.hidden { opacity: 0; pointer-events: none; }
  .radar {
    width: 42px; height: 42px; border-radius: 50%;
    border: 1px solid rgba(0, 240, 255, .55);
    box-shadow: 0 0 22px rgba(0, 240, 255, .25), inset 0 0 16px rgba(0, 240, 255, .18);
    position: relative;
  }
  .radar::before {
    content: ""; position: absolute; inset: 5px; border-radius: 50%;
    border: 1px solid rgba(252, 238, 10, .35);
  }
  .radar::after {
    content: ""; position: absolute; left: 50%; top: 50%; width: 18px; height: 2px;
    background: linear-gradient(90deg, rgba(0,240,255,.95), rgba(0,240,255,0));
    transform-origin: 0 50%; animation: sweep 1.4s linear infinite;
  }
  @keyframes sweep { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
</style>
</head>
<body>
<main id="stage">
  <img id="view" alt="Cybermap live network telemetry" draggable="false">
  <div id="overlay"><div class="radar"></div><div id="status">CONNECTING...</div></div>
</main>
<script>
(function () {
  var img = document.getElementById('view');
  var overlay = document.getElementById('overlay');
  var statusEl = document.getElementById('status');
  var resizeTimer = 0;
  var retryTimer = 0;
  var hideTimer = 0;
  var retries = 0;
  var currentKey = '';
  var hasFrame = false;

  function targetSize() {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = Math.max(1, Math.round(window.innerWidth * dpr));
    var h = Math.max(1, Math.round(window.innerHeight * dpr));
    return [w, h];
  }

  function hideOverlay() {
    clearTimeout(hideTimer);
    overlay.classList.add('hidden');
  }

  function showOverlay(text) {
    clearTimeout(hideTimer);
    statusEl.textContent = text;
    overlay.classList.remove('hidden');
  }

  function connect(force) {
    clearTimeout(resizeTimer);
    clearTimeout(retryTimer);
    var size = targetSize();
    var key = size[0] + 'x' + size[1];
    if (!force && key === currentKey) return;
    currentKey = key;
    if (!hasFrame) showOverlay('CONNECTING // ' + size[0] + 'x' + size[1]);
    img.src = '/stream.mjpg?w=' + size[0] + '&h=' + size[1] + '&t=' + Date.now();
    // Browsers do not reliably emit load for multipart/x-mixed-replace; the
    // stream is a single long-lived response, so reveal the image shortly
    // after the first frame is expected and keep error reconnect explicit.
    clearTimeout(hideTimer);
    hideTimer = setTimeout(function () {
      hasFrame = true;
      hideOverlay();
    }, 1400);
  }

  function schedule(delay) {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { connect(false); }, delay);
  }

  img.addEventListener('load', function () {
    hasFrame = true;
    retries = 0;
    hideOverlay();
  });

  img.addEventListener('error', function () {
    hasFrame = false;
    showOverlay('RECONNECTING...');
    var delay = Math.min(6000, Math.round(700 * Math.pow(1.7, Math.min(retries, 8))));
    retries += 1;
    clearTimeout(retryTimer);
    retryTimer = setTimeout(function () { connect(true); }, delay);
  });

  window.addEventListener('resize', function () { schedule(280); }, { passive: true });
  window.addEventListener('orientationchange', function () { schedule(350); });
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', function () { schedule(300); });
  }
  connect(true);
})();
</script>
</body>
</html>
"""

CSP_HEADER = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
)


class WebApplication:
    def __init__(
        self,
        cfg: Config,
        settings: WebSettings,
        plugin_dir: str | Path,
        data_dir: str | Path,
        resolver: GeoResolver,
        hub: StreamHub | None = None,
    ):
        self.cfg = cfg
        self.settings = settings
        self.plugin_dir = Path(plugin_dir)
        self.data_dir = Path(data_dir)
        self.resolver = resolver
        self.hub = hub or StreamHub(cfg, settings, plugin_dir, data_dir, resolver)
        self._started = False

    def start(self) -> None:
        if not self._started:
            self.hub.start()
            self._started = True

    def stop(self) -> None:
        if self._started:
            self.hub.stop()
            self._started = False
        try:
            self.resolver.close()
        except Exception:
            pass

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "cybermap-web",
            "version": __version__,
            "demo": bool(self.cfg.demo_mode),
            "auth": bool(self.settings.auth_enabled),
            "streams": self.hub.stream_count(),
            "max_streams": self.settings.max_streams,
        }


class CybermapHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: WebApplication):
        self.app = app
        super().__init__(server_address, CybermapRequestHandler)


class CybermapRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"CybermapWeb/{__version__}"
    sys_version = ""
    app: WebApplication

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------- utilities
    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: Mapping[str, str] | None = None,
        *,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _authorized(self) -> bool:
        settings = self.server.app.settings
        if not settings.auth_enabled:
            return True
        return check_basic_auth(self.headers.get("Authorization"), settings.username, settings.password)

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        body = b"Authentication required\n"
        self._send(
            401,
            body,
            "text/plain; charset=utf-8",
            {"WWW-Authenticate": 'Basic realm="Cybermap", charset="UTF-8"'},
        )
        return False

    @staticmethod
    def _requested_size(query: dict[str, list[str]], cfg: Config) -> tuple[int | None, int | None]:
        def pick(names: tuple[str, ...]) -> int | None:
            for name in names:
                values = query.get(name)
                if values and values[0] != "":
                    try:
                        return int(float(values[0]))
                    except ValueError:
                        continue
            return None

        width = pick(("w", "width"))
        height = pick(("h", "height"))
        if width is None and height is None:
            return cfg.width, cfg.height
        return width, height

    # -------------------------------------------------------------- routing
    def do_GET(self) -> None:  # noqa: N802
        self._handle(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head_only=True)

    def _handle(self, *, head_only: bool) -> None:
        app = self.server.app
        parts = urlsplit(self.path)
        path = parts.path or "/"
        query = parse_qs(parts.query, keep_blank_values=True)

        if path == "/healthz":
            body = json.dumps(app.health(), separators=(",", ":")).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8", head_only=head_only)
            return

        if path == "/favicon.ico":
            if not self._require_auth():
                return
            self.send_response(204)
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            return

        if not self._require_auth():
            return

        if path in ("/", "/index.html"):
            body = PAGE_HTML.encode("utf-8")
            self._send(
                200,
                body,
                "text/html; charset=utf-8",
                {
                    "Content-Security-Policy": CSP_HEADER,
                    "X-Frame-Options": "DENY",
                },
                head_only=head_only,
            )
            return

        if path == "/snapshot.jpg":
            if head_only:
                self._send(405, b"Method not allowed\n", "text/plain; charset=utf-8", {"Allow": "GET"})
                return
            width, height = self._requested_size(query, app.cfg)
            jpeg = app.hub.snapshot_jpeg(width, height)
            self._send(200, jpeg, "image/jpeg", {"Cache-Control": "no-store"}, head_only=False)
            return

        if path == "/stream.mjpg":
            if head_only:
                self._send(405, b"Method not allowed\n", "text/plain; charset=utf-8", {"Allow": "GET"})
                return
            width, height = self._requested_size(query, app.cfg)
            self._stream_mjpeg(width, height)
            return

        self._send(404, b"Not found\n", "text/plain; charset=utf-8", head_only=head_only)

    def _stream_mjpeg(self, width: int | None, height: int | None) -> None:
        app = self.server.app
        state, size = app.hub.subscribe(width, height)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Cybermap-Width", str(size[0]))
            self.send_header("X-Cybermap-Height", str(size[1]))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            last_version = -1
            first = True
            while not app.hub.shutdown_requested:
                jpeg, version = state.wait_frame(last_version, timeout=15.0 if first else 1.0)
                if jpeg is None:
                    if state.closed or app.hub.shutdown_requested:
                        break
                    if first:
                        break
                    continue
                first = False
                last_version = version
                chunk_header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(jpeg)).encode("ascii") + b"\r\n\r\n"
                )
                self.wfile.write(chunk_header + jpeg + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            app.hub.unsubscribe(state)


def create_server(app: WebApplication, host: str | None = None, port: int | None = None) -> CybermapHTTPServer:
    bind_host = app.settings.host if host is None else host
    bind_port = app.settings.port if port is None else int(port)
    return CybermapHTTPServer((bind_host, bind_port), app)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="cybermap_web",
        description="Cybermap authenticated web visualization / MJPEG server",
    )
    ap.add_argument("--plugin-dir", help="Plugin root directory (assets, fonts)")
    ap.add_argument("--data-dir", help="Writable data directory (fonts cache, GeoIP DB)")
    ap.add_argument("--config", help="Optional JSON config (defaults + env override it)")
    ap.add_argument("--host", help="Bind address (default 0.0.0.0, env CYBERMAP_WEB_HOST)")
    ap.add_argument("--port", type=int, help="Listen port (default 8080, env CYBERMAP_WEB_PORT)")
    ap.add_argument("--width", type=int, help="Default stream width")
    ap.add_argument("--height", type=int, help="Default stream height")
    ap.add_argument("--fps", type=int, help="Target frames per second")
    ap.add_argument("--palette", help="netrunner | synthwave | ghost")
    ap.add_argument("--motion", help="calm | normal | hyper")
    ap.add_argument("--demo", action="store_true", help="Force synthetic demo traffic")
    ap.add_argument("--live", action="store_true", help="Force real socket telemetry")
    ap.add_argument("--geoip-db", help="Path to a DB-IP Lite / GeoLite2 City MMDB")
    ap.add_argument("--poll-interval", type=float, help="Seconds between ss polls")
    ap.add_argument("--jpeg-quality", type=int, help="JPEG quality 20-95 (default 75)")
    ap.add_argument("--max-width", type=int, help="Maximum rendered width (default 1920)")
    ap.add_argument("--max-pixels", type=int, help="Maximum rendered pixels (default 2073600)")
    ap.add_argument("--max-streams", type=int, help="Distinct concurrent stream sizes (default 4)")
    ap.add_argument("--idle-seconds", type=float, help="Seconds before an idle renderer is released (default 8)")
    ap.add_argument("--no-auth", action="store_true", help="Disable HTTP Basic Auth (trusted LAN only)")
    ap.add_argument("--user", help="HTTP Basic Auth username (env CYBERMAP_USER)")
    ap.add_argument("--password", help="HTTP Basic Auth password (prefer env CYBERMAP_PASSWORD)")
    return ap.parse_args(argv)


def resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    plugin_dir = Path(args.plugin_dir) if args.plugin_dir else Path(__file__).resolve().parent.parent
    if args.data_dir:
        data_dir = Path(args.data_dir)
    else:
        data_dir = Path(os.environ.get("CYBERMAP_DATA_DIR") or "/data")
        if not data_dir.exists() and not os.access(data_dir.parent, os.W_OK):
            state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
            data_dir = Path(state_home) / "noctalia" / "plugins" / "data" / "xkill" / "cybermap"
    return plugin_dir, data_dir


def build_application(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[WebApplication, CybermapHTTPServer]:
    plugin_dir, data_dir = resolve_paths(args)
    configure_fonts(plugin_dir, data_dir)
    cfg = load_config(args, env)
    settings = load_settings(args, env)
    db = find_geoip_db(cfg.geoip_db, data_dir, plugin_dir)
    resolver = GeoResolver(db)
    if resolver.available:
        logger.info("geoip: using %s", resolver.db_path)
    elif not cfg.demo_mode:
        logger.warning(
            "geoip: database not found (Docker/CasaOS: set CYBERMAP_FETCH_GEOIP=1 "
            "or run /app/scripts/fetch-geoip.sh /data/geoip); showing raw IPs only"
        )
    app = WebApplication(cfg, settings, plugin_dir, data_dir, resolver)
    try:
        server = create_server(app)
    except OSError as exc:
        try:
            resolver.close()
        except Exception:
            pass
        reason = exc.strerror or str(exc)
        raise ValueError(
            f"cannot listen on {settings.host}:{settings.port} ({reason}); "
            "set --port or CYBERMAP_WEB_PORT to a free port"
        ) from exc
    return app, server


def _configure_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="[%(asctime)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    logging.getLogger("cybermap.web").setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = parse_args(argv)
    try:
        app, server = build_application(args)
    except ValueError as exc:
        logger.error("configuration error: %s", exc)
        return 2

    settings = app.settings
    cfg = app.cfg
    if not settings.auth_enabled:
        logger.warning("authentication is DISABLED (CYBERMAP_AUTH=off); use only on a trusted LAN")
    elif len(settings.password) < 8:
        logger.warning("CYBERMAP_PASSWORD is shorter than 8 characters; use a stronger password")
    elif settings.password.lower() in {"changeme", "change-me", "change-this-password"}:
        logger.warning("CYBERMAP_PASSWORD is still the default/placeholder value; change it before exposing the web UI")

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        if stop_event.is_set():
            return
        stop_event.set()
        threading.Thread(target=server.shutdown, name="cybermap-web-shutdown", daemon=True).start()

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _handle_signal)
        try:
            signal.signal(signal.SIGHUP, _handle_signal)
        except (AttributeError, ValueError):
            pass
    except ValueError:
        pass  # not in the main thread (tests)

    host, port = server.server_address[:2]
    logger.info(
        "cybermap web %s listening on http://%s:%s (demo=%s, auth=%s, max_width=%d, max_streams=%d, jpeg_quality=%d)",
        __version__,
        host,
        port,
        cfg.demo_mode,
        "on" if settings.auth_enabled else "off",
        settings.max_width,
        settings.max_streams,
        settings.jpeg_quality,
    )
    if settings.auth_enabled:
        logger.info("login user: %s (password from CYBERMAP_PASSWORD)", settings.username)
    app.start()
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        app.stop()
        server.server_close()
        logger.info("web server stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
