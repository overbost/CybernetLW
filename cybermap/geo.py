"""World map projection and Natural Earth GeoJSON loading.

The wallpaper uses a plain equirectangular projection clipped to
84°N..60°S (Antarctica is left out so the inhabited world fills the map band).
The 110m Natural Earth vectors bundled in ``assets/geo`` are public domain.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

LAT_TOP = 84.0
LAT_BOTTOM = -60.0
LON_LEFT = -180.0
LON_RIGHT = 180.0

Ring = list[tuple[float, float]]
Polygon = list[Ring]


@dataclass(frozen=True)
class MapRect:
    x: float
    y: float
    w: float
    h: float

    def project(self, lat: float, lon: float) -> tuple[float, float]:
        # Wrap longitude into [-180, 180].
        lon = ((lon + 180.0) % 360.0) - 180.0
        lat = max(LAT_BOTTOM, min(LAT_TOP, lat))
        x = self.x + (lon - LON_LEFT) / (LON_RIGHT - LON_LEFT) * self.w
        y = self.y + (LAT_TOP - lat) / (LAT_TOP - LAT_BOTTOM) * self.h
        return x, y

    def project_raw(self, lat: float, lon: float) -> tuple[float, float]:
        """Project without wrapping longitude (used for pre-split polygons)."""
        x = self.x + (lon - LON_LEFT) / (LON_RIGHT - LON_LEFT) * self.w
        y = self.y + (LAT_TOP - lat) / (LAT_TOP - LAT_BOTTOM) * self.h
        return x, y

    def unproject(self, x: float, y: float) -> tuple[float, float]:
        lon = LON_LEFT + (x - self.x) / self.w * (LON_RIGHT - LON_LEFT)
        lat = LAT_TOP - (y - self.y) / self.h * (LAT_TOP - LAT_BOTTOM)
        return lat, lon


@lru_cache(maxsize=8)
def load_geojson_polygons(path: str) -> tuple[Polygon, ...]:
    """Load a GeoJSON FeatureCollection of Polygon/MultiPolygon features.

    Returns a tuple of polygons; each polygon is a list of rings (closed
    lon/lat coordinate loops). The bundled files are small, so caching the
    parsed structure is cheap.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    polygons: list[Polygon] = []
    features = raw.get("features") if isinstance(raw, dict) else None
    if not isinstance(features, list):
        return ()
    for feature in features:
        geom = feature.get("geometry") if isinstance(feature, dict) else None
        if not isinstance(geom, dict):
            continue
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "Polygon" and isinstance(coords, list):
            polygons.append(_clean_polygon(coords))
        elif gtype == "MultiPolygon" and isinstance(coords, list):
            for poly in coords:
                if isinstance(poly, list):
                    polygons.append(_clean_polygon(poly))
    return tuple(p for p in polygons if p and p[0])


def _clean_polygon(rings: list) -> Polygon:
    out: Polygon = []
    for ring in rings:
        points: Ring = []
        if not isinstance(ring, list):
            continue
        for pos in ring:
            if isinstance(pos, (list, tuple)) and len(pos) >= 2:
                try:
                    points.append((float(pos[0]), float(pos[1])))
                except (TypeError, ValueError):
                    continue
        if len(points) >= 3:
            out.append(points)
    return out


def asset_path(plugin_dir: str | Path, name: str) -> Path:
    return Path(plugin_dir) / "assets" / "geo" / name
