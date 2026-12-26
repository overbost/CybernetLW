"""Network telemetry collection.

Traffic is read from ``ss -tinpH state established`` (per-socket cumulative
``bytes_sent`` / ``bytes_received`` counters, no root or packet capture) and
from ``/proc/net/dev`` as a fallback for aggregate interface rates. Each poll
turns counter deltas into ``TrafficEvent`` objects for the renderer and updates
the latest ``Snapshot`` shown in the HUD.

Loopback, link-local, multicast, documentation, private-LAN and CGNAT peers are
ignored for events so the map only shows remote (internet) peers; all sockets
still count toward the "sockets" indicator.
"""

from __future__ import annotations

import ipaddress
import math
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .geoip import GeoLocation, GeoResolver

_SS_CMD = ["ss", "-tinpH", "state", "established"]
_USERS_RE = re.compile(r'users:\(\("([^"]*)",pid=(\d+),fd=(\d+)\)')
_BYTES_SENT_RE = re.compile(r"bytes_sent:(\d+)")
_BYTES_RECV_RE = re.compile(r"bytes_received:(\d+)")


@dataclass(frozen=True)
class TrafficEvent:
    ts: float  # wall-clock seconds
    direction: str  # "in" | "out"
    size: int
    ip: str
    process: str
    geo: GeoLocation | None = None


@dataclass
class Snapshot:
    up_bps: float = 0.0
    down_bps: float = 0.0
    sockets: int = 0
    peers: int = 0
    up_total: int = 0
    down_total: int = 0
    geo_ok: bool = False
    demo: bool = False


@dataclass
class SocketInfo:
    local: str
    peer: str
    process: str
    pid: int
    bytes_sent: int
    bytes_received: int

    @property
    def key(self) -> str:
        return f"{self.local}|{self.peer}|{self.pid}"


class Telemetry:
    """Thread-safe bridge between a telemetry source and the renderer."""

    def __init__(self, max_events: int = 256):
        self._lock = threading.Lock()
        self._events: list[TrafficEvent] = []
        self._max_events = max_events
        self._snapshot = Snapshot()

    def emit(self, event: TrafficEvent) -> None:
        with self._lock:
            self._events.append(event)
            if len(self._events) > self._max_events:
                del self._events[: len(self._events) - self._max_events]

    def set_snapshot(self, snapshot: Snapshot) -> None:
        with self._lock:
            self._snapshot = snapshot

    def snapshot(self) -> Snapshot:
        with self._lock:
            snap = self._snapshot
            # Return a copy so callers can keep it around safely.
            return Snapshot(
                up_bps=snap.up_bps,
                down_bps=snap.down_bps,
                sockets=snap.sockets,
                peers=snap.peers,
                up_total=snap.up_total,
                down_total=snap.down_total,
                geo_ok=snap.geo_ok,
                demo=snap.demo,
            )

    def drain_events(self) -> list[TrafficEvent]:
        with self._lock:
            events = self._events
            self._events = []
            return events


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def normalize_ip(host: str) -> str:
    host = host.strip()
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    if "%" in host:
        host = host.split("%", 1)[0]
    low = host.lower()
    if low.startswith("::ffff:") and "." in host:
        host = host[7:]
    return host


def parse_endpoint(token: str) -> tuple[str, int]:
    """Split ``host:port`` / ``[v6]:port`` / ``*:port`` into (host, port)."""
    token = token.strip()
    if not token:
        return "", 0
    if token.startswith("["):
        end = token.rfind("]")
        host = token[1:end] if end != -1 else token.strip("[]")
        port_part = token[end + 2 :] if end != -1 and token[end + 1 : end + 2] == ":" else ""
    else:
        if ":" not in token:
            return normalize_ip(token), 0
        host, port_part = token.rsplit(":", 1)
    try:
        port = int(port_part)
    except ValueError:
        port = 0
    if host in {"*", "0.0.0.0", "::"}:
        host = ""
    return normalize_ip(host), port


def is_public_ip(host: str) -> bool:
    """True when *host* is a globally routable unicast address."""
    host = normalize_ip(host)
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        # 100.64.0.0/10 carrier-grade NAT and 192.0.0.0/24 IETF protocol space
        if addr in ipaddress.ip_network("100.64.0.0/10"):
            return False
        if addr in ipaddress.ip_network("192.0.0.0/24"):
            return False
    return True


