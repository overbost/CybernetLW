"""Renderer, demo pipeline and preview tests (small resolution for speed)."""

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from PIL import Image

from cybermap.config import Config
from cybermap.fonts import configure_fonts
from cybermap.geoip import GeoLocation
from cybermap.network import Snapshot, TrafficEvent

_FONT_TMP = tempfile.mkdtemp(prefix="cybermap-test-fonts-")
configure_fonts(ROOT, _FONT_TMP)

from cybermap.render import (  # noqa: E402
    FEED_EXPIRE,
    HISTORY_SAMPLES,
    Renderer,
    solar_elevation,
    solar_position,
    terminator_latitude,
)

CITIES = {
    "ny": GeoLocation(40.7128, -74.0060, "New York", "US", "United States"),
    "fra": GeoLocation(50.1109, 8.6821, "Frankfurt", "DE", "Germany"),
    "tok": GeoLocation(35.6762, 139.6503, "Tokyo", "JP", "Japan"),
}


def make_renderer(palette="netrunner", demo=True, **cfg_overrides):
    cfg = Config().normalized()
    cfg.width, cfg.height = 640, 360
    cfg.palette = palette
    cfg.fps = 30
    for key, value in cfg_overrides.items():
        setattr(cfg, key, value)
    cfg.normalize()
    return Renderer(cfg, ROOT, geo_ok=True, start_time=1000.0)


def make_snapshot(**overrides):
    snap = Snapshot(
        up_bps=420_000.0,
        down_bps=2_600_000.0,
        sockets=27,
        peers=9,
        up_total=1_500_000,
        down_total=12_000_000,
        geo_ok=True,
        demo=True,
    )
    for key, value in overrides.items():
        setattr(snap, key, value)
    return snap


def sample_events(wall=1_700_000_000.0):
    return [
        TrafficEvent(ts=wall, direction="in", size=2_400_000, ip="203.0.113.10", process="firefox-esr", geo=CITIES["ny"]),
        TrafficEvent(ts=wall, direction="out", size=450_000, ip="203.0.113.11", process="opencode-cli", geo=CITIES["fra"]),
        TrafficEvent(ts=wall, direction="in", size=60_000, ip="203.0.113.12", process="steam", geo=CITIES["tok"]),
        TrafficEvent(ts=wall, direction="out", size=90_000, ip="203.0.113.13", process="curl", geo=CITIES["ny"]),
    ]


class RendererTests(unittest.TestCase):
    def test_render_empty_frame_is_opaque_and_sized(self):
        r = make_renderer()
        frame = r.render(1000.0, 0.0, make_snapshot(), [], wall=1_700_000_000.0)
        self.assertIsInstance(frame, bytes)
        self.assertEqual(len(frame), 640 * 360 * 4)
        # Every pixel is opaque and the base is not blank.
        alpha = frame[3::4]
        self.assertEqual(alpha, b"\xff" * (640 * 360))
        rgb = frame[0::4] + frame[1::4] + frame[2::4]
        self.assertGreater(max(rgb) - min(rgb), 100)

    def test_events_create_arcs_nodes_feed_and_animation(self):
        r = make_renderer()
        snap = make_snapshot()
        empty = r.render(1000.0, 0.0, snap, [], wall=1_700_000_000.0)
        r.set_history([(snap.down_bps, snap.up_bps)] * HISTORY_SAMPLES)
        events = sample_events()
        frame = r.render(1000.3, 0.1, snap, events, wall=1_700_000_001.0)
        # The first entry appears immediately, the rest of the burst is queued
        # and released at a readable pace by advance().
        self.assertEqual(len(r.feed), 1)
        self.assertEqual(len(r.feed_queue), 3)
        self.assertEqual(len(r.nodes), 3)
        # New York has both an inbound and an outbound arc.
        self.assertTrue(any(k[0] == CITIES["ny"].key and k[1] == "in" for k in r.arcs))
        self.assertTrue(any(k[0] == CITIES["ny"].key and k[1] == "out" for k in r.arcs))
        self.assertEqual(len([k for k in r.arcs if k[0] == CITIES["ny"].key]), 2)
        self.assertTrue(all(arc.pulses for arc in r.arcs.values()))
        self.assertNotEqual(frame, empty)
        self.assertEqual(len(frame), 640 * 360 * 4)

        # Advance simulated time: the whole batch reaches the feed, pulses
        # finish, then arcs and feed entries eventually expire.
        now = 1000.3
        for _ in range(24):
            now += 0.05
            r.render(now, 0.05, snap, [], wall=1_700_000_002.0)
        self.assertEqual(len(r.feed_queue), 0)
        self.assertEqual(len(r.feed), 4)
        self.assertTrue(all(not arc.pulses for arc in r.arcs.values()))
        for _ in range(520):
            now += 0.05
            r.advance(0.05, now, snap)
        self.assertEqual(r.arcs, {})
        self.assertEqual(r.feed, [])
        self.assertGreater(now - 1000.3, FEED_EXPIRE)

    def test_feed_pacing_slot_animation_and_history_sampling(self):
        r = make_renderer()
        snap = make_snapshot(down_bps=1_000_000.0, up_bps=200_000.0)
        r.set_history([(0.0, 0.0)] * HISTORY_SAMPLES)
        r.render(1000.0, 0.05, snap, sample_events(), wall=1_700_000_000.0)
        self.assertEqual(len(r.feed), 1)
        first = r.feed[0]
        slot0 = first.slot
        now = 1000.0
        for _ in range(2):  # before the next paced release: only the slot animates
            now += 1.0 / 30.0
            r.render(now, 1.0 / 30.0, snap, [], wall=1_700_000_003.0)
        self.assertEqual(len(r.feed), 1)
        self.assertGreater(first.slot, slot0)
        for _ in range(90):  # ~3 seconds at 30 fps -> queue drained, 6 history samples
            now += 1.0 / 30.0
            r.render(now, 1.0 / 30.0, snap, [], wall=1_700_000_003.0)
        self.assertEqual(len(r.feed_queue), 0)
        self.assertEqual(len(r.feed), 4)
        self.assertGreater(first.slot, 2.0)  # pushed down by newer entries
        self.assertGreater(r.disp_down, 500_000.0)
        self.assertEqual(len(r.history), HISTORY_SAMPLES)
        nonzero = [s for s in r.history if s[0] > 0 or s[1] > 0]
        self.assertGreaterEqual(len(nonzero), 5)

    def test_unresolved_event_only_enters_feed(self):
        r = make_renderer()
        snap = make_snapshot(geo_ok=False, demo=False)
        ev = TrafficEvent(ts=1_700_000_000.0, direction="out", size=1234, ip="198.51.100.7", process="curl", geo=None)
        r.render(1000.2, 0.05, snap, [ev], wall=1_700_000_000.0)
        self.assertEqual(len(r.feed), 1)
        self.assertEqual(r.feed[0].label, "198.51.100.7")
        self.assertEqual(r.nodes, {})
        self.assertEqual(r.arcs, {})

    def test_palettes_and_options(self):
        for palette in ("netrunner", "synthwave", "ghost"):
            for show_feed, show_grid, scanlines in ((True, True, True), (False, False, False)):
                r = make_renderer(
                    palette=palette, show_feed=show_feed, show_grid=show_grid, scanlines=scanlines,
                    home_label="TEST LAB // EU", home_lat=48.8566, home_lon=2.3522,
                )
                frame = r.render(1010.0, 0.0, make_snapshot(), sample_events(), wall=1_700_000_000.0)
                self.assertEqual(len(frame), 640 * 360 * 4)

    def test_simulation_status_and_geo_offline(self):
        r = make_renderer()
        live_no_geo = make_snapshot(geo_ok=False, demo=False)
        frame = r.render(1000.0, 0.0, live_no_geo, [], wall=1_700_000_000.0)
        self.assertEqual(len(frame), 640 * 360 * 4)

    def test_day_night_toggle_and_overlay_cache(self):
        wall = datetime(2026, 12, 26, 17, 35, tzinfo=timezone.utc).timestamp()
        snap = make_snapshot()
        on = make_renderer(show_day_night=True)
        off = make_renderer(show_day_night=False)
        frame_on = on.render(1000.0, 0.0, snap, [], wall=wall)
        frame_off = off.render(1000.0, 0.0, snap, [], wall=wall)
        self.assertEqual(len(frame_on), 640 * 360 * 4)
        self.assertNotEqual(frame_on, frame_off)
        self.assertEqual(on._dn_wall, wall)
        self.assertIsNone(off._dn_wall)
        # The overlay is rebuilt only once the solar position has drifted.
        on.render(1000.1, 0.05, snap, [], wall=wall + 30.0)
        self.assertEqual(on._dn_wall, wall)
        on.render(1000.2, 0.05, snap, [], wall=wall + 60.0)
        self.assertEqual(on._dn_wall, wall + 60.0)


