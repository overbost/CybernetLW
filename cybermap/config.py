"""Runtime configuration for the Cybermap companion."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

DEFAULT_HOME_LABEL = "FRANKFURT // DE"
DEFAULT_HOME_LAT = 50.1109
DEFAULT_HOME_LON = 8.6821

MAX_STREAM_PIXELS = 4_194_304
MAX_STREAM_SIDE = 4096


def classify_stream_size(width: int, height: int) -> tuple[int, int]:
    """Return an aspect-preserving size accepted by Noctalia's pixel stream."""
    width = int(width) if width else 1920
    height = int(height) if height else 1080
    if width <= 0:
        width = 1920
    if height <= 0:
        height = 1080
    scale = 1.0
    if width > MAX_STREAM_SIDE or height > MAX_STREAM_SIDE:
        scale = min(MAX_STREAM_SIDE / width, MAX_STREAM_SIDE / height)
    if width * height * scale * scale > MAX_STREAM_PIXELS:
        scale = min(scale, math.sqrt(MAX_STREAM_PIXELS / (width * height)))
    if scale < 1.0:
        width = max(1, int(width * scale) // 2 * 2)
        height = max(1, int(height * scale) // 2 * 2)
    return width, height


@dataclass
class Config:
    fps: int = 30
    palette: str = "netrunner"
    motion: str = "normal"
    demo_mode: bool = False
    show_feed: bool = True
    show_grid: bool = True
    show_day_night: bool = True
    scanlines: bool = True
    home_label: str = DEFAULT_HOME_LABEL
    home_lat: float = DEFAULT_HOME_LAT
    home_lon: float = DEFAULT_HOME_LON
    width: int = 1920
    height: int = 1080
    poll_interval: float = 0.8
    min_event_bytes: int = 512
    geoip_db: str | None = None
    stream_seed: int = 1337

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Config":
        cfg = cls()
        if not isinstance(data, dict):
            return cfg
        known = {f.name: f for f in fields(cls)}
        for key, value in data.items():
            if key not in known or value is None:
                continue
            try:
                current = getattr(cfg, key)
                if isinstance(current, bool):
                    if isinstance(value, str):
                        value = value.strip().lower() in {"1", "true", "yes", "on"}
                    else:
                        value = bool(value)
                elif isinstance(current, int):
                    value = int(value)
                elif isinstance(current, float):
                    value = float(value)
                elif isinstance(current, str):
                    value = str(value)
                setattr(cfg, key, value)
            except (TypeError, ValueError):
                continue
        cfg.normalize()
        return cfg

    @classmethod
    def load(cls, path: str | Path | None) -> "Config":
        if not path:
            return cls().normalized()
        try:
            raw = Path(path).read_text(encoding="utf-8")
            return cls.from_dict(json.loads(raw))
        except (OSError, ValueError):
            return cls().normalized()

    def normalize(self) -> "Config":
        self.fps = max(5, min(60, int(self.fps)))
        if self.palette not in {"netrunner", "synthwave", "ghost"}:
            self.palette = "netrunner"
        if self.motion not in {"calm", "normal", "hyper"}:
            self.motion = "normal"
        if not math.isfinite(self.home_lat):
            self.home_lat = DEFAULT_HOME_LAT
        if not math.isfinite(self.home_lon):
            self.home_lon = DEFAULT_HOME_LON
        self.home_lat = max(-85.0, min(84.0, float(self.home_lat)))
        self.home_lon = ((float(self.home_lon) + 180.0) % 360.0) - 180.0
        self.home_label = (self.home_label or DEFAULT_HOME_LABEL).strip()[:48] or DEFAULT_HOME_LABEL
        self.width, self.height = classify_stream_size(self.width, self.height)
        self.poll_interval = max(0.15, min(10.0, float(self.poll_interval)))
        self.min_event_bytes = max(1, int(self.min_event_bytes))
        return self

    def normalized(self) -> "Config":
        return self.normalize()


def apply_overrides(cfg: Config, overrides: dict[str, Any]) -> Config:
    """Apply CLI/env overrides on top of an existing Config."""
    for key, value in overrides.items():
        if value is None or not hasattr(cfg, key):
            continue
        current = getattr(cfg, key)
        try:
            if isinstance(current, bool):
                setattr(cfg, key, bool(value))
            elif isinstance(current, int):
                setattr(cfg, key, int(value))
            elif isinstance(current, float):
                setattr(cfg, key, float(value))
            elif isinstance(current, str):
                setattr(cfg, key, str(value))
        except (TypeError, ValueError):
            continue
    return cfg.normalize()
