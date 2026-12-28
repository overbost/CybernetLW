"""Unit tests for config, formatting and map geometry."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.config import Config, apply_overrides, classify_stream_size
from cybermap.geo import MapRect, asset_path, load_geojson_polygons
from cybermap.render import ascii_upper, fmt_bytes, fmt_rate, fmt_uptime


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = Config().normalized()
        self.assertEqual(cfg.fps, 30)
        self.assertEqual(cfg.palette, "netrunner")
        self.assertEqual(cfg.motion, "normal")
        self.assertEqual((cfg.width, cfg.height), (1920, 1080))
        self.assertAlmostEqual(cfg.home_lat, 50.1109, places=3)
        self.assertAlmostEqual(cfg.home_lon, 8.6821, places=3)

    def test_from_dict_sanitizes_values(self):
        cfg = Config.from_dict(
            {
                "fps": 999,
                "palette": "nope",
                "motion": "warp",
                "demo_mode": "true",
                "show_feed": 0,
                "home_label": "  My Home  ",
                "home_lat": 123.0,
                "home_lon": 200.0,
                "unknown_key": 1,
            }
        )
        self.assertEqual(cfg.fps, 60)
        self.assertEqual(cfg.palette, "netrunner")
        self.assertEqual(cfg.motion, "normal")
        self.assertTrue(cfg.demo_mode)
        self.assertFalse(cfg.show_feed)
        self.assertEqual(cfg.home_label, "My Home")
        self.assertAlmostEqual(cfg.home_lat, 84.0)
        self.assertAlmostEqual(cfg.home_lon, -160.0)

    def test_day_night_toggle_parsing(self):
        self.assertTrue(Config().show_day_night)
        self.assertFalse(Config.from_dict({"show_day_night": False}).show_day_night)
        self.assertFalse(Config.from_dict({"show_day_night": "0"}).show_day_night)
        self.assertTrue(Config.from_dict({"show_day_night": "yes"}).show_day_night)
        cfg = apply_overrides(Config().normalized(), {"show_day_night": False})
        self.assertFalse(cfg.show_day_night)

    def test_load_missing_or_invalid_file_is_tolerant(self):
        self.assertEqual(Config.load("/nonexistent/config.json").fps, 30)
        # A non-JSON file (here the TOML manifest) falls back to defaults.
        self.assertEqual(Config.load(ROOT / "noctalia" / "plugin.toml").palette, "netrunner")
        self.assertEqual(Config.load(None).width, 1920)

    def test_classify_stream_size(self):
        self.assertEqual(classify_stream_size(1920, 1080), (1920, 1080))
        w, h = classify_stream_size(7680, 4320)
        self.assertLessEqual(w * h, 4_194_304)
        self.assertLessEqual(w, 4096)
        self.assertAlmostEqual(w / h, 7680 / 4320, delta=0.02)
        w, h = classify_stream_size(0, -5)
        self.assertEqual((w, h), (1920, 1080))

    def test_apply_overrides(self):
        cfg = Config().normalized()
        cfg = apply_overrides(cfg, {"demo_mode": True, "fps": 15, "palette": "ghost", "width": None})
        self.assertTrue(cfg.demo_mode)
        self.assertEqual(cfg.fps, 15)
        self.assertEqual(cfg.palette, "ghost")


class FormatTests(unittest.TestCase):
    def test_fmt_bytes(self):
        self.assertEqual(fmt_bytes(0), "0 B")
        self.assertEqual(fmt_bytes(999), "999 B")
        self.assertEqual(fmt_bytes(1024), "1.00 KB")
        self.assertEqual(fmt_bytes(10 * 1024), "10.0 KB")
        self.assertEqual(fmt_bytes(250 * 1024 * 1024), "250 MB")
        self.assertEqual(fmt_bytes(-5), "0 B")
        self.assertTrue(fmt_rate(2048).endswith("/s"))

    def test_fmt_uptime(self):
        self.assertEqual(fmt_uptime(0), "00:00:00")
        self.assertEqual(fmt_uptime(3661), "01:01:01")

    def test_ascii_upper(self):
        self.assertEqual(ascii_upper("São Paulo"), "SAO PAULO")
        self.assertEqual(ascii_upper("Zürich"), "ZURICH")


class GeoTests(unittest.TestCase):
    def setUp(self):
        self.rect = MapRect(x=100.0, y=50.0, w=1800.0, h=720.0)

    def test_projection_center_and_corners(self):
        self.assertEqual(self.rect.project(84.0, -180.0), (100.0, 50.0))
        x, y = self.rect.project(-60.0, 180.0)
        self.assertAlmostEqual(x, 100.0)  # 180 wraps to -180
        self.assertAlmostEqual(y, 770.0)
        x, y = self.rect.project(0.0, 0.0)
        self.assertAlmostEqual(x, 1000.0)
        self.assertAlmostEqual(y, 50.0 + 84.0 / 144.0 * 720.0)

    def test_raw_projection_does_not_wrap(self):
        x, _ = self.rect.project_raw(0.0, 180.0)
        self.assertAlmostEqual(x, 1900.0)
        x, _ = self.rect.project_raw(0.0, -180.0)
        self.assertAlmostEqual(x, 100.0)

    def test_unproject_roundtrip(self):
        lat, lon = 48.8566, 2.3522
        x, y = self.rect.project(lat, lon)
        lat2, lon2 = self.rect.unproject(x, y)
        self.assertAlmostEqual(lat, lat2, places=6)
        self.assertAlmostEqual(lon, lon2, places=6)

    def test_bundled_geojson_loads(self):
        land = load_geojson_polygons(str(asset_path(ROOT, "ne_110m_land.geojson")))
        self.assertGreater(len(land), 100)
        for poly in land[:5]:
            for ring in poly:
                self.assertGreaterEqual(len(ring), 3)
                for lon, lat in ring[:10]:
                    self.assertTrue(-180.0 <= lon <= 180.0)
                    self.assertTrue(-90.0 <= lat <= 90.0)
        missing = load_geojson_polygons(str(ROOT / "does-not-exist.geojson"))
        self.assertEqual(missing, ())


if __name__ == "__main__":
    unittest.main()
