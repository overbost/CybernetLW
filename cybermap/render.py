"""Cairo renderer for the Cybermap live wallpaper.

The static scene (ocean, land, graticule, HUD chrome, panels, CRT treatment) is
rasterised once into a base surface. Every frame copies that base and draws the
animated layers on top: scan beam, radar sweep, traffic arcs, pulse packets,
nodes, ripples, map labels and the dynamic HUD (clock, rates, feed, sparkline).

Colour trick: cairo's ARGB32 surface stores pixels as B,G,R,A in memory while
Noctalia's pixel stream expects R,G,B,A. Every cairo colour in this module is
therefore passed through ``sw()`` which swaps red and blue, so the raw surface
buffer *is* the RGBA frame and no per-frame channel conversion is needed.
"""

from __future__ import annotations

import math
import random
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import cairo
import numpy as np

from . import __version__
from .config import Config
from .geo import (
    LAT_BOTTOM,
    LAT_TOP,
    MapRect,
    asset_path,
    load_geojson_polygons,
)
from .geoip import GeoLocation
from .network import Snapshot, TrafficEvent
from .palettes import Palette, get_palette

FONT_DISPLAY = "Chakra Petch"
FONT_MONO = "Share Tech Mono"

MOTION_SPEED = {"calm": 0.65, "normal": 1.0, "hyper": 1.6}
TAU = math.pi * 2.0
FEED_EXPIRE = 22.0
FEED_ROWS = 4
FEED_MIN_GAP = 0.24
HISTORY_SAMPLES = 120
HISTORY_INTERVAL = 0.5
RATE_FLOOR = 4096.0

_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

_HEX_CACHE: dict[str, tuple[float, float, float]] = {}


def solar_position(wall: float) -> tuple[float, float]:
    """Approximate subsolar point (latitude, longitude) in degrees for a UTC time."""
    dt = datetime.fromtimestamp(wall, tz=timezone.utc)
    day_of_year = dt.timetuple().tm_yday
    hour = dt.hour + dt.minute / 60.0 + dt.second / 3600.0 + dt.microsecond / 3_600_000_000.0
    gamma = TAU / 365.0 * (day_of_year - 1 + (hour - 12.0) / 24.0)
    eq_minutes = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.001480 * math.sin(3.0 * gamma)
    )
    lon = -15.0 * (hour + eq_minutes / 60.0 - 12.0)
    lon = ((lon + 180.0) % 360.0) - 180.0
    return math.degrees(decl), lon


def solar_elevation(lat: float, lon: float, sub_lat: float, sub_lon: float) -> float:
    """Solar elevation in degrees at a location for a given subsolar point."""
    phi = math.radians(lat)
    dec = math.radians(sub_lat)
    hour = math.radians(((lon - sub_lon + 180.0) % 360.0) - 180.0)
    sin_alt = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(hour)
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))


def terminator_latitude(lon: float, sub_lat: float, sub_lon: float) -> float:
    """Latitude of the day/night terminator at a given longitude."""
    hour = math.radians(((lon - sub_lon + 180.0) % 360.0) - 180.0)
    dec = math.radians(sub_lat)
    if abs(dec) < 1e-6:
        dec = 1e-6 if sub_lat >= 0.0 else -1e-6
    # Solar altitude is zero on the terminator:
    # sin(lat)sin(dec) + cos(lat)cos(dec)cos(H) = 0 -> tan(lat) = -cos(H)/tan(dec)
    return math.degrees(math.atan(-math.cos(hour) / math.tan(dec)))


def _hex(hexcolor: str) -> tuple[float, float, float]:
    cached = _HEX_CACHE.get(hexcolor)
    if cached is not None:
        return cached
    value = hexcolor.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    try:
        r = int(value[0:2], 16) / 255.0
        g = int(value[2:4], 16) / 255.0
        b = int(value[4:6], 16) / 255.0
    except (ValueError, IndexError):
        r = g = b = 1.0
    result = (r, g, b)
    _HEX_CACHE[hexcolor] = result
    return result


def ascii_upper(text: str) -> str:
    """Uppercase ASCII-only text (bundled fonts have limited glyph sets)."""
    norm = unicodedata.normalize("NFKD", str(text))
    return norm.encode("ascii", "ignore").decode("ascii").upper()


def fmt_bytes(value: float) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if not math.isfinite(number) or number < 0:
        number = 0.0
    if number < 1024:
        return f"{int(round(number))} B"
    for unit in ("KB", "MB", "GB", "TB"):
        number /= 1024.0
        if number < 1024 or unit == "TB":
            if number >= 100:
                return f"{number:.0f} {unit}"
            if number >= 10:
                return f"{number:.1f} {unit}"
            return f"{number:.2f} {unit}"
    return "0 B"


def fmt_rate(bps: float) -> str:
    return fmt_bytes(bps) + "/s"


