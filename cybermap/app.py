"""Command-line entry points for the Cybermap companion."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .config import Config, apply_overrides
from .fonts import configure_fonts
from .geoip import GeoResolver, find_geoip_db
from .network import DemoSource, NetworkSource, Telemetry


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[{stamp}] {message}", flush=True)
    except OSError:
        pass


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="cybermap_stream", description="Cybermap live wallpaper renderer / pixel-stream server")
    ap.add_argument("--plugin-dir", help="Plugin root directory (assets, fonts)")
    ap.add_argument("--data-dir", help="Writable plugin data directory")
    ap.add_argument("--config", help="JSON config written by the Noctalia service")
    ap.add_argument("--socket", help="Unix socket path for the pixel stream")
    ap.add_argument("--width", type=int, help="Stream width")
    ap.add_argument("--height", type=int, help="Stream height")
    ap.add_argument("--fps", type=int, help="Target frames per second")
    ap.add_argument("--palette", help="netrunner | synthwave | ghost")
    ap.add_argument("--motion", help="calm | normal | hyper")
    ap.add_argument("--demo", action="store_true", help="Force synthetic demo traffic")
    ap.add_argument("--live", action="store_true", help="Force real socket telemetry")
    ap.add_argument("--geoip-db", help="Path to a DB-IP Lite / GeoLite2 City MMDB")
    ap.add_argument("--poll-interval", type=float, help="Seconds between ss polls")
    ap.add_argument("--preview", metavar="PNG", help="Render a single preview frame to PNG and exit")
    ap.add_argument("--preview-seconds", type=float, default=8.0, help="Simulated time before the preview frame")
    return ap.parse_args(argv)


def resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    plugin_dir = Path(args.plugin_dir) if args.plugin_dir else Path(__file__).resolve().parent.parent
    if args.data_dir:
        data_dir = Path(args.data_dir)
    else:
        state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        data_dir = Path(state_home) / "noctalia" / "plugins" / "data" / "xkill" / "cybermap"
    return plugin_dir, data_dir


def build_config(args: argparse.Namespace) -> Config:
    cfg = Config.load(args.config)
    overrides: dict[str, object] = {
        "width": args.width,
        "height": args.height,
        "fps": args.fps,
        "palette": args.palette,
        "motion": args.motion,
        "geoip_db": args.geoip_db,
        "poll_interval": args.poll_interval,
    }
    if args.demo:
        overrides["demo_mode"] = True
    if args.live:
        overrides["demo_mode"] = False
    cfg = apply_overrides(cfg, {k: v for k, v in overrides.items() if v is not None})
    return cfg


def open_resolver(cfg: Config, plugin_dir: Path, data_dir: Path) -> GeoResolver:
    db = find_geoip_db(cfg.geoip_db, data_dir, plugin_dir)
    resolver = GeoResolver(db)
    if resolver.available:
        _log(f"geoip: using {resolver.db_path}")
    else:
        _log("geoip: database not found (run noctalia/scripts/fetch-geoip.sh); showing raw IPs only")
    return resolver


def make_source(cfg: Config, telemetry: Telemetry, resolver: GeoResolver):
    if cfg.demo_mode:
        return DemoSource(telemetry, seed=cfg.stream_seed, motion=cfg.motion)
    return NetworkSource(
        telemetry,
        resolver,
        interval=cfg.poll_interval,
        min_event_bytes=cfg.min_event_bytes,
    )


def _save_png(frame: bytes, width: int, height: int, path: str) -> None:
    from PIL import Image

    image = Image.frombuffer("RGBA", (width, height), frame, "raw", "RGBA", 0, 1)
    out = Path(path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(out)


def run_preview(args: argparse.Namespace, cfg: Config, plugin_dir: Path, data_dir: Path) -> int:
    # Fonts must be configured before the renderer imports cairo.
    configure_fonts(plugin_dir, data_dir)
    from .render import Renderer

    telemetry = Telemetry()
    resolver = open_resolver(cfg, plugin_dir, data_dir)
    try:
        renderer = Renderer(cfg, plugin_dir, geo_ok=True if cfg.demo_mode else resolver.available)
        duration = max(0.5, float(args.preview_seconds))
        now = time.monotonic()
        if cfg.demo_mode:
            source = DemoSource(telemetry, seed=cfg.stream_seed, motion=cfg.motion)
            # Warm up the throughput history for a full sparkline (events discarded).
            warm = 0.0
            while warm < 60.0:
                source.advance(0.5)
                snap = telemetry.snapshot()
                renderer.history.append((snap.down_bps, snap.up_bps))
                telemetry.drain_events()
                warm += 0.5
            renderer.set_history(list(renderer.history))
            steps = max(1, int(duration * 30))
            dt = duration / steps
            wall0 = time.time() - duration
            frame = b""
            for i in range(steps):
                source.advance(dt)
                events = telemetry.drain_events()
                snap = telemetry.snapshot()
                frame = renderer.render(now + (i + 1) * dt, dt, snap, events, wall=wall0 + (i + 1) * dt)
        else:
            source = NetworkSource(telemetry, resolver, interval=cfg.poll_interval, min_event_bytes=cfg.min_event_bytes)
            source.poll_once()
            time.sleep(min(2.0, max(0.4, cfg.poll_interval)))
            source.poll_once()
            events = telemetry.drain_events()
            snap = telemetry.snapshot()
            steps = max(1, int(duration * 30))
            dt = duration / steps
            renderer.ingest(events, now)
            events = []
            frame = b""
            for i in range(steps):
                frame = renderer.render(now + (i + 1) * dt, dt, snap, [], wall=time.time())
        _save_png(frame, cfg.width, cfg.height, args.preview)
        _log(f"preview written: {args.preview} ({cfg.width}x{cfg.height}, {duration:.1f}s simulated, demo={cfg.demo_mode})")
        return 0
    finally:
        resolver.close()


def run_stream(args: argparse.Namespace, cfg: Config, plugin_dir: Path, data_dir: Path) -> int:
    configure_fonts(plugin_dir, data_dir)
    from .render import Renderer
    from .server import FrameServer

    socket_path = args.socket or str(data_dir / "cybermap.sock")
    telemetry = Telemetry()
    resolver = open_resolver(cfg, plugin_dir, data_dir)
    renderer = Renderer(cfg, plugin_dir, geo_ok=resolver.available and not cfg.demo_mode)
    server = FrameServer(socket_path, cfg.width, cfg.height)
    source = make_source(cfg, telemetry, resolver)
    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        stop_event.set()

    try:
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)
        try:
            signal.signal(signal.SIGHUP, handle_signal)
        except (AttributeError, ValueError):
            pass
    except ValueError:
        pass  # not in the main thread (tests)

    source.start()
    _log(
        f"streaming on {socket_path} at {cfg.width}x{cfg.height}@{cfg.fps}fps "
        f"palette={cfg.palette} motion={cfg.motion} demo={cfg.demo_mode}"
    )
    frame_interval = 1.0 / float(cfg.fps)
    next_frame = time.monotonic()
    last_now = next_frame
    frames = 0
    slow_frames = 0
    try:
        while not stop_event.is_set() and not server.stopped.is_set():
            if not server.has_clients:
                # Nobody is watching: discard queued events and idle cheaply.
                telemetry.drain_events()
                server.wait_for_client(0.25)
                next_frame = time.monotonic()
                last_now = next_frame
                continue
            now = time.monotonic()
            dt = min(0.25, max(0.0, now - last_now))
            last_now = now
            snap = telemetry.snapshot()
            events = telemetry.drain_events()
            wall = time.time()
            t_draw = time.monotonic()
            try:
                frame = renderer.render(now, dt, snap, events, wall=wall)
            except Exception as exc:  # keep the stream alive on transient errors
                _log(f"render error: {type(exc).__name__}: {exc}")
                frame = None
            if frame is not None:
                server.update(frame)
                frames += 1
                draw_ms = (time.monotonic() - t_draw) * 1000.0
                if draw_ms > frame_interval * 1000.0 * 1.4:
                    slow_frames += 1
                    if slow_frames in (10, 100, 1000):
                        _log(f"perf: {draw_ms:.1f} ms/frame (budget {frame_interval * 1000.0:.1f} ms), fps target {cfg.fps}")
                if frames in (1, 30, 120):
                    _log(f"streaming frames ok (frame {frames}, {draw_ms:.1f} ms)")
            next_frame += frame_interval
            sleep_s = next_frame - time.monotonic()
            if sleep_s > 0.0:
                stop_event.wait(sleep_s)
            else:
                next_frame = time.monotonic()
    finally:
        server.stop()
        try:
            source.stop()
        except Exception:
            pass
        resolver.close()
        _log("renderer stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plugin_dir, data_dir = resolve_paths(args)
    cfg = build_config(args)
    if args.preview:
        return run_preview(args, cfg, plugin_dir, data_dir)
    if not args.socket:
        args.socket = str(data_dir / "cybermap.sock")
    return run_stream(args, cfg, plugin_dir, data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