def parse_ss(text: str) -> list[SocketInfo]:
    """Parse ``ss -tinpH state established`` output (with ``-p`` and ``-i``)."""
    records: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0].isspace():
            if current is not None:
                current = current + " " + line.strip()
            continue
        if current is not None:
            records.append(current)
        current = line.strip()
    if current is not None:
        records.append(current)

    sockets: list[SocketInfo] = []
    for record in records:
        tokens = record.split()
        if not tokens:
            continue
        # Normally Recv-Q Send-Q Local Peer [users...]; tolerate an optional
        # leading state column in case ss was invoked without a state filter.
        if not tokens[0].isdigit() and len(tokens) > 1 and tokens[1].isdigit():
            tokens = tokens[1:]
        if len(tokens) < 4 or not tokens[0].isdigit() or not tokens[1].isdigit():
            continue
        local = tokens[2]
        peer = tokens[3]
        rest = " ".join(tokens[4:])
        process = ""
        pid = 0
        users_match = _USERS_RE.search(rest)
        if users_match:
            process = users_match.group(1)
            try:
                pid = int(users_match.group(2))
            except ValueError:
                pid = 0
        if process:
            process = resolve_process_name(pid, process)
        sent_match = _BYTES_SENT_RE.search(record)
        recv_match = _BYTES_RECV_RE.search(record)
        sent = int(sent_match.group(1)) if sent_match else 0
        recv = int(recv_match.group(1)) if recv_match else 0
        sockets.append(
            SocketInfo(
                local=local,
                peer=peer,
                process=process or "unknown",
                pid=pid,
                bytes_sent=sent,
                bytes_received=recv,
            )
        )
    return sockets


_PROC_NAME_CACHE: dict[int, str] = {}


def resolve_process_name(pid: int, fallback: str) -> str:
    """Prefer the executable basename from /proc over ss's truncated comm."""
    if pid <= 0:
        return fallback or "unknown"
    cached = _PROC_NAME_CACHE.get(pid)
    if cached:
        return cached
    name = fallback
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            first = raw.split(b"\0", 1)[0].decode("utf-8", "replace").strip()
            base = os.path.basename(first)
            if base and not base.startswith("-"):
                name = base
        if name == fallback:
            comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
            if comm:
                name = comm
    except OSError:
        pass
    if len(_PROC_NAME_CACHE) > 4096:
        _PROC_NAME_CACHE.clear()
    _PROC_NAME_CACHE[pid] = name
    return name or "unknown"


def parse_proc_net_dev(text: str) -> tuple[int, int]:
    """Return (rx_bytes, tx_bytes) summed over all non-loopback interfaces."""
    rx_total = tx_total = 0
    for line in text.splitlines()[2:]:
        if ":" not in line:
            continue
        name, data = line.split(":", 1)
        if name.strip() == "lo":
            continue
        fields = data.split()
        if len(fields) < 9:
            continue
        try:
            rx_total += int(fields[0])
            tx_total += int(fields[8])
        except ValueError:
            continue
    return rx_total, tx_total


def read_proc_net_dev() -> tuple[int, int] | None:
    try:
        return parse_proc_net_dev(Path("/proc/net/dev").read_text(encoding="ascii", errors="replace"))
    except OSError:
        return None