class DayNightTests(unittest.TestCase):
    def test_subsolar_point_solstices_and_equinox(self):
        summer = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc).timestamp()
        decl, lon = solar_position(summer)
        self.assertAlmostEqual(decl, 23.44, delta=0.3)
        self.assertAlmostEqual(lon, 0.0, delta=1.0)
        winter = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp()
        decl, lon = solar_position(winter)
        self.assertAlmostEqual(decl, -23.44, delta=0.3)
        self.assertAlmostEqual(lon, 0.0, delta=1.0)
        equinox = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc).timestamp()
        decl, _ = solar_position(equinox)
        self.assertAlmostEqual(decl, 0.0, delta=0.5)

    def test_elevation_and_antipode(self):
        wall = datetime(2026, 12, 26, 17, 35, tzinfo=timezone.utc).timestamp()
        decl, lon = solar_position(wall)
        self.assertAlmostEqual(solar_elevation(decl, lon, decl, lon), 90.0, delta=0.01)
        self.assertAlmostEqual(solar_elevation(-decl, lon + 180.0, decl, lon), -90.0, delta=0.01)
        self.assertGreater(solar_elevation(-10.0, -70.0, decl, lon), 30.0)  # Amazon at local noon
        self.assertLess(solar_elevation(50.1109, 8.6821, decl, lon), -6.0)  # Frankfurt after dusk

    def test_terminator_is_sunrise_sunset_line(self):
        wall = datetime(2026, 12, 26, 17, 35, tzinfo=timezone.utc).timestamp()
        decl, sub_lon = solar_position(wall)
        for lon in (-150.0, -80.0, 0.0, 40.0, 120.0):
            lat = terminator_latitude(lon, decl, sub_lon)
            self.assertTrue(-89.9 < lat < 89.9)
            self.assertAlmostEqual(solar_elevation(lat, lon, decl, sub_lon), 0.0, delta=0.05)


class PreviewTests(unittest.TestCase):
    def test_preview_png(self):
        from cybermap.app import main

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "preview.png"
            rc = main(
                [
                    "--plugin-dir", str(ROOT),
                    "--data-dir", tmp,
                    "--width", "640",
                    "--height", "360",
                    "--demo",
                    "--preview", str(out),
                    "--preview-seconds", "1.0",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            with Image.open(out) as im:
                self.assertEqual(im.size, (640, 360))
                extrema = im.convert("RGB").getextrema()
                self.assertTrue(any(lo != hi for lo, hi in extrema))


if __name__ == "__main__":
    unittest.main()
