"""Offline city-level geolocation backed by a local DB-IP Lite MMDB.

No network lookups happen here. If the database is absent the resolver simply
returns ``None`` and the wallpaper keeps showing traffic totals and the feed
(with raw IPs) while flagging that geolocation is offline.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from pathlib import Path

try:  # vendored under vendor/maxminddb (pure Python + optional C extension)
    import maxminddb
except Exception:  # pragma: no cover - import failure is handled gracefully
    maxminddb = None  # type: ignore[assignment]


@dataclass(frozen=True)
class GeoLocation:
    latitude: float
    longitude: float
    city: str
    country_code: str
    country_name: str

    @property
    def clean_city(self) -> str:
        """City name without disambiguation suffixes like "Toronto (Old Toronto)"."""
        city = self.city.strip()
        if "(" in city:
            city = city.split("(", 1)[0].strip()
        return city

    @property
    def key(self) -> str:
        if self.city:
            return f"{self.clean_city.lower()}|{self.country_code}|{round(self.latitude, 1)}|{round(self.longitude, 1)}"
        return f"{self.country_code}|{round(self.latitude, 1)}|{round(self.longitude, 1)}"

    @property
    def label(self) -> str:
        """Short map / feed label, e.g. ``FRANKFURT, DE`` or ``ICELAND``."""
        city = self.clean_city.upper()
        cc = self.country_code.strip().upper()
        if city:
            return f"{city}, {cc}" if cc else city
        name = self.country_name.strip().upper()
        return name or cc or "UNKNOWN"

    @property
    def map_name(self) -> str:
        city = self.clean_city.upper()
        if city:
            return city
        return self.country_name.strip().upper() or self.country_code.strip().upper() or "UNKNOWN"


def _clean_ip(ip: str) -> str:
    ip = (ip or "").strip()
    if ip.startswith("[") and "]" in ip:
        ip = ip[1 : ip.index("]")]
    if "%" in ip:
        ip = ip.split("%", 1)[0]
    if ip.lower().startswith("::ffff:") and "." in ip:
        ip = ip[7:]
    return ip


class GeoResolver:
    """Thread-safe-ish resolver with an in-memory cache (GIL protects dict)."""

    def __init__(self, db_path: str | os.PathLike[str] | None = None, cache_size: int = 4096):
        self.db_path = Path(db_path) if db_path else None
        self.cache_size = cache_size
        self._cache: dict[str, GeoLocation | None] = {}
        self._reader = None
        self.available = False
        self._open()

    def _open(self) -> None:
        if maxminddb is None or self.db_path is None:
            return
        try:
            if not self.db_path.is_file() or self.db_path.stat().st_size < 1024:
                return
            self._reader = maxminddb.open_database(str(self.db_path))
            self.available = True
        except Exception:
            self._reader = None
            self.available = False

    def close(self) -> None:
        reader = self._reader
        self._reader = None
        self.available = False
        try:
            if reader is not None:
                reader.close()
        except Exception:
            pass

    def lookup(self, ip: str) -> GeoLocation | None:
        cleaned = _clean_ip(ip)
        if not cleaned:
            return None
        if cleaned in self._cache:
            return self._cache[cleaned]
        result = self._lookup_uncached(cleaned)
        if len(self._cache) >= self.cache_size:
            # Cheap eviction: drop an arbitrary quarter of the cache.
            for key in list(self._cache.keys())[: self.cache_size // 4]:
                self._cache.pop(key, None)
        self._cache[cleaned] = result
        return result

    def _lookup_uncached(self, ip: str) -> GeoLocation | None:
        if self._reader is None:
            return None
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return None
        try:
            data = self._reader.get(ip)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        loc = data.get("location") or {}
        try:
            lat = float(loc.get("latitude"))
            lon = float(loc.get("longitude"))
        except (TypeError, ValueError):
            return None
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        city = _english_name(data.get("city"))
        country = data.get("country") or {}
        cc = str(country.get("iso_code") or "").upper()
        country_name = _english_name(country)
        return GeoLocation(
            latitude=lat,
            longitude=lon,
            city=city,
            country_code=cc,
            country_name=country_name,
        )


def _english_name(node: object) -> str:
    if not isinstance(node, dict):
        return ""
    names = node.get("names")
    if not isinstance(names, dict):
        return ""
    for lang in ("en", "it", "de", "fr", "es"):
        value = names.get(lang)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for value in names.values():
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def find_geoip_db(
    explicit: str | None = None,
    data_dir: str | Path | None = None,
    plugin_dir: str | Path | None = None,
) -> Path | None:
    """Locate an MMDB file using explicit, data-dir, env and bundled paths."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_path = os.environ.get("CYBERMAP_GEOIP_DB")
    if env_path:
        candidates.append(Path(env_path))
    if data_dir:
        candidates.append(Path(data_dir) / "geoip" / "dbip-city-lite.mmdb")
        candidates.append(Path(data_dir) / "geoip" / "GeoLite2-City.mmdb")
    if plugin_dir:
        candidates.append(Path(plugin_dir) / "assets" / "geo" / "dbip-city-lite.mmdb")
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 1024:
                return cand
        except OSError:
            continue
    return None