def run_ss(cmd: list[str] | None = None, timeout: float = 3.0) -> str:
    try:
        result = subprocess.run(
            cmd or _SS_CMD,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout


# ---------------------------------------------------------------------------
# Real network source
# ---------------------------------------------------------------------------

class NetworkSource(threading.Thread):
    """Polls ss + /proc/net/dev on a background thread and feeds Telemetry."""

    def __init__(
        self,
        telemetry: Telemetry,
        resolver: GeoResolver,
        interval: float = 0.8,
        min_event_bytes: int = 512,
        ss_cmd: list[str] | None = None,
    ):
        super().__init__(name="cybermap-network", daemon=True)
        self.telemetry = telemetry
        self.resolver = resolver
        self.interval = max(0.15, interval)
        self.min_event_bytes = max(1, min_event_bytes)
        self.ss_cmd = ss_cmd
        self._stop = threading.Event()
        self._prev: dict[str, tuple[int, int]] = {}
        self._first_poll = True
        self._last_ss_ok = True
        self._up_total = 0
        self._down_total = 0
        self._proc_prev: tuple[int, int, float] | None = None
        self._last_poll_mono: float | None = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.poll_once()
            except Exception:
                # A transient parsing or /proc race must never kill the poller.
                pass
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.05, self.interval - elapsed))

    def poll_once(self) -> None:
        now_mono = time.monotonic()
        now_wall = time.time()
        text = run_ss(self.ss_cmd)
        sockets = parse_ss(text)
        self._last_ss_ok = bool(text.strip())

        deltas: list[tuple[str, int, SocketInfo, str]] = []
        prev: dict[str, tuple[int, int]] = {}
        public_peers: set[str] = set()
        total_delta_up = total_delta_down = 0
        seen_this_poll: dict[str, tuple[int, int]] = {}

        for sock in sockets:
            ip, _port = parse_endpoint(sock.peer)
            key = sock.key
            counters = (sock.bytes_sent, sock.bytes_received)
            if not is_public_ip(ip):
                seen_this_poll[key] = counters
                continue
            public_peers.add(ip)
            old = self._prev.get(key)
            if old is None:
                # First poll: baseline existing sockets so historical traffic
                # doesn't flood the map. Sockets created later report from 0.
                if self._first_poll:
                    d_sent = d_recv = 0
                else:
                    d_sent, d_recv = sock.bytes_sent, sock.bytes_received
            else:
                d_sent = max(0, sock.bytes_sent - old[0])
                d_recv = max(0, sock.bytes_received - old[1])
                if d_sent == 0 and d_recv == 0 and sock.bytes_sent < old[0]:
                    # Counter reset (socket reuse): treat as new baseline.
                    d_sent, d_recv = 0, 0
            seen_this_poll[key] = counters
            total_delta_up += d_sent
            total_delta_down += d_recv
            if d_sent >= self.min_event_bytes:
                deltas.append(("out", d_sent, sock, ip))
            if d_recv >= self.min_event_bytes:
                deltas.append(("in", d_recv, sock, ip))

        # Forget sockets that disappeared so a reconnect with the same tuple
        # is treated as a fresh socket.
        self._prev = seen_this_poll
        self._first_poll = False

        up_bps = down_bps = 0.0
        if self._last_ss_ok:
            if self._last_poll_mono is None:
                dt = max(0.05, self.interval)
            else:
                dt = max(0.05, now_mono - self._last_poll_mono)
            up_bps = total_delta_up / dt
            down_bps = total_delta_down / dt
            self._up_total += total_delta_up
            self._down_total += total_delta_down
        else:
            # ss unavailable: fall back to aggregate interface counters for the
            # HUD rates, without per-socket events.
            proc = read_proc_net_dev()
            if proc is not None:
                if self._proc_prev is not None:
                    rx0, tx0, t0 = self._proc_prev
                    dt = max(0.05, now_mono - t0)
                    down_bps = max(0, proc[0] - rx0) / dt
                    up_bps = max(0, proc[1] - tx0) / dt
                    self._up_total += max(0, proc[1] - tx0)
                    self._down_total += max(0, proc[0] - rx0)
                self._proc_prev = (proc[0], proc[1], now_mono)
        self._last_poll_mono = now_mono

        # Emit the largest events first; cap the burst so a bulk transfer over
        # many sockets can't flood the feed in a single poll.
        deltas.sort(key=lambda item: item[1], reverse=True)
        for direction, size, sock, ip in deltas[:10]:
            geo = self.resolver.lookup(ip) if self.resolver else None
            self.telemetry.emit(
                TrafficEvent(
                    ts=now_wall,
                    direction=direction,
                    size=int(size),
                    ip=ip,
                    process=sock.process,
                    geo=geo,
                )
            )

        self.telemetry.set_snapshot(
            Snapshot(
                up_bps=up_bps,
                down_bps=down_bps,
                sockets=len(sockets),
                peers=len(public_peers),
                up_total=self._up_total,
                down_total=self._down_total,
                geo_ok=bool(self.resolver and self.resolver.available),
                demo=False,
            )
        )


# ---------------------------------------------------------------------------
# Demo source
# ---------------------------------------------------------------------------

