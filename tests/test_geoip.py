"""Tests for GeoLocation labels, MMDB lookups and DB discovery."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.geoip import GeoLocation, GeoResolver, find_geoip_db

LIVE_DB = Path(os.environ.get("CYBERMAP_TEST_MMDB", "/tmp/opencode/geo/dbip-city-lite.mmdb"))


class GeoLocationTests(unittest.TestCase):
    def test_labels_and_keys(self):
        loc = GeoLocation(43.6485, -79.3816, "Toronto (Old Toronto)", "CA", "Canada")
        self.assertEqual(loc.clean_city, "Toronto")
        self.assertEqual(loc.label, "TORONTO, CA")
        self.assertEqual(loc.map_name, "TORONTO")
        self.assertIn("toronto", loc.key)
        self.assertEqual(loc.key, GeoLocation(43.6485, -79.3816, "Toronto", "CA", "Canada").key)

    def test_country_only(self):
        loc = GeoLocation(65.0, -18.0, "", "IS", "Iceland")
        self.assertEqual(loc.label, "ICELAND")
        self.assertEqual(loc.map_name, "ICELAND")
        self.assertIn("IS", loc.key)

    def test_resolver_without_database(self):
        resolver = GeoResolver(None)
        self.assertFalse(resolver.available)
        self.assertIsNone(resolver.lookup("1.1.1.1"))
        resolver.close()

    def test_resolver_missing_file(self):
        resolver = GeoResolver(ROOT / "assets" / "geo" / "nope.mmdb")
        self.assertFalse(resolver.available)
        self.assertIsNone(resolver.lookup("8.8.8.8"))
        resolver.close()

    def test_find_geoip_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self.assertIsNone(find_geoip_db(None, tmp_path, tmp_path))
            db_dir = tmp_path / "geoip"
            db_dir.mkdir()
            db_file = db_dir / "dbip-city-lite.mmdb"
            db_file.write_bytes(b"0" * 4096)
            self.assertEqual(find_geoip_db(None, tmp_path, tmp_path), db_file)
            # explicit path wins
            other = tmp_path / "other.mmdb"
            other.write_bytes(b"0" * 4096)
            self.assertEqual(find_geoip_db(str(other), tmp_path, tmp_path), other)

    @unittest.skipUnless(LIVE_DB.is_file() and LIVE_DB.stat().st_size > 100_000, "offline DB-IP test database not available")
    def test_live_mmdb_lookup(self):
        resolver = GeoResolver(LIVE_DB)
        self.assertTrue(resolver.available)
        try:
            loc = resolver.lookup("199.165.136.101")
            self.assertIsNotNone(loc)
            self.assertEqual(loc.country_code, "CA")
            self.assertIn("Toronto", loc.city)
            self.assertAlmostEqual(loc.latitude, 43.65, delta=0.5)
            self.assertAlmostEqual(loc.longitude, -79.38, delta=0.5)

            sydney = resolver.lookup("1.1.1.1")
            self.assertIsNotNone(sydney)
            self.assertEqual(sydney.country_code, "AU")

            self.assertIsNone(resolver.lookup("not-an-ip"))
            self.assertIsNone(resolver.lookup("127.0.0.1"))
            # cached lookups return the same object
            self.assertIs(resolver.lookup("1.1.1.1"), sydney)
            # mapped IPv6 is unwrapped
            self.assertEqual(resolver.lookup("::ffff:1.1.1.1").city, sydney.city)
        finally:
            resolver.close()


if __name__ == "__main__":
    unittest.main()