def fmt_uptime(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _round_rect(ctx: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


@dataclass
class Pulse:
    t: float
    trail_t: float
    speed: float  # pixels per second
    delay: float
    factor: float


@dataclass
class Arc:
    node_key: str
    direction: str
    color: str
    x0: float
    y0: float
    x1: float
    y1: float
    x2: float
    y2: float
    length: float
    heat: float = 1.0
    pulses: list[Pulse] = field(default_factory=list)


@dataclass
class Node:
    key: str
    label: str
    lat: float
    lon: float
    x: float
    y: float
    in_bytes: int = 0
    out_bytes: int = 0
    heat: float = 0.0
    last_seen: float = 0.0
    ripples: list[list[float]] = field(default_factory=list)
    color: str = "#00f0ff"


@dataclass
class FeedEntry:
    clock: str
    direction: str
    size: int
    label: str
    process: str
    born: float
    slot: float = -0.9


@dataclass
class _HomeLabelBox:
    x: float
    y: float
    w: float
    h: float
    text: str
    sub: str


class Renderer:
    def __init__(
        self,
        cfg: Config,
        plugin_dir: str | Path,
        *,
        geo_ok: bool = False,
        start_time: float | None = None,
    ):
        self.cfg = cfg
        self.plugin_dir = Path(plugin_dir)
        self.p: Palette = get_palette(cfg.palette)
        self.W = int(cfg.width)
        self.H = int(cfg.height)
        self.motion = MOTION_SPEED.get(cfg.motion, 1.0)
        self.t0 = time.monotonic() if start_time is None else start_time
        self._rng = random.Random(cfg.stream_seed)

        # ---- layout (designed at 1920x1080, scaled uniformly by u) --------
        # Narrow/square viewports (portrait phones, split screens) switch to a
        # compact layout with stacked bottom panels and a two-row header; wide
        # viewports keep the classic 16:9 HUD and stretch the map over the full
        # browser width instead of pillarboxing it.
        ratio = self.W / max(1.0, float(self.H))
        self.compact = ratio < 1.10
        if self.compact:
            self.u = min(self.H / 1080.0, self.W / 640.0)
        else:
            self.u = self.H / 1080.0
        u = self.u
        self.rule_y = (162.0 if self.compact else 142.0) * u
        self.clock_size = (42.0 if self.compact else 46.0) * u
        if self.compact:
            side = 24.0 * u
            map_x = 12.0 * u
            map_w = self.W - 2.0 * map_x
            map_top = 172.0 * u
            panel_h = 144.0 * u
            panel_gap = 10.0 * u
            bottom_margin = 24.0 * u
            stats_top = self.H - bottom_margin - panel_h
            self.stats_rect = (side, stats_top, self.W - 2.0 * side, panel_h)
            if cfg.show_feed:
                feed_top = stats_top - panel_gap - panel_h
                self.feed_rect = (side, feed_top, self.W - 2.0 * side, panel_h)
                map_bottom = feed_top - 12.0 * u
            else:
                self.feed_rect = (0.0, 0.0, 0.0, 0.0)
                map_bottom = stats_top - 12.0 * u
        else:
            side = 64.0 * u
            map_x = 44.0 * u
            map_w = self.W - 2.0 * map_x
            map_top = 150.0 * u
            map_bottom = self.H - 206.0 * u
            panel_top = self.H - 188.0 * u
            self.feed_rect = (side, panel_top, 560.0 * u, 144.0 * u)
            self.stats_rect = (self.W - side - 430.0 * u, panel_top, 430.0 * u, 144.0 * u)
        self.side = side
        self.map_rect = MapRect(x=map_x, y=map_top, w=map_w, h=max(80.0 * u, map_bottom - map_top))
        self.home = self.map_rect.project(cfg.home_lat, cfg.home_lon)
        self.card_w = 268.0 * u
        self.card_h = 78.0 * u
        self.card_gap = 14.0 * u
        self.card_in = (self.map_rect.x + 18.0 * u, self.map_rect.y + 18.0 * u)
        self.card_out = (self.card_in[0] + self.card_w + self.card_gap, self.card_in[1])

        # ---- surfaces ------------------------------------------------------
        self.surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.W, self.H)
        self.ctx = cairo.Context(self.surface)
        self.ctx.set_antialias(cairo.ANTIALIAS_GOOD)

        self._land_polys = self._project_polygons(asset_path(self.plugin_dir, "ne_110m_land.geojson"))
        self._country_polys = self._project_polygons(
            asset_path(self.plugin_dir, "ne_110m_admin_0_countries.geojson")
        )

        # ---- dynamic state --------------------------------------------------
        self.arcs: dict[tuple[str, str], Arc] = {}
        self.nodes: dict[str, Node] = {}
        self.feed: list[FeedEntry] = []
        self.feed_queue: deque[FeedEntry] = deque(maxlen=16)
        self._feed_release_at = -1e9
        self.home_ripples: list[list[float]] = []
        self.history: deque[tuple[float, float]] = deque(
            [(0.0, 0.0)] * HISTORY_SAMPLES, maxlen=HISTORY_SAMPLES
        )
        self._sample_t = 0.0
        self.disp_up = 0.0
        self.disp_down = 0.0
        self.geo_ok = geo_ok
        self._pulse_count = 0
        self._dn_surface: cairo.ImageSurface | None = None
        self._dn_wall: float | None = None
        self._dn_solar: tuple[float, float] | None = None

        # ---- static pieces built with the measuring context -----------------
        self.home_box = self._layout_home_box()
        self._fixed_avoid = self._fixed_avoid_rects()
        self.base = self._build_base()

    # ------------------------------------------------------------------ utils
    def sw(self, hexcolor: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
        """Colour tuple for cairo with R/B swapped (see module docstring)."""
        r, g, b = _hex(hexcolor)
        return (b, g, r, max(0.0, min(1.0, alpha)))

    def _project_polygons(self, path: Path) -> list[list[list[tuple[float, float]]]]:
        out: list[list[list[tuple[float, float]]]] = []
        for poly in load_geojson_polygons(str(path)):
            projected: list[list[tuple[float, float]]] = []
            for ring in poly:
                pts = [self.map_rect.project_raw(lat, lon) for lon, lat in ring]
                if len(pts) >= 3:
                    projected.append(pts)
            if projected:
                out.append(projected)
        return out

    @staticmethod
    def _trace_polys(ctx: cairo.Context, polys: list[list[list[tuple[float, float]]]]) -> None:
        for poly in polys:
            for ring in poly:
                ctx.move_to(*ring[0])
                for pt in ring[1:]:
                    ctx.line_to(*pt)
                ctx.close_path()

    def _text_width(self, ctx: cairo.Context, text: str) -> float:
        return float(ctx.text_extents(text).x_advance)

    def _tracked(
        self,
        ctx: cairo.Context,
        text: str,
        x: float,
        y: float,
        tracking: float,
        hexcolor: str,
        alpha: float = 1.0,
        align: str = "left",
    ) -> float:
        """Draw letter-spaced text; returns total width."""
        widths = [self._text_width(ctx, ch) for ch in text]
        total = sum(widths) + tracking * max(0, len(text) - 1)
        if align == "right":
            x -= total
        elif align == "center":
            x -= total / 2.0
        ctx.set_source_rgba(*self.sw(hexcolor, alpha))
        for ch, advance in zip(text, widths):
            if ch != " ":
                ctx.move_to(x, y)
                ctx.show_text(ch)
            x += advance + tracking
        return total

    def _dot(self, ctx: cairo.Context, x: float, y: float, r: float, hexcolor: str, alpha: float = 1.0) -> None:
        ctx.set_source_rgba(*self.sw(hexcolor, alpha))
        ctx.new_sub_path()
        ctx.arc(x, y, max(0.0, r), 0.0, TAU)
        ctx.fill()

    def _ring(
        self,
        ctx: cairo.Context,
        x: float,
        y: float,
        r: float,
        hexcolor: str,
        alpha: float,
        width: float,
    ) -> None:
        ctx.set_source_rgba(*self.sw(hexcolor, alpha))
        ctx.set_line_width(max(0.3, width))
        ctx.new_sub_path()
        ctx.arc(x, y, max(0.0, r), 0.0, TAU)
        ctx.stroke()

    def _truncate(self, ctx: cairo.Context, text: str, max_width: float) -> str:
        if max_width <= 0:
            return ""
        if self._text_width(ctx, text) <= max_width:
            return text
        ellipsis = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = text[:mid].rstrip() + ellipsis
            if self._text_width(ctx, candidate) <= max_width:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo].rstrip() + ellipsis) if lo > 0 else ellipsis

    # -------------------------------------------------------------- base scene
    def _layout_home_box(self) -> _HomeLabelBox:
        ctx = self.ctx
        u = self.u
        text = ascii_upper(self.cfg.home_label)[:34] or "HOME NODE"
        sub = "NODE 01 // ORIGIN"
        ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(15.0 * u)
        tw = self._text_width(ctx, text)
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.0 * u)
        sw = self._text_width(ctx, sub)
        bw = max(tw, sw) + 26.0 * u
        bh = 40.0 * u
        hx, hy = self.home
        mr = self.map_rect
        bx = hx + 28.0 * u
        by = hy - bh - 16.0 * u
        if bx + bw > mr.x + mr.w - 10.0 * u:
            bx = hx - 28.0 * u - bw
        bx = max(mr.x + 10.0 * u, bx)
        if by < mr.y + 10.0 * u:
            by = hy + 20.0 * u
        return _HomeLabelBox(x=bx, y=by, w=bw, h=bh, text=text, sub=sub)

    def _fixed_avoid_rects(self) -> list[tuple[float, float, float, float]]:
        u = self.u
        rects = [
            # rate cards + pills strip inside the map
            (self.card_in[0] - 6 * u, self.card_in[1] - 6 * u, 2 * self.card_w + self.card_gap + 12 * u, self.card_h + 48 * u),
        ]
        return rects

    def _build_base(self) -> cairo.ImageSurface:
        W, H, u, p, mr = self.W, self.H, self.u, self.p, self.map_rect
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
        ctx = cairo.Context(surf)
        ctx.set_antialias(cairo.ANTIALIAS_GOOD)
        hx, hy = self.home

        # 1. Background + ambient glow -------------------------------------
        ctx.set_source_rgba(*self.sw(p.bg, 1.0))
        ctx.paint()
        rg = cairo.RadialGradient(hx, hy, 0.0, hx, hy, max(0.55 * W, 520.0 * u))
        rg.add_color_stop_rgba(0.0, *self.sw(p.glow, 0.70))
        rg.add_color_stop_rgba(0.45, *self.sw(p.glow, 0.30))
        rg.add_color_stop_rgba(1.0, *self.sw(p.bg, 0.0))
        ctx.set_source(rg)
        ctx.paint()

        # 2. Map interior ----------------------------------------------------
        ctx.save()
        ctx.rectangle(mr.x, mr.y, mr.w, mr.h)
        ctx.clip()

        lg = cairo.LinearGradient(0.0, mr.y, 0.0, mr.y + mr.h)
        lg.add_color_stop_rgba(0.0, *self.sw(p.ocean, 1.0))
        lg.add_color_stop_rgba(1.0, *self.sw(p.bg, 1.0))
        ctx.set_source(lg)
        ctx.paint()

        rg = cairo.RadialGradient(hx, hy, 0.0, hx, hy, max(mr.w * 0.36, 420.0 * u))
        rg.add_color_stop_rgba(0.0, *self.sw(p.glow, 0.95))
        rg.add_color_stop_rgba(0.5, *self.sw(p.glow, 0.40))
        rg.add_color_stop_rgba(1.0, *self.sw(p.glow, 0.0))
        ctx.set_source(rg)
        ctx.paint()

        # Dot matrix (visible mostly in the ocean, under land fill).
        spacing = 48.0 * u
        ctx.new_path()
        x = mr.x + spacing * 0.5
        while x < mr.x + mr.w:
            y = mr.y + spacing * 0.5
            while y < mr.y + mr.h:
                ctx.rectangle(x - 0.8 * u, y - 0.8 * u, 1.6 * u, 1.6 * u)
                y += spacing
            x += spacing
        ctx.set_source_rgba(*self.sw(p.grid, 0.34))
        ctx.fill()

        # Graticule
        if self.cfg.show_grid:
            ctx.set_line_width(0.9 * u)
            ctx.new_path()
            for lon in range(-180, 181, 15):
                x = mr.x + (lon + 180.0) / 360.0 * mr.w
                ctx.move_to(x, mr.y)
                ctx.line_to(x, mr.y + mr.h)
            lat = -60
            while lat <= 75:
                y = mr.project_raw(lat, 0.0)[1]
                ctx.move_to(mr.x, y)
                ctx.line_to(mr.x + mr.w, y)
                lat += 15
            ctx.set_source_rgba(*self.sw(p.grid, 0.38))
            ctx.stroke()

            # Stronger reference lines: equator and prime meridian / tropics.
            ctx.new_path()
            y0 = mr.project_raw(0.0, 0.0)[1]
            ctx.move_to(mr.x, y0)
            ctx.line_to(mr.x + mr.w, y0)
            x0 = mr.x + mr.w * 0.5
            ctx.move_to(x0, mr.y)
            ctx.line_to(x0, mr.y + mr.h)
            ctx.set_source_rgba(*self.sw(p.edge, 0.22))
            ctx.set_line_width(1.1 * u)
            ctx.stroke()

        # Land mass ----------------------------------------------------------
        land = self._land_polys
        if land:
            ctx.new_path()
            self._trace_polys(ctx, land)
            lg = cairo.LinearGradient(0.0, mr.y, 0.0, mr.y + mr.h)
            lg.add_color_stop_rgba(0.0, *self.sw(p.land_hi, 1.0))
            lg.add_color_stop_rgba(0.52, *self.sw(p.land, 1.0))
            lg.add_color_stop_rgba(1.0, *self.sw(p.land, 1.0))
            ctx.set_source(lg)
            ctx.fill()

            # Soft glow inside the land near home.
            ctx.save()
            ctx.new_path()
            self._trace_polys(ctx, land)
            ctx.clip()
            rg = cairo.RadialGradient(hx, hy, 0.0, hx, hy, 340.0 * u)
            rg.add_color_stop_rgba(0.0, *self.sw(p.edge, 0.13))
            rg.add_color_stop_rgba(1.0, *self.sw(p.edge, 0.0))
            ctx.set_source(rg)
            ctx.paint()
            ctx.restore()

            # Coastline: wide faint passes for glow + crisp bright edge.
            for width, alpha in ((9.0, 0.045), (5.0, 0.07), (2.4, 0.17), (1.15, 0.88)):
                ctx.new_path()
                self._trace_polys(ctx, land)
                ctx.set_line_width(width * u)
                ctx.set_source_rgba(*self.sw(p.edge, alpha))
                ctx.stroke()

        # Country borders
        if self._country_polys:
            ctx.new_path()
            self._trace_polys(ctx, self._country_polys)
            ctx.set_line_width(0.8 * u)
            ctx.set_source_rgba(*self.sw(p.border, 0.55))
            ctx.stroke()

        ctx.restore()  # map clip

        # Graticule labels inside the map edges.
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(10.0 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.72))
        lon_labels = range(-120, 180, 60) if self.compact else range(-150, 180, 30)
        for lon in lon_labels:
            if lon == 0:
                label = "0°"
            else:
                label = f"{abs(lon)}°{'W' if lon < 0 else 'E'}"
            x = mr.x + (lon + 180.0) / 360.0 * mr.w
            tw = self._text_width(ctx, label)
            ctx.move_to(x - tw / 2.0, mr.y + mr.h - 6.0 * u)
            ctx.show_text(label)
        for lat in (60, 30, 0, -30, -60):
            label = "0°" if lat == 0 else f"{abs(lat)}°{'N' if lat > 0 else 'S'}"
            y = mr.project_raw(lat, 0.0)[1]
            ctx.move_to(mr.x + 7.0 * u, y - 4.5 * u)
            ctx.show_text(label)

        # Map frame + corner brackets + edge ticks.
        ctx.rectangle(mr.x + 0.5, mr.y + 0.5, mr.w - 1.0, mr.h - 1.0)
        ctx.set_line_width(1.0 * u)
        ctx.set_source_rgba(*self.sw(p.edge, 0.22))
        ctx.stroke()

        # Edge ticks every 5 degrees (top/bottom: longitude; left/right: latitude).
        ctx.set_source_rgba(*self.sw(p.edge, 0.36))
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        tick_step = 15 if self.compact else 5
        for lon in range(-180, 181, tick_step):
            x = mr.x + (lon + 180.0) / 360.0 * mr.w
            ctx.move_to(x, mr.y)
            ctx.line_to(x, mr.y + 4.0 * u)
            ctx.move_to(x, mr.y + mr.h)
            ctx.line_to(x, mr.y + mr.h - 4.0 * u)
        lat = -60
        while lat <= 84:
            y = mr.project_raw(lat, 0.0)[1]
            ctx.move_to(mr.x, y)
            ctx.line_to(mr.x + 4.0 * u, y)
            ctx.move_to(mr.x + mr.w, y)
            ctx.line_to(mr.x + mr.w - 4.0 * u, y)
            lat += tick_step
        ctx.stroke()

        br = 22.0 * u
        ctx.set_source_rgba(*self.sw(p.edge, 0.9))
        ctx.set_line_width(2.2 * u)
        corners = (
            (mr.x, mr.y, 1, 1),
            (mr.x + mr.w, mr.y, -1, 1),
            (mr.x, mr.y + mr.h, 1, -1),
            (mr.x + mr.w, mr.y + mr.h, -1, -1),
        )
        for cx, cy, sx, sy in corners:
            ctx.new_path()
            ctx.move_to(cx + sx * br, cy)
            ctx.line_to(cx, cy)
            ctx.line_to(cx, cy + sy * br)
            ctx.stroke()
            # small inner ticks
            ctx.set_source_rgba(*self.sw(p.edge, 0.35))
            ctx.set_line_width(1.2 * u)
            ctx.new_path()
            ctx.move_to(cx + sx * (br + 7 * u), cy)
            ctx.line_to(cx + sx * (br + 13 * u), cy)
            ctx.move_to(cx, cy + sy * (br + 7 * u))
            ctx.line_to(cx, cy + sy * (br + 13 * u))
            ctx.stroke()
            ctx.set_source_rgba(*self.sw(p.edge, 0.9))
            ctx.set_line_width(2.2 * u)

        # 3. Top HUD: brand ----------------------------------------------------
        icon_x, icon_y, icon_r = self.side + 22.0 * u, 88.0 * u, 19.0 * u
        # glow
        self._ring(ctx, icon_x, icon_y, icon_r + 6.0 * u, p.edge, 0.10, 7.0 * u)
        self._ring(ctx, icon_x, icon_y, icon_r, p.edge, 0.95, 2.0 * u)
        # vertical ellipse
        ctx.save()
        ctx.translate(icon_x, icon_y)
        ctx.scale(0.45, 1.0)
        self._ring(ctx, 0.0, 0.0, icon_r, p.edge, 0.6, 1.5 * u / 0.7)
        ctx.restore()
        # horizontal chord
        ctx.set_source_rgba(*self.sw(p.edge, 0.6))
        ctx.set_line_width(1.3 * u)
        ctx.new_path()
        ctx.move_to(icon_x - icon_r, icon_y)
        ctx.line_to(icon_x + icon_r, icon_y)
        ctx.stroke()
        self._dot(ctx, icon_x, icon_y, 3.4 * u, p.accent, 1.0)
        # antenna tick
        ctx.set_source_rgba(*self.sw(p.outbound, 0.9))
        ctx.set_line_width(1.8 * u)
        ctx.new_path()
        ctx.move_to(icon_x + 15.0 * u, icon_y - 15.0 * u)
        ctx.line_to(icon_x + 24.0 * u, icon_y - 24.0 * u)
        ctx.stroke()
        self._dot(ctx, icon_x + 24.0 * u, icon_y - 24.0 * u, 2.4 * u, p.outbound, 1.0)

        title_x = self.side + 62.0 * u
        title_base = 101.0 * u
        title_size = 40.0 if self.compact else 44.0
        title_track = 3.8 if self.compact else 4.2
        ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(title_size * u)
        self._tracked(ctx, "CYBERMAP", title_x + 1.5 * u, title_base + 1.5 * u, title_track * u, p.edge, 0.42)
        title_w = self._tracked(ctx, "CYBERMAP", title_x, title_base, title_track * u, p.text, 0.98)

        # brand subtitle (compact keeps it on its own header row)
        sub_x = self.side
        sub_y = (150.0 if self.compact else 130.0) * u
        sub_size = 13.0 if self.compact else 14.0
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(sub_size * u)
        prefix = "LIVE NETWORK TELEMETRY  //  NODE: "
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(sub_x, sub_y)
        ctx.show_text(prefix)
        pw = self._text_width(ctx, prefix)
        home_txt = self.home_box.text
        if self.compact:
            avail = (self.W - 2.0 * self.side) - pw - 18.0 * u
            home_txt = self._truncate(ctx, home_txt, avail) if avail > 12.0 * u else ""
        ctx.set_source_rgba(*self.sw(p.outbound, 0.95))
        ctx.move_to(sub_x + pw, sub_y)
        ctx.show_text(home_txt)
        hw = self._text_width(ctx, home_txt)
        if home_txt:
            self._dot(ctx, sub_x + pw + hw + 12.0 * u, sub_y - 5.0 * u, 2.4 * u, p.inbound, 0.9)

        # version chip right of the title
        chip_x = title_x + title_w + 18.0 * u
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.0 * u)
        chip = "v" + ".".join(__version__.split(".")[:2])
        cw = self._text_width(ctx, chip) + 14.0 * u
        _round_rect(ctx, chip_x, title_base - 24.0 * u, cw, 19.0 * u, 3.0 * u)
        ctx.set_source_rgba(*self.sw(p.accent, 0.14))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(p.accent, 0.7))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()
        ctx.set_source_rgba(*self.sw(p.accent, 0.95))
        ctx.move_to(chip_x + 7.0 * u, title_base - 10.5 * u)
        ctx.show_text(chip)

        # Divider rule with ticks
        rule_y = self.rule_y
        x_left, x_right = self.side, W - self.side
        g = cairo.LinearGradient(x_left, 0.0, x_right, 0.0)
        g.add_color_stop_rgba(0.0, *self.sw(p.edge, 0.0))
        g.add_color_stop_rgba(0.12, *self.sw(p.edge, 0.42))
        g.add_color_stop_rgba(0.88, *self.sw(p.edge, 0.42))
        g.add_color_stop_rgba(1.0, *self.sw(p.edge, 0.0))
        ctx.set_source(g)
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        ctx.move_to(x_left, rule_y)
        ctx.line_to(x_right, rule_y)
        ctx.stroke()

        ctx.set_source_rgba(*self.sw(p.edge, 0.5))
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        k = 0
        x = x_left
        while x <= x_right + 0.5:
            tick = 6.0 * u if k % 5 == 0 else 3.0 * u
            ctx.move_to(x, rule_y - 1.0 * u)
            ctx.line_to(x, rule_y - 1.0 * u - tick)
            x += 24.0 * u
            k += 1
        ctx.stroke()

        # 4. Bottom panels -------------------------------------------------------
        if self.cfg.show_feed:
            self._build_feed_panel_base(ctx)
        self._build_stats_panel_base(ctx)

        # 5. CRT treatment (scanlines, vignette, grain) on the static base --------
        surf.flush()
        arr = np.ndarray(shape=(H, W, 4), dtype=np.uint8, buffer=surf.get_data())
        if self.cfg.scanlines:
            dark = arr[1::2, :, :3]
            dark[:] = (dark.astype(np.uint16) * 92 // 100).astype(np.uint8)
            # faint brightening of even rows keeps overall brightness balanced
        # Vignette
        yy = np.linspace(-1.0, 1.0, H, dtype=np.float32)[:, None]
        xx = np.linspace(-1.0, 1.0, W, dtype=np.float32)[None, :]
        r2 = xx * xx + yy * yy
        vig = np.clip((r2 - 0.38) / 1.35, 0.0, 1.0) ** 1.35
        mult = (1.0 - 0.40 * vig).astype(np.float32)
        rgb = arr[:, :, :3]
        rgb[:] = np.clip(rgb.astype(np.float32) * mult[:, :, None], 0, 255).astype(np.uint8)
        # Film grain
        noise = np.random.default_rng(0xC1BE4).integers(-2, 3, size=(H, W, 1), dtype=np.int16)
        rgb[:] = np.clip(rgb.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        arr[:, :, 3] = 255
        surf.mark_dirty()
        return surf

    def _panel_chrome(
        self,
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        accent: str,
        title: str,
        tag: str,
    ) -> None:
        u, p = self.u, self.p
        _round_rect(ctx, x, y, w, h, 6.0 * u)
        ctx.set_source_rgba(*self.sw(p.bg, 0.84))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(p.grid, 0.62))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()

        # subtle top sheen
        ctx.save()
        _round_rect(ctx, x, y, w, h, 6.0 * u)
        ctx.clip()
        g = cairo.LinearGradient(0.0, y, 0.0, y + 46.0 * u)
        g.add_color_stop_rgba(0.0, *self.sw(p.edge, 0.10))
        g.add_color_stop_rgba(1.0, *self.sw(p.edge, 0.0))
        ctx.set_source(g)
        ctx.paint()
        ctx.restore()

        # accent bar on the left edge
        ctx.rectangle(x, y + 12.0 * u, 3.0 * u, 24.0 * u)
        ctx.set_source_rgba(*self.sw(accent, 0.92))
        ctx.fill()

        # corner brackets
        ctx.set_source_rgba(*self.sw(accent, 0.85))
        ctx.set_line_width(1.7 * u)
        ctx.new_path()
        ctx.move_to(x + w - 15.0 * u, y)
        ctx.line_to(x + w, y)
        ctx.line_to(x + w, y + 15.0 * u)
        ctx.move_to(x, y + h - 15.0 * u)
        ctx.line_to(x, y + h)
        ctx.line_to(x + 15.0 * u, y + h)
        ctx.stroke()

        # header
        ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(14.0 * u)
        tw = self._tracked(ctx, title, x + 16.0 * u, y + 23.0 * u, 2.0 * u, p.text, 0.96)
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.5 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(x + 16.0 * u + tw + 9.0 * u, y + 23.0 * u)
        ctx.show_text(tag)

        # divider
        ctx.set_source_rgba(*self.sw(p.grid, 0.65))
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        ctx.move_to(x + 14.0 * u, y + 34.0 * u)
        ctx.line_to(x + w - 14.0 * u, y + 34.0 * u)
        ctx.stroke()

    def _build_feed_panel_base(self, ctx: cairo.Context) -> None:
        u, p = self.u, self.p
        x, y, w, h = self.feed_rect
        self._panel_chrome(ctx, x, y, w, h, p.inbound, "SIGNAL FEED", "// LIVE")
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.0 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.85))
        label = "LIVE BUFFER"
        ctx.move_to(x + w - 16.0 * u - self._text_width(ctx, label), y + 23.0 * u)
        ctx.show_text(label)
        # row separators
        rows_y = y + 34.0 * u
        ctx.set_source_rgba(*self.sw(p.grid, 0.28))
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        for i in range(1, FEED_ROWS):
            yy = rows_y + i * 25.0 * u
            ctx.move_to(x + 14.0 * u, yy)
            ctx.line_to(x + w - 14.0 * u, yy)
        ctx.stroke()

    def _build_stats_panel_base(self, ctx: cairo.Context) -> None:
        u, p = self.u, self.p
        x, y, w, h = self.stats_rect
        self._panel_chrome(ctx, x, y, w, h, p.outbound, "THROUGHPUT", "// 60 SEC")

        # legend on the header's right side
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.5 * u)
        out_text, in_text = "OUT", "IN"
        out_w = self._text_width(ctx, out_text)
        in_w = self._text_width(ctx, in_text)
        rx = x + w - 16.0 * u
        out_x = rx - out_w
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(out_x, y + 22.5 * u)
        ctx.show_text(out_text)
        self._dot(ctx, out_x - 9.0 * u, y + 18.5 * u, 3.0 * u, p.outbound, 0.95)
        in_x = out_x - 9.0 * u - 12.0 * u - in_w
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(in_x, y + 22.5 * u)
        ctx.show_text(in_text)
        self._dot(ctx, in_x - 9.0 * u, y + 18.5 * u, 3.0 * u, p.inbound, 0.95)

        # sparkline grid: area (x+16, y+44, w-32, 60)
        sx = x + 16.0 * u
        sy = y + 44.0 * u
        sw_ = w - 32.0 * u
        sh = 60.0 * u
        ctx.set_source_rgba(*self.sw(p.grid, 0.32))
        ctx.set_line_width(1.0 * u)
        ctx.new_path()
        for frac in (0.0, 0.5, 1.0):
            yy = sy + sh * frac
            ctx.move_to(sx, yy)
            ctx.line_to(sx + sw_, yy)
        ctx.stroke()
        ctx.set_source_rgba(*self.sw(p.grid, 0.18))
        ctx.new_path()
        for k in range(1, 6):
            xx = sx + sw_ * k / 6.0
            ctx.move_to(xx, sy)
            ctx.line_to(xx, sy + sh)
        ctx.stroke()

        # footer divider
        ctx.set_source_rgba(*self.sw(p.grid, 0.65))
        ctx.new_path()
        ctx.move_to(x + 14.0 * u, y + 114.0 * u)
        ctx.line_to(x + w - 14.0 * u, y + 114.0 * u)
        ctx.stroke()

    # ------------------------------------------------------------- event intake
    def ingest(self, events: list[TrafficEvent], now: float) -> None:
        for ev in events:
            self._ingest_one(ev, now)

    def _ingest_one(self, ev: TrafficEvent, now: float) -> None:
        u = self.u
        size = max(1, int(ev.size))
        direction = "in" if ev.direction == "in" else "out"
        color = self.p.inbound if direction == "in" else self.p.outbound
        geo: GeoLocation | None = ev.geo
        process = ascii_upper(ev.process or "UNKNOWN")[:14]

        if geo is not None:
            label = ascii_upper(geo.label)
        else:
            label = ev.ip

        clock = time.strftime("%H:%M:%S", time.localtime(ev.ts))
        entry = FeedEntry(clock=clock, direction=direction, size=size, label=label, process=process, born=now)
        if not self.feed and not self.feed_queue and now - self._feed_release_at >= FEED_MIN_GAP:
            self._push_feed(entry, now)
        else:
            # Bursts are queued and released at a readable pace by advance().
            self.feed_queue.append(entry)

        if geo is None:
            return
        mx, my = self.map_rect.project(geo.latitude, geo.longitude)
        node = self.nodes.get(geo.key)
        boost = 0.55 + 0.22 * min(1.6, math.log10(size / 10_000.0 + 1.0))
        if node is None:
            node = Node(
                key=geo.key,
                label=label,
                lat=geo.latitude,
                lon=geo.longitude,
                x=mx,
                y=my,
                heat=boost,
                last_seen=now,
                color=color,
            )
            self.nodes[geo.key] = node
            if len(self.nodes) > 72:
                oldest = min(self.nodes.values(), key=lambda n: n.last_seen)
                self.nodes.pop(oldest.key, None)
                for key in [k for k in self.arcs if k[0] == oldest.key]:
                    self.arcs.pop(key, None)
        else:
            node.heat = min(3.0, node.heat + boost * 0.75)
            node.last_seen = now
            node.color = color
        if direction == "in":
            node.in_bytes += size
        else:
            node.out_bytes += size

        key = (node.key, direction)
        arc = self.arcs.get(key)
        if arc is None:
            arc = self._make_arc(node, direction, color)
            self.arcs[key] = arc
        else:
            arc.heat = min(2.6, arc.heat + 0.75)

        # Spawn pulse packets: bigger transfers send trains of packets.
        count = 1 + int(max(0.0, math.log10(max(size, 1) / 12_000.0)) * 1.7)
        count = max(1, min(5, count))
        speed_base = (380.0 + 0.45 * arc.length) * self.motion
        trail_px = 150.0 * u
        for i in range(count):
            self._pulse_count += 1
            factor = self._rng.uniform(0.88, 1.14)
            pulse = Pulse(
                t=0.0,
                trail_t=max(0.06, min(0.34, trail_px / arc.length)),
                speed=speed_base * factor,
                delay=i * 0.115,
                factor=factor,
            )
            arc.pulses.append(pulse)
        if len(arc.pulses) > 24:
            del arc.pulses[: len(arc.pulses) - 24]

    def _make_arc(self, node: Node, direction: str, color: str) -> Arc:
        u = self.u
        x0, y0 = self.home
        x2, y2 = node.x, node.y
        dx, dy = x2 - x0, y2 - y0
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            dist = 1.0
        # Upward-pointing perpendicular for the control point.
        nx, ny = dy / dist, -dx / dist
        if ny > 0:
            nx, ny = -nx, -ny
        bend = 0.27 if direction == "out" else 0.13
        lift = dist * bend
        # Small minimum lift so short arcs still read as curves.
        if dist > 40.0 * u:
            lift = max(lift, 18.0 * u)
        x1 = (x0 + x2) * 0.5 + nx * lift
        y1 = (y0 + y2) * 0.5 + ny * lift
        # Approximate arc length with a 16-segment polyline.
        length = 0.0
        px, py = x0, y0
        for i in range(1, 17):
            t = i / 16.0
            mt = 1.0 - t
            qx = mt * mt * x0 + 2 * mt * t * x1 + t * t * x2
            qy = mt * mt * y0 + 2 * mt * t * y1 + t * t * y2
            length += math.hypot(qx - px, qy - py)
            px, py = qx, qy
        return Arc(
            node_key=node.key,
            direction=direction,
            color=color,
            x0=x0,
            y0=y0,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            length=max(20.0 * u, length),
            heat=1.0,
        )

    @staticmethod
    def _bez(arc: Arc, t: float) -> tuple[float, float]:
        mt = 1.0 - t
        a = mt * mt
        b = 2.0 * mt * t
        c = t * t
        return (a * arc.x0 + b * arc.x1 + c * arc.x2, a * arc.y0 + b * arc.y1 + c * arc.y2)

    @staticmethod
    def _trace_arc(ctx: cairo.Context, arc: Arc) -> None:
        ctx.move_to(arc.x0, arc.y0)
        ctx.curve_to(arc.x1, arc.y1, arc.x1, arc.y1, arc.x2, arc.y2)

    # ---------------------------------------------------------------- lifecycle
    def set_history(self, samples: list[tuple[float, float]]) -> None:
        self.history = deque(samples[-HISTORY_SAMPLES:], maxlen=HISTORY_SAMPLES)
        while len(self.history) < HISTORY_SAMPLES:
            self.history.appendleft((0.0, 0.0))

    def advance(self, dt: float, now: float, snap: Snapshot) -> None:
        dt = max(0.0, min(0.25, dt))
        if dt <= 0:
            return
        # Arcs + pulses
        heat_decay = math.exp(-dt / 5.5)
        for key in list(self.arcs.keys()):
            arc = self.arcs[key]
            arc.heat *= heat_decay
            if arc.pulses:
                kept: list[Pulse] = []
                for pulse in arc.pulses:
                    if pulse.delay > 0.0:
                        pulse.delay -= dt
                        kept.append(pulse)
                        continue
                    pulse.t += dt * pulse.speed / arc.length
                    if pulse.t >= 1.0:
                        self._on_pulse_arrival(arc, now)
                    else:
                        kept.append(pulse)
                arc.pulses = kept
            if arc.heat < 0.02 and not arc.pulses:
                self.arcs.pop(key, None)

        # Nodes
        node_decay = math.exp(-dt / 4.2)
        for node in self.nodes.values():
            node.heat *= node_decay
            if node.ripples:
                node.ripples = [[r[0] + dt / 0.9, r[1], r[2]] for r in node.ripples if r[0] + dt / 0.9 < 1.0]
        if self.home_ripples:
            self.home_ripples = [
                [r[0] + dt / 0.95, r[1], r[2]] for r in self.home_ripples if r[0] + dt / 0.95 < 1.0
            ]

        # Feed: release queued entries at a readable pace, then age them.
        if self.feed_queue and now - self._feed_release_at >= FEED_MIN_GAP:
            self._push_feed(self.feed_queue.popleft(), now)
        if self.feed:
            self.feed = [e for e in self.feed if now - e.born < FEED_EXPIRE]
            for i, entry in enumerate(self.feed[:8]):
                target = float(min(i, FEED_ROWS + 1))
                k = min(1.0, dt * 13.0)
                entry.slot += (target - entry.slot) * k

        # Rate smoothing + history sampling
        k = 1.0 - math.exp(-dt * 5.5)
        self.disp_up += (max(0.0, snap.up_bps) - self.disp_up) * k
        self.disp_down += (max(0.0, snap.down_bps) - self.disp_down) * k
        self.geo_ok = snap.geo_ok
        self._sample_t += dt
        while self._sample_t >= HISTORY_INTERVAL:
            self._sample_t -= HISTORY_INTERVAL
            self.history.append((self.disp_down, self.disp_up))

    def _push_feed(self, entry: FeedEntry, now: float) -> None:
        entry.born = now
        entry.slot = -0.9
        self.feed.insert(0, entry)
        if len(self.feed) > 8:
            del self.feed[8:]
        self._feed_release_at = now

    def _on_pulse_arrival(self, arc: Arc, now: float) -> None:
        if arc.direction == "out":
            node = self.nodes.get(arc.node_key)
            if node is not None:
                node.ripples.append([0.0, arc.color, 1.0])
                if len(node.ripples) > 4:
                    del node.ripples[0]
                node.heat = min(3.0, node.heat + 0.10)
        else:
            self.home_ripples.append([0.0, arc.color, 1.0])
            if len(self.home_ripples) > 5:
                del self.home_ripples[0]

    # -------------------------------------------------------------------- frame
    def render(
        self,
        now: float,
        dt: float,
        snap: Snapshot | None = None,
        events: list[TrafficEvent] | None = None,
        wall: float | None = None,
    ) -> bytes:
        """Advance animations and return the next RGBA frame as bytes."""
        snap = snap or Snapshot()
        if events:
            self.ingest(events, now)
        self.advance(dt, now, snap)
        ctx = self.ctx
        ctx.save()
        ctx.set_operator(cairo.OPERATOR_SOURCE)
        ctx.set_source_surface(self.base, 0.0, 0.0)
        ctx.paint()
        ctx.restore()
        ctx.set_operator(cairo.OPERATOR_OVER)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        wall = time.time() if wall is None else wall
        T = now - self.t0
        self._draw_map_dynamic(ctx, T, now, wall)
        self._draw_hud(ctx, T, now, wall, snap)
        self.surface.flush()
        return bytes(self.surface.get_data())

    # ------------------------------------------------------------- map dynamics
    def _draw_map_dynamic(self, ctx: cairo.Context, T: float, now: float, wall: float) -> None:
        u, p, mr = self.u, self.p, self.map_rect
        m = self.motion
        hx, hy = self.home
        ctx.save()
        ctx.rectangle(mr.x, mr.y, mr.w, mr.h)
        ctx.clip()

        # Day/night shading and live solar terminator, under the telemetry.
        if self.cfg.show_day_night:
            self._paint_daynight(ctx, wall)

        # Vertical scan beam sweeping the map.
        phase = (T * 0.052) % 1.0
        if phase < 0.94:
            t = phase / 0.94
            bx = mr.x + t * (mr.w + 280.0 * u) - 140.0 * u
            band = 150.0 * u
            g = cairo.LinearGradient(bx - band, 0.0, bx, 0.0)
            g.add_color_stop_rgba(0.0, *self.sw(p.edge, 0.0))
            g.add_color_stop_rgba(0.82, *self.sw(p.edge, 0.035))
            g.add_color_stop_rgba(1.0, *self.sw(p.edge, 0.11))
            ctx.rectangle(bx - band, mr.y, band, mr.h)
            ctx.set_source(g)
            ctx.fill()
            ctx.rectangle(bx - 1.0 * u, mr.y, 1.4 * u, mr.h)
            ctx.set_source_rgba(*self.sw(p.edge, 0.28))
            ctx.fill()

        # Radar sweep around the home node.
        ang = T * 0.55 * m
        ctx.set_line_width(1.5 * u)
        for i in range(16):
            a = ang - i * 0.032
            alpha = 0.22 * (1.0 - i / 16.0) ** 2.0
            if alpha < 0.004:
                break
            ctx.set_source_rgba(*self.sw(p.edge, alpha))
            ctx.new_path()
            ctx.move_to(hx, hy)
            ctx.line_to(hx + math.cos(a) * 74.0 * u, hy + math.sin(a) * 74.0 * u)
            ctx.stroke()

        # Traffic arcs + packets.
        for arc in self.arcs.values():
            vis = min(1.0, arc.heat / 1.25)
            if vis <= 0.005:
                continue
            ctx.new_path()
            self._trace_arc(ctx, arc)
            ctx.set_source_rgba(*self.sw(arc.color, 0.085 * vis))
            ctx.set_line_width(6.5 * u)
            ctx.stroke()

            ctx.new_path()
            self._trace_arc(ctx, arc)
            ctx.set_source_rgba(*self.sw(arc.color, 0.68 * vis))
            ctx.set_line_width(1.5 * u)
            ctx.stroke()

            for pulse in arc.pulses:
                if pulse.delay > 0.0 or pulse.t <= 0.0:
                    continue
                t = min(1.0, pulse.t)
                ts = max(0.0, t - pulse.trail_t)
                if t <= ts:
                    continue
                fade = min(1.0, t * 11.0, (1.0 - t) * 11.0 + 0.25)
                if fade <= 0.0:
                    continue
                segments = 7
                for i in range(segments):
                    ta = ts + (t - ts) * (i / segments)
                    tb = ts + (t - ts) * ((i + 1) / segments)
                    if tb <= ta:
                        continue
                    frac = (i + 1) / segments
                    alpha = (frac**1.6) * 0.95 * fade
                    width = (0.65 + 2.2 * frac) * u * (0.85 + 0.25 * pulse.factor)
                    xa, ya = self._bez(arc, ta)
                    xb, yb = self._bez(arc, tb)
                    ctx.set_source_rgba(*self.sw(arc.color, alpha))
                    ctx.set_line_width(width)
                    ctx.new_path()
                    ctx.move_to(xa, ya)
                    ctx.line_to(xb, yb)
                    ctx.stroke()
                xh, yh = self._bez(arc, t)
                self._dot(ctx, xh, yh, 6.5 * u, arc.color, 0.20 * fade)
                self._dot(ctx, xh, yh, 2.5 * u, arc.color, 0.95 * fade)
                self._dot(ctx, xh, yh, 1.15 * u, "#ffffff", 0.88 * fade)

        # Remote nodes + ripples.
        for node in self.nodes.values():
            heat = node.heat
            vis = min(1.0, max(0.0, heat))
            for rip in node.ripples:
                prog = min(1.0, rip[0])
                radius = (6.0 + prog * 26.0) * u
                self._ring(ctx, node.x, node.y, radius, rip[1], (1.0 - prog) ** 2 * 0.6 * rip[2], 1.4 * u)
            if vis <= 0.02 and now - node.last_seen > 8.0:
                continue
            col = node.color
            if vis > 0.02:
                self._dot(ctx, node.x, node.y, 9.0 * u, col, 0.07 * vis)
                self._ring(ctx, node.x, node.y, (4.2 + 2.4 * vis) * u, col, 0.35 + 0.6 * vis, 1.4 * u)
                self._dot(ctx, node.x, node.y, 1.9 * u, col, 0.55 + 0.45 * vis)
            else:
                self._ring(ctx, node.x, node.y, 3.2 * u, p.dim, 0.35, 1.0 * u)
                self._dot(ctx, node.x, node.y, 1.4 * u, p.dim, 0.45)

        # Home node: ripples, pulsing rings, glow, diamond marker.
        for rip in self.home_ripples:
            prog = min(1.0, rip[0])
            radius = (12.0 + prog * 46.0) * u
            self._ring(ctx, hx, hy, radius, rip[1], (1.0 - prog) ** 2 * 0.62 * rip[2], 1.6 * u)
        for k in (0, 1):
            ph = (T * 0.5 * m + k * 0.5) % 1.0
            radius = (11.0 + ph * 40.0) * u
            self._ring(ctx, hx, hy, radius, p.edge, (1.0 - ph) ** 2 * 0.42, 1.5 * u)
        rg = cairo.RadialGradient(hx, hy, 0.0, hx, hy, 44.0 * u)
        rg.add_color_stop_rgba(0.0, *self.sw(p.inbound, 0.24))
        rg.add_color_stop_rgba(1.0, *self.sw(p.inbound, 0.0))
        ctx.set_source(rg)
        ctx.new_path()
        ctx.arc(hx, hy, 44.0 * u, 0.0, TAU)
        ctx.fill()
        ctx.save()
        ctx.translate(hx, hy)
        ctx.rotate(math.pi / 4.0)
        half = 6.6 * u
        ctx.rectangle(-half, -half, half * 2.0, half * 2.0)
        ctx.set_source_rgba(*self.sw(p.inbound, 0.95))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw("#ffffff", 0.92))
        ctx.set_line_width(1.4 * u)
        ctx.stroke()
        ctx.restore()
        self._dot(ctx, hx, hy, 2.3 * u, p.accent, 1.0)

        # Sun and moon markers on the day / night sides.
        solar_rects: list[tuple[float, float, float, float]] = []
        if self.cfg.show_day_night and self._dn_solar is not None:
            solar_rects = self._draw_solar_markers(ctx, T, self._dn_solar[0], self._dn_solar[1])

        # ---- labels ---------------------------------------------------------
        placed: list[tuple[float, float, float, float]] = list(self._fixed_avoid)
        placed.extend(solar_rects)
        self._draw_home_label(ctx, placed)
        self._draw_node_labels(ctx, now, placed)

        ctx.restore()

    def _paint_daynight(self, ctx: cairo.Context, wall: float) -> None:
        if self._dn_surface is None or self._dn_wall is None or abs(wall - self._dn_wall) >= 45.0:
            decl, sub_lon = solar_position(wall)
            self._dn_surface = self._build_daynight_overlay(decl, sub_lon)
            self._dn_wall = wall
            self._dn_solar = (decl, sub_lon)
        mr = self.map_rect
        ctx.set_source_surface(self._dn_surface, mr.x, mr.y)
        ctx.paint()

    def _build_daynight_overlay(self, sub_lat: float, sub_lon: float) -> cairo.ImageSurface:
        mr = self.map_rect
        u, p = self.u, self.p
        w = max(1, int(math.ceil(mr.w)))
        h = max(1, int(math.ceil(mr.h)))
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        ctx = cairo.Context(surf)
        ctx.set_antialias(cairo.ANTIALIAS_GOOD)

        def to_local(lat: float, lon: float) -> tuple[float, float]:
            x = (lon + 180.0) / 360.0 * w
            y = (LAT_TOP - lat) / (LAT_TOP - LAT_BOTTOM) * h
            return x, y

        # Warm daylight wash around the subsolar point.
        sx, sy = to_local(sub_lat, sub_lon)
        rad = max(w * 0.46, h * 0.95)
        day = cairo.RadialGradient(sx, sy, 0.0, sx, sy, rad)
        day.add_color_stop_rgba(0.0, *self.sw(p.outbound, 0.12))
        day.add_color_stop_rgba(0.48, *self.sw(p.outbound, 0.045))
        day.add_color_stop_rgba(1.0, *self.sw(p.outbound, 0.0))
        ctx.set_source(day)
        ctx.paint()

        # Terminator curve sampled every 2 degrees of longitude.
        lons = [-180.0 + i * 2.0 for i in range(181)]
        curve = [to_local(terminator_latitude(lon, sub_lat, sub_lon), lon) for lon in lons]

        # Night region: everything on the far side of the terminator.
        edge_lat = 100.0 if sub_lat < 0.0 else -100.0
        ctx.new_path()
        ctx.move_to(*curve[0])
        for pt in curve[1:]:
            ctx.line_to(*pt)
        ctx.line_to(*to_local(edge_lat, 180.0))
        ctx.line_to(*to_local(edge_lat, -180.0))
        ctx.close_path()
        ctx.set_source_rgba(*self.sw("#020a1a", 0.58))
        ctx.fill()

        # Terminator: soft twilight halo plus crisp core line.
        for width, color, alpha in (
            (34.0, p.edge, 0.055),
            (15.0, p.edge, 0.10),
            (3.2, p.edge, 0.55),
            (1.15, p.text, 0.90),
        ):
            ctx.new_path()
            ctx.move_to(*curve[0])
            for pt in curve[1:]:
                ctx.line_to(*pt)
            ctx.set_line_width(width * u)
            ctx.set_source_rgba(*self.sw(color, alpha))
            ctx.stroke()

        surf.flush()
        return surf

    def _draw_solar_markers(
        self, ctx: cairo.Context, T: float, sub_lat: float, sub_lon: float
    ) -> list[tuple[float, float, float, float]]:
        u, p, mr = self.u, self.p, self.map_rect
        rects: list[tuple[float, float, float, float]] = []
        pulse = 0.5 + 0.5 * math.sin(T * 1.9)
        night_lon = sub_lon + 180.0 if sub_lon <= 0.0 else sub_lon - 180.0
        markers = (
            ("sun", sub_lat, sub_lon, p.outbound, "DAY SIDE"),
            ("moon", -sub_lat, night_lon, p.inbound, "NIGHT SIDE"),
        )
        for kind, lat, lon, col, label in markers:
            x, y = mr.project(lat, lon)
            if not (
                mr.x + 10.0 * u <= x <= mr.x + mr.w - 10.0 * u
                and mr.y + 10.0 * u <= y <= mr.y + mr.h - 10.0 * u
            ):
                continue
            radius = (16.0 + 5.0 * pulse) * u
            halo = cairo.RadialGradient(x, y, 0.0, x, y, radius * 2.2)
            halo.add_color_stop_rgba(0.0, *self.sw(col, 0.26 + 0.10 * pulse))
            halo.add_color_stop_rgba(0.5, *self.sw(col, 0.08))
            halo.add_color_stop_rgba(1.0, *self.sw(col, 0.0))
            ctx.set_source(halo)
            ctx.new_path()
            ctx.arc(x, y, radius * 2.2, 0.0, TAU)
            ctx.fill()

            if kind == "sun":
                rot = T * 0.28
                ctx.set_line_width(1.5 * u)
                ctx.set_source_rgba(*self.sw(col, 0.85))
                ctx.new_path()
                for k in range(8):
                    a = rot + k * TAU / 8.0
                    r0 = 8.0 * u
                    r1 = (12.0 + 1.6 * pulse) * u
                    ctx.move_to(x + math.cos(a) * r0, y + math.sin(a) * r0)
                    ctx.line_to(x + math.cos(a) * r1, y + math.sin(a) * r1)
                ctx.stroke()
                self._dot(ctx, x, y, 5.2 * u, col, 0.95)
                self._dot(ctx, x, y, 2.4 * u, "#ffffff", 0.95)
                self._ring(ctx, x, y, 7.2 * u, col, 0.55, 1.2 * u)
            else:
                # Crescent moon: bright disc with an offset background cut-out.
                self._dot(ctx, x, y, 8.2 * u, col, 0.92)
                ctx.set_source_rgba(*self.sw(p.bg, 0.92))
                ctx.new_path()
                ctx.arc(x + 4.2 * u, y - 2.4 * u, 7.0 * u, 0.0, TAU)
                ctx.fill()
                self._ring(ctx, x, y, 11.0 * u, col, 0.35 + 0.20 * pulse, 1.1 * u)

            # Small caption chip below the marker.
            ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(10.0 * u)
            tw = self._text_width(ctx, label) + 14.0 * u
            th = 17.0 * u
            bx = max(mr.x + 6.0 * u, min(x - tw / 2.0, mr.x + mr.w - 6.0 * u - tw))
            by = y + 14.0 * u
            if by + th > mr.y + mr.h - 6.0 * u:
                by = y - 14.0 * u - th
            _round_rect(ctx, bx, by, tw, th, 3.0 * u)
            ctx.set_source_rgba(*self.sw(p.bg, 0.72))
            ctx.fill_preserve()
            ctx.set_source_rgba(*self.sw(col, 0.60))
            ctx.set_line_width(1.0 * u)
            ctx.stroke()
            ctx.set_source_rgba(*self.sw(col, 0.95))
            ctx.move_to(bx + 7.0 * u, by + 12.0 * u)
            ctx.show_text(label)
            rects.append((bx - 2.0 * u, by - 2.0 * u, tw + 4.0 * u, th + 4.0 * u))
        return rects

    def _draw_home_label(self, ctx: cairo.Context, placed: list[tuple[float, float, float, float]]) -> None:
        u, p = self.u, self.p
        box = self.home_box
        hx, hy = self.home
        pad = 8.0 * u
        # leader line from node to the nearest lower corner of the box
        if hx < box.x:
            anchor_x, anchor_y = box.x, box.y + box.h - 8.0 * u
        elif hx > box.x + box.w:
            anchor_x, anchor_y = box.x + box.w, box.y + box.h - 8.0 * u
        else:
            anchor_x = min(max(hx, box.x + 10.0 * u), box.x + box.w - 10.0 * u)
            anchor_y = box.y + box.h if box.y > hy else box.y
        ctx.set_source_rgba(*self.sw(p.accent, 0.62))
        ctx.set_line_width(1.2 * u)
        ctx.new_path()
        ctx.move_to(hx, hy)
        ctx.line_to(anchor_x, anchor_y)
        ctx.stroke()

        _round_rect(ctx, box.x, box.y, box.w, box.h, 4.0 * u)
        ctx.set_source_rgba(*self.sw(p.bg, 0.72))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(p.accent, 0.50))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()
        ctx.rectangle(box.x, box.y + 5.0 * u, 3.0 * u, box.h - 10.0 * u)
        ctx.set_source_rgba(*self.sw(p.accent, 0.95))
        ctx.fill()

        ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(15.0 * u)
        ctx.set_source_rgba(*self.sw(p.text, 0.97))
        ctx.move_to(box.x + 13.0 * u, box.y + 19.0 * u)
        ctx.show_text(box.text)
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.0 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(box.x + 13.0 * u, box.y + 33.0 * u)
        ctx.show_text(box.sub)
        placed.append((box.x - pad, box.y - pad, box.w + 2 * pad, box.h + 2 * pad))

    @staticmethod
    def _rects_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return not (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0] or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1])

    def _draw_node_labels(
        self,
        ctx: cairo.Context,
        now: float,
        placed: list[tuple[float, float, float, float]],
    ) -> None:
        u, p, mr = self.u, self.p, self.map_rect
        candidates = sorted(
            self.nodes.values(),
            key=lambda n: (n.heat + (0.2 if now - n.last_seen < 2.5 else 0.0), n.in_bytes + n.out_bytes),
            reverse=True,
        )
        shown = 0
        max_labels = 4 if self.compact else 6
        for node in candidates:
            if shown >= max_labels:
                break
            if node.heat < 0.16:
                continue
            alpha = min(1.0, (node.heat - 0.14) / 0.40)
            if alpha <= 0.03:
                continue
            title = node.label[:22]
            sub = f"RX {fmt_bytes(node.in_bytes)}  TX {fmt_bytes(node.out_bytes)}"
            ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            ctx.set_font_size(13.0 * u)
            tw = self._text_width(ctx, title)
            ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(10.5 * u)
            sw_ = self._text_width(ctx, sub)
            bw = max(tw, sw_) + 20.0 * u
            bh = 36.0 * u
            nx, ny = node.x, node.y
            gap = 14.0 * u
            options = (
                (nx + gap, ny - 13.0 * u - bh, "right"),
                (nx + gap, ny + 13.0 * u, "right"),
                (nx - gap - bw, ny - 13.0 * u - bh, "left"),
                (nx - gap - bw, ny + 13.0 * u, "left"),
            )
            min_x, max_x = mr.x + 8.0 * u, mr.x + mr.w - 8.0 * u - bw
            min_y, max_y = mr.y + 8.0 * u, mr.y + mr.h - 8.0 * u - bh
            choice = None
            for ox, oy, side in options:
                ox = min(max(ox, min_x), max_x)
                oy = min(max(oy, min_y), max_y)
                rect = (ox - 5.0 * u, oy - 5.0 * u, bw + 10.0 * u, bh + 10.0 * u)
                if any(self._rects_overlap(rect, r) for r in placed):
                    continue
                choice = (ox, oy, rect)
                break
            if choice is None:
                continue
            bx, by, rect = choice
            placed.append(rect)
            shown += 1

            col = node.color
            # leader
            ctx.set_source_rgba(*self.sw(col, 0.55 * alpha))
            ctx.set_line_width(1.1 * u)
            ctx.new_path()
            ctx.move_to(nx, ny)
            ctx.line_to(nx + (gap if bx > nx else -gap), ny + (8.0 * u if by > ny else -8.0 * u))
            ctx.stroke()

            _round_rect(ctx, bx, by, bw, bh, 3.5 * u)
            ctx.set_source_rgba(*self.sw(p.bg, 0.68 * alpha))
            ctx.fill_preserve()
            ctx.set_source_rgba(*self.sw(col, 0.46 * alpha))
            ctx.set_line_width(1.0 * u)
            ctx.stroke()
            ctx.rectangle(bx, by + 4.5 * u, 2.6 * u, bh - 9.0 * u)
            ctx.set_source_rgba(*self.sw(col, 0.9 * alpha))
            ctx.fill()

            ctx.select_font_face(FONT_DISPLAY, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            ctx.set_font_size(13.0 * u)
            ctx.set_source_rgba(*self.sw(p.text, 0.96 * alpha))
            ctx.move_to(bx + 10.0 * u, by + 16.0 * u)
            ctx.show_text(title)
            ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(10.5 * u)
            ctx.set_source_rgba(*self.sw(p.dim, 0.95 * alpha))
            ctx.move_to(bx + 10.0 * u, by + 29.5 * u)
            ctx.show_text(sub)

    # ----------------------------------------------------------------- HUD layer
    def _draw_hud(self, ctx: cairo.Context, T: float, now: float, wall: float, snap: Snapshot) -> None:
        u, p = self.u, self.p
        lt = time.localtime(wall)
        time_str = f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"
        date_str = f"{_WEEKDAYS[lt.tm_wday]} {lt.tm_mday:02d} {_MONTHS[lt.tm_mon - 1]} {lt.tm_year}"

        # Clock
        clock_size = self.clock_size
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(clock_size)
        tw = self._text_width(ctx, time_str)
        tx = self.W - self.side - tw
        ctx.set_source_rgba(*self.sw(p.edge, 0.35))
        ctx.move_to(tx + 1.5 * u, 102.0 * u + 1.5 * u)
        ctx.show_text(time_str)
        ctx.set_source_rgba(*self.sw(p.text, 0.98))
        ctx.move_to(tx, 102.0 * u)
        ctx.show_text(time_str)

        # Status + date line
        if snap.demo:
            status, scol = "SIMULATION", p.outbound
        elif not snap.geo_ok:
            status, scol = "LIVE // GEOIP OFFLINE", p.accent
        else:
            status, scol = "UPLINK LIVE", p.inbound
        ctx.set_font_size((12.0 if self.compact else 13.0) * u)
        sw_ = self._text_width(ctx, status)
        dw = self._text_width(ctx, date_str)
        if self.compact:
            x0 = self.side
            base_y = 126.0 * u
        else:
            total = 13.0 * u + sw_ + 16.0 * u + dw
            x0 = self.W - self.side - total
            base_y = 129.0 * u
        blink = 0.42 + 0.58 * (0.5 + 0.5 * math.sin(T * 4.4))
        self._dot(ctx, x0 + 4.0 * u, base_y - 4.6 * u, 7.0 * u, scol, 0.14 * blink)
        self._dot(ctx, x0 + 4.0 * u, base_y - 4.6 * u, 3.6 * u, scol, blink)
        ctx.set_source_rgba(*self.sw(scol, 0.97))
        ctx.move_to(x0 + 14.0 * u, base_y)
        ctx.show_text(status)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(x0 + 14.0 * u + sw_ + 16.0 * u, base_y)
        ctx.show_text(date_str)

        # Rate cards inside the map
        down_series = [sample[0] for sample in list(self.history)[-44:]]
        up_series = [sample[1] for sample in list(self.history)[-44:]]
        self._draw_rate_card(
            ctx, self.card_in[0], self.card_in[1], "INBOUND // RX", self.disp_down,
            snap.down_total, down_series, p.inbound, up=False,
        )
        self._draw_rate_card(
            ctx, self.card_out[0], self.card_out[1], "OUTBOUND // TX", self.disp_up,
            snap.up_total, up_series, p.outbound, up=True,
        )
        # Pills under the cards
        pill_y = self.card_in[1] + self.card_h + 7.0 * u
        pill_h = 21.0 * u
        px = self.card_in[0]
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(11.5 * u)
        peers_text = f"PEERS {int(snap.peers):02d} // SOCKETS {int(snap.sockets):02d}"
        pw = self._text_width(ctx, peers_text) + 20.0 * u
        _round_rect(ctx, px, pill_y, pw, pill_h, 3.0 * u)
        ctx.set_source_rgba(*self.sw(p.bg, 0.62))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(p.grid, 0.55))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()
        ctx.set_source_rgba(*self.sw(p.text, 0.90))
        ctx.move_to(px + 10.0 * u, pill_y + 15.0 * u)
        ctx.show_text(peers_text)

        if snap.demo:
            geo_text, gcol = "GEO: DEMO FEED", p.outbound
        elif snap.geo_ok:
            geo_text, gcol = "GEO: LOCAL DB", p.inbound
        else:
            geo_text, gcol = "GEO: OFFLINE", p.accent
        gw = self._text_width(ctx, geo_text) + 20.0 * u
        gx = px + pw + 8.0 * u
        _round_rect(ctx, gx, pill_y, gw, pill_h, 3.0 * u)
        ctx.set_source_rgba(*self.sw(gcol, 0.10))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(gcol, 0.55))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()
        self._dot(ctx, gx + 10.0 * u, pill_y + 10.5 * u, 2.6 * u, gcol, 0.95)
        ctx.set_source_rgba(*self.sw(gcol, 0.95))
        ctx.move_to(gx + 17.0 * u, pill_y + 15.0 * u)
        ctx.show_text(geo_text)

        if self.cfg.show_day_night:
            solar = self._dn_solar or solar_position(wall)
            elev = solar_elevation(self.cfg.home_lat, self.cfg.home_lon, solar[0], solar[1])
            if elev > -0.833:
                dn_text, dn_col = "HOME: DAY", p.outbound
            else:
                dn_text, dn_col = "HOME: NIGHT", p.inbound
            dw_ = self._text_width(ctx, dn_text) + 20.0 * u
            dx = gx + gw + 8.0 * u
            _round_rect(ctx, dx, pill_y, dw_, pill_h, 3.0 * u)
            ctx.set_source_rgba(*self.sw(dn_col, 0.10))
            ctx.fill_preserve()
            ctx.set_source_rgba(*self.sw(dn_col, 0.55))
            ctx.set_line_width(1.0 * u)
            ctx.stroke()
            self._dot(ctx, dx + 10.0 * u, pill_y + 10.5 * u, 2.6 * u, dn_col, 0.95)
            ctx.set_source_rgba(*self.sw(dn_col, 0.95))
            ctx.move_to(dx + 17.0 * u, pill_y + 15.0 * u)
            ctx.show_text(dn_text)

        # Feed contents
        if self.cfg.show_feed:
            self._draw_feed(ctx, T, now, snap)
        # Stats sparkline + footer
        self._draw_stats(ctx, T, now, snap)

    def _draw_rate_card(
        self,
        ctx: cairo.Context,
        x: float,
        y: float,
        header: str,
        value: float,
        total: float,
        series: list[float],
        color: str,
        *,
        up: bool,
    ) -> None:
        u, p = self.u, self.p
        w, h = self.card_w, self.card_h
        _round_rect(ctx, x, y, w, h, 5.0 * u)
        ctx.set_source_rgba(*self.sw(p.bg, 0.66))
        ctx.fill_preserve()
        ctx.set_source_rgba(*self.sw(color, 0.30))
        ctx.set_line_width(1.0 * u)
        ctx.stroke()
        ctx.rectangle(x, y + 10.0 * u, 3.0 * u, h - 20.0 * u)
        ctx.set_source_rgba(*self.sw(color, 0.90))
        ctx.fill()

        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(12.0 * u)
        self._tracked(ctx, header, x + 16.0 * u, y + 22.0 * u, 1.2 * u, color, 0.88)

        # Direction chevron in the header's top-right corner
        ax = x + w - 19.0 * u
        ay = y + 17.0 * u
        ctx.set_source_rgba(*self.sw(color, 0.9))
        ctx.set_line_width(1.8 * u)
        ctx.set_line_join(cairo.LINE_JOIN_MITER)
        ctx.new_path()
        if up:
            ctx.move_to(ax - 4.6 * u, ay + 3.8 * u)
            ctx.line_to(ax, ay - 4.0 * u)
            ctx.line_to(ax + 4.6 * u, ay + 3.8 * u)
        else:
            ctx.move_to(ax - 4.6 * u, ay - 4.0 * u)
            ctx.line_to(ax, ay + 3.8 * u)
            ctx.line_to(ax + 4.6 * u, ay - 4.0 * u)
        ctx.stroke()
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)

        # Big rate value
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(25.0 * u)
        ctx.set_source_rgba(*self.sw(color, 0.98))
        ctx.move_to(x + 16.0 * u, y + 50.0 * u)
        ctx.show_text(fmt_rate(value))

        # Mini sparkline
        self._sparkline(
            ctx, x + w - 88.0 * u, y + 32.0 * u, 74.0 * u, 27.0 * u, series or [0.0], color,
            line_width=1.3 * u, fill_alpha=0.10, floor=8192.0,
        )

        # Session total
        ctx.set_font_size(11.0 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(x + 16.0 * u, y + 67.0 * u)
        ctx.show_text("SESSION " + fmt_bytes(total))

    def _sparkline(
        self,
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        values: list[float],
        color: str,
        *,
        line_width: float,
        fill_alpha: float = 0.0,
        floor: float = RATE_FLOOR,
        slots: int | None = None,
    ) -> None:
        if not values:
            return
        n = max(len(values), slots or len(values))
        ymax = max(max(values) if values else 0.0, floor) * 1.12
        step = w / float(max(1, n - 1)) if n > 1 else 0.0
        offset = n - len(values)
        pts: list[tuple[float, float]] = []
        for i, val in enumerate(values):
            px = x + (offset + i) * step if n > 1 else x
            py = y + h - (max(0.0, float(val)) / ymax) * h
            pts.append((px, py))
        if not pts:
            return
        if fill_alpha > 0.0 and len(pts) > 1:
            ctx.new_path()
            ctx.move_to(pts[0][0], y + h)
            for px, py in pts:
                ctx.line_to(px, py)
            ctx.line_to(pts[-1][0], y + h)
            ctx.close_path()
            ctx.set_source_rgba(*self.sw(color, fill_alpha))
            ctx.fill()
        if len(pts) > 1:
            ctx.new_path()
            ctx.move_to(*pts[0])
            for pt in pts[1:]:
                ctx.line_to(*pt)
            ctx.set_source_rgba(*self.sw(color, 0.95))
            ctx.set_line_width(line_width)
            ctx.stroke()

    def _draw_feed(self, ctx: cairo.Context, T: float, now: float, snap: Snapshot) -> None:
        u, p = self.u, self.p
        fx, fy, fw, fh = self.feed_rect
        rows_y = fy + 34.0 * u
        row_h = 25.0 * u
        row_x = fx + 14.0 * u
        row_w = fw - 28.0 * u

        entries = [e for e in self.feed if now - e.born < FEED_EXPIRE]
        if not entries:
            ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(12.5 * u)
            blink = 0.25 + 0.75 * (0.5 + 0.5 * math.sin(T * 5.0))
            ctx.set_source_rgba(*self.sw(p.dim, 0.9))
            ctx.move_to(row_x, rows_y + 24.0 * u)
            ctx.show_text("AWAITING SIGNAL")
            cw = self._text_width(ctx, "AWAITING SIGNAL")
            ctx.set_source_rgba(*self.sw(p.edge, blink))
            ctx.rectangle(row_x + cw + 4.0 * u, rows_y + 14.0 * u, 7.0 * u, 12.0 * u)
            ctx.fill()
            ctx.set_font_size(11.5 * u)
            if snap.demo:
                msg, mcol = "SIMULATION FEED // PRESS F5 IN SETTINGS TO GO LIVE", p.dim
            elif not snap.geo_ok:
                msg, mcol = "GEOIP DB OFFLINE // RUN scripts/fetch-geoip.sh", p.accent
            else:
                msg, mcol = "LISTENING ON ACTIVE INTERFACES // WAITING FOR TRAFFIC", p.dim
            ctx.set_source_rgba(*self.sw(mcol, 0.9))
            ctx.move_to(row_x, rows_y + 50.0 * u)
            ctx.show_text(self._truncate(ctx, msg, row_w))
            return

        ctx.save()
        # Clip to exactly the four visible rows (space for the top label only):
        # the next row stays hidden until its slot animation brings it in.
        ctx.rectangle(fx + 4.0 * u, rows_y, fw - 8.0 * u, FEED_ROWS * row_h)
        ctx.clip()

        for entry in entries:
            age = now - entry.born
            slot = entry.slot
            if slot > FEED_ROWS + 0.6:
                continue
            appear = min(1.0, max(0.0, age / 0.22))
            ease = 1.0 - (1.0 - appear) ** 2
            alpha = ease
            if age > FEED_EXPIRE - 2.0:
                alpha *= max(0.0, (FEED_EXPIRE - age) / 2.0)
            if alpha <= 0.015:
                continue
            if slot > FEED_ROWS - 1:
                # Older rows fade out while sliding below the fourth line.
                alpha *= max(0.0, 1.0 - (slot - (FEED_ROWS - 1)) / 0.85)
                if alpha <= 0.015:
                    continue
            color = p.inbound if entry.direction == "in" else p.outbound
            cy = rows_y + (slot + 0.5) * row_h
            dx = -(1.0 - ease) * 14.0 * u
            ox = row_x + dx
            baseline = cy + 4.8 * u

            # time
            ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(12.0 * u)
            ctx.set_source_rgba(*self.sw(p.dim, 0.95 * alpha))
            ctx.move_to(ox, baseline)
            ctx.show_text(entry.clock)

            # direction chip
            chip_x = ox + 68.0 * u
            chip_w = 38.0 * u
            chip_h = 17.0 * u
            chip_y = cy - chip_h / 2.0
            _round_rect(ctx, chip_x, chip_y, chip_w, chip_h, 3.0 * u)
            ctx.set_source_rgba(*self.sw(color, 0.15 * alpha))
            ctx.fill_preserve()
            ctx.set_source_rgba(*self.sw(color, 0.80 * alpha))
            ctx.set_line_width(1.0 * u)
            ctx.stroke()
            ctx.set_font_size(11.0 * u)
            tag = "IN" if entry.direction == "in" else "OUT"
            tw = self._text_width(ctx, tag)
            ctx.set_source_rgba(*self.sw(color, 0.98 * alpha))
            ctx.move_to(chip_x + (chip_w - tw) / 2.0, cy + 3.9 * u)
            ctx.show_text(tag)

            # process (right aligned, dim)
            keep = 15 if alpha > 0.55 else 15
            proc = self._truncate(ctx, entry.process[:keep], 132.0 * u)
            ctx.set_font_size(12.0 * u)
            pw = self._text_width(ctx, proc)
            proc_x = ox + row_w - pw
            ctx.set_source_rgba(*self.sw(p.dim, 0.90 * alpha))
            ctx.move_to(proc_x, baseline)
            ctx.show_text(proc)

            # size (right aligned)
            size_txt = fmt_bytes(entry.size)
            ctx.set_font_size(13.0 * u)
            sw_ = self._text_width(ctx, size_txt)
            size_right = ox + 182.0 * u
            ctx.set_source_rgba(*self.sw(p.text, 0.96 * alpha))
            ctx.move_to(size_right - sw_, baseline)
            ctx.show_text(size_txt)

            # location
            label_x = ox + 192.0 * u
            avail = (proc_x - 10.0 * u) - label_x
            if avail > 24.0 * u:
                label = self._truncate(ctx, entry.label, avail)
                ctx.set_source_rgba(*self.sw(color, 0.96 * alpha))
                ctx.move_to(label_x, baseline)
                ctx.show_text(label)
        ctx.restore()

    def _draw_stats(self, ctx: cairo.Context, T: float, now: float, snap: Snapshot) -> None:
        u, p = self.u, self.p
        x, y, w, h = self.stats_rect
        sx, sy = x + 16.0 * u, y + 44.0 * u
        sw_, sh = w - 32.0 * u, 60.0 * u
        samples = list(self.history)
        down = [s[0] for s in samples]
        up = [s[1] for s in samples]
        ymax = max(max(down), max(up), RATE_FLOOR) * 1.12

        ctx.save()
        ctx.rectangle(sx - 1.0 * u, sy - 3.0 * u, sw_ + 2.0 * u, sh + 6.0 * u)
        ctx.clip()
        self._sparkline(
            ctx, sx, sy, sw_, sh, down, p.inbound, line_width=1.7 * u, fill_alpha=0.12,
            floor=RATE_FLOOR, slots=HISTORY_SAMPLES,
        )
        self._sparkline(
            ctx, sx, sy, sw_, sh, up, p.outbound, line_width=1.6 * u, fill_alpha=0.09,
            floor=RATE_FLOOR, slots=HISTORY_SAMPLES,
        )
        ctx.restore()
        # peak label
        ctx.select_font_face(FONT_MONO, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(10.0 * u)
        ctx.set_source_rgba(*self.sw(p.dim, 0.80))
        peak = "PEAK " + fmt_rate(max(max(down), max(up)))
        ctx.move_to(sx + sw_ - self._text_width(ctx, peak), sy + 10.0 * u)
        ctx.show_text(peak)

        # footer: session totals + uptime
        base = y + 133.0 * u
        ctx.set_font_size(12.5 * u)
        cx = x + 18.0 * u
        self._dot(ctx, cx, base - 4.5 * u, 3.2 * u, p.inbound, 0.95)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(cx + 8.0 * u, base)
        ctx.show_text("IN")
        in_txt = fmt_bytes(snap.down_total)
        ctx.set_source_rgba(*self.sw(p.inbound, 0.96))
        ctx.move_to(cx + 8.0 * u + self._text_width(ctx, "IN "), base)
        ctx.show_text(in_txt)
        cx2 = cx + 8.0 * u + self._text_width(ctx, "IN " + in_txt) + 16.0 * u
        self._dot(ctx, cx2, base - 4.5 * u, 3.2 * u, p.outbound, 0.95)
        ctx.set_source_rgba(*self.sw(p.dim, 0.95))
        ctx.move_to(cx2 + 8.0 * u, base)
        ctx.show_text("OUT")
        out_txt = fmt_bytes(snap.up_total)
        ctx.set_source_rgba(*self.sw(p.outbound, 0.96))
        ctx.move_to(cx2 + 8.0 * u + self._text_width(ctx, "OUT "), base)
        ctx.show_text(out_txt)

        uptime = "UP " + fmt_uptime(now - self.t0)
        ctx.set_source_rgba(*self.sw(p.dim, 0.9))
        ctx.move_to(x + w - 16.0 * u - self._text_width(ctx, uptime), base)
        ctx.show_text(uptime)