DEMO_CITIES: list[GeoLocation] = [
    GeoLocation(50.1109, 8.6821, "Frankfurt", "DE", "Germany"),
    GeoLocation(51.5074, -0.1278, "London", "GB", "United Kingdom"),
    GeoLocation(52.3676, 4.9041, "Amsterdam", "NL", "Netherlands"),
    GeoLocation(48.8566, 2.3522, "Paris", "FR", "France"),
    GeoLocation(40.4168, -3.7038, "Madrid", "ES", "Spain"),
    GeoLocation(59.3293, 18.0686, "Stockholm", "SE", "Sweden"),
    GeoLocation(52.2297, 21.0122, "Warsaw", "PL", "Poland"),
    GeoLocation(37.9838, 23.7275, "Athens", "GR", "Greece"),
    GeoLocation(55.7558, 37.6173, "Moscow", "RU", "Russia"),
    GeoLocation(40.7128, -74.0060, "New York", "US", "United States"),
    GeoLocation(40.7357, -74.1724, "Newark", "US", "United States"),
    GeoLocation(39.0438, -77.4874, "Ashburn", "US", "United States"),
    GeoLocation(37.7749, -122.4194, "San Francisco", "US", "United States"),
    GeoLocation(32.7767, -96.7970, "Dallas", "US", "United States"),
    GeoLocation(43.6532, -79.3832, "Toronto", "CA", "Canada"),
    GeoLocation(-23.5505, -46.6333, "Sao Paulo", "BR", "Brazil"),
    GeoLocation(-34.6037, -58.3816, "Buenos Aires", "AR", "Argentina"),
    GeoLocation(6.5244, 3.3792, "Lagos", "NG", "Nigeria"),
    GeoLocation(-26.2041, 28.0473, "Johannesburg", "ZA", "South Africa"),
    GeoLocation(25.2048, 55.2708, "Dubai", "AE", "United Arab Emirates"),
    GeoLocation(19.0760, 72.8777, "Mumbai", "IN", "India"),
    GeoLocation(1.3521, 103.8198, "Singapore", "SG", "Singapore"),
    GeoLocation(35.6762, 139.6503, "Tokyo", "JP", "Japan"),
    GeoLocation(37.5665, 126.9780, "Seoul", "KR", "South Korea"),
    GeoLocation(22.3193, 114.1694, "Hong Kong", "HK", "Hong Kong"),
    GeoLocation(-33.8688, 151.2093, "Sydney", "AU", "Australia"),
]

DEMO_PROCESSES = [
    "firefox-esr", "chromium", "steam", "discord", "spotify", "curl",
    "opencode-cli", "Thunderbird", "qbittorrent", "telegram", "vlc", "git",
    "steamwebhelper", "mullvad", "nextcloud", "protonmail",
]


class DemoSource(threading.Thread):
    """Generates plausible worldwide traffic for previews, demos and tests.

    The generator is deterministic for a given seed and advances in real
    (fractional) seconds, so previews can fast-forward it synchronously.
    """

    def __init__(
        self,
        telemetry: Telemetry,
        seed: int = 1337,
        motion: str = "normal",
        tick: float = 0.12,
    ):
        super().__init__(name="cybermap-demo", daemon=True)
        import random

        self.rng = random.Random(seed)
        self.telemetry = telemetry
        self.tick = max(0.02, tick)
        self.motion_mult = {"calm": 0.65, "normal": 1.0, "hyper": 1.6}.get(motion, 1.0)
        self._stop = threading.Event()
        self._up_total = 0.0
        self._down_total = 0.0
        self._target_up = 620_000.0
        self._target_down = 3_200_000.0
        self._cur_up = 520_000.0
        self._cur_down = 2_400_000.0
        self._burst_left = 0.0
        self._burst_city: GeoLocation | None = None
        self._burst_proc = ""
        self._burst_dir = "in"
        self._active_until: list[float] = []
        self._event_acc = 0.0
        self._burst_acc = 0.0
        self._spike_acc = 0.0

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            self._step(dt=self.tick)
            self._stop.wait(self.tick)

    def advance(self, seconds: float, now_wall: float | None = None) -> None:
        """Simulate *seconds* of demo traffic synchronously (for previews/tests)."""
        remaining = max(0.0, float(seconds))
        while remaining > 1e-9:
            dt = min(0.05, remaining)
            self._step(dt=dt, now_wall=now_wall)
            remaining -= dt

    def _emit_event(self, direction: str, city: GeoLocation, process: str, size: int, now_wall: float) -> None:
        self.telemetry.emit(
            TrafficEvent(
                ts=now_wall,
                direction=direction,
                size=size,
                ip=self._fake_ip(city),
                process=process,
                geo=city,
            )
        )
        self._active_until.append(time.monotonic() + self.rng.uniform(6.0, 14.0))

    @staticmethod
    def _fake_ip(city: GeoLocation) -> str:
        acc = 0
        for ch in city.city + city.country_code:
            acc = (acc * 131 + ord(ch)) & 0xFFFFFFFF
        a = 11 + acc % 180
        b = (acc >> 8) % 250
        c = (acc >> 16) % 250
        d = 1 + (acc >> 24) % 253
        return f"{a}.{b}.{c}.{d}"

    def _step(self, dt: float | None = None, now_wall: float | None = None) -> None:
        rng = self.rng
        dt = self.tick if dt is None else max(1e-4, float(dt))
        now_wall = now_wall if now_wall is not None else time.time()
        mono = time.monotonic()
        motion = self.motion_mult

        # Slowly wandering background throughput with occasional spikes.
        vol = 0.55 * math.sqrt(dt)
        self._target_down *= math.exp(rng.gauss(0.0, vol))
        self._target_up *= math.exp(rng.gauss(0.0, vol))
        self._spike_acc += dt
        if self._spike_acc > 1.5:
            self._spike_acc = 0.0
            if rng.random() < 0.18:
                self._target_down *= rng.uniform(1.4, 2.5)
            if rng.random() < 0.14:
                self._target_up *= rng.uniform(1.4, 2.3)
        self._target_down = min(22_000_000.0, max(400_000.0, self._target_down))
        self._target_up = min(9_000_000.0, max(90_000.0, self._target_up))

        lerp = 1.0 - math.exp(-dt * 2.4)
        self._cur_up += (self._target_up - self._cur_up) * lerp
        self._cur_down += (self._target_down - self._cur_down) * lerp
        jitter_up = self._cur_up * rng.uniform(0.82, 1.18)
        jitter_down = self._cur_down * rng.uniform(0.85, 1.15)
        self._up_total += jitter_up * dt
        self._down_total += jitter_down * dt

        # Foreground events: lively background chatter, denser in hyper mode.
        self._event_acc += dt * 2.6 * motion
        guard = 0
        while self._event_acc >= 1.0 and guard < 9:
            self._event_acc -= 1.0
            guard += 1
            direction = "in" if rng.random() < 0.56 else "out"
            city = rng.choice(DEMO_CITIES)
            process = rng.choice(DEMO_PROCESSES)
            size = int(min(12_000_000, max(8_000, rng.lognormvariate(12.55, 1.3))))
            self._emit_event(direction, city, process, size, now_wall)

        # Bursts: a sustained flow on one route gives arcs a chance to bloom.
        self._burst_acc += dt
        if self._burst_left <= 0.0 and rng.random() < 0.42 * dt * motion:
            self._burst_city = rng.choice(DEMO_CITIES)
            self._burst_proc = rng.choice(DEMO_PROCESSES)
            self._burst_dir = "in" if rng.random() < 0.6 else "out"
            self._burst_left = rng.uniform(2.6, 5.8)
        if self._burst_left > 0.0 and self._burst_city is not None:
            self._burst_left -= dt
            emit_p = 4.2 * dt * motion
            while emit_p > 0 and rng.random() < emit_p:
                emit_p -= 1.0
                size = int(rng.uniform(30_000, 1_400_000))
                self._emit_event(self._burst_dir, self._burst_city, self._burst_proc, size, now_wall)

        self._active_until = [t for t in self._active_until if t > mono]
        active = min(len(self._active_until), 20)
        peers = min(len(DEMO_CITIES), 7 + active // 2 + (1 if rng.random() < 0.35 else 0))

        self.telemetry.set_snapshot(
            Snapshot(
                up_bps=jitter_up,
                down_bps=jitter_down,
                sockets=22 + peers + int(rng.random() * 10),
                peers=peers,
                up_total=int(self._up_total),
                down_total=int(self._down_total),
                geo_ok=True,
                demo=True,
            )
        )
