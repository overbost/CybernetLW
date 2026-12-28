"""Tests for the authenticated browser/MJPEG server and responsive layout."""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from PIL import Image

from cybermap.config import Config
from cybermap.fonts import configure_fonts
from cybermap.geoip import GeoResolver
from cybermap.network import Snapshot
from cybermap.web import (
    CybermapHTTPServer,
    StreamHub,
    WebApplication,
    WebSettings,
    check_basic_auth,
    create_server,
    load_config,
    load_settings,
    main as web_main,
    normalize_viewport_size,
    parse_args,
)

_FONT_TMP = tempfile.mkdtemp(prefix="cybermap-test-web-fonts-")
configure_fonts(ROOT, _FONT_TMP)

from cybermap.render import Renderer  # noqa: E402


def wait_until(predicate, timeout=4.0, step=0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class AuthAndSettingsTests(unittest.TestCase):
    def test_basic_auth_check(self):
        good = "Basic " + base64.b64encode(b"admin:s3cret").decode()
        self.assertTrue(check_basic_auth(good, "admin", "s3cret"))
        self.assertFalse(check_basic_auth(good, "admin", "wrong"))
        self.assertFalse(check_basic_auth(good, "other", "s3cret"))
        self.assertFalse(check_basic_auth(None, "admin", "s3cret"))
        self.assertFalse(check_basic_auth("Bearer abc", "admin", "s3cret"))
        self.assertFalse(check_basic_auth("Basic !!!not-base64!!!", "admin", "s3cret"))
        no_colon = "Basic " + base64.b64encode(b"admin").decode()
        self.assertFalse(check_basic_auth(no_colon, "admin", "s3cret"))
        colon_password = "Basic " + base64.b64encode(b"admin:a:b").decode()
        self.assertTrue(check_basic_auth(colon_password, "admin", "a:b"))

    def test_settings_validation_and_env_loading(self):
        with self.assertRaises(ValueError):
            load_settings(parse_args([]), env={"CYBERMAP_AUTH": "on"})
        with self.assertRaises(ValueError):
            load_settings(
                parse_args([]),
                env={"CYBERMAP_AUTH": "on", "CYBERMAP_USER": "bad:user", "CYBERMAP_PASSWORD": "x"},
            )
        disabled = load_settings(parse_args(["--no-auth"]), env={"CYBERMAP_AUTH": "on"})
        self.assertFalse(disabled.auth_enabled)
        self.assertEqual(disabled.username, "admin")

        with tempfile.NamedTemporaryFile("w", delete=False) as handle:
            handle.write("file-secret\n")
            pw_path = handle.name
        try:
            settings = load_settings(
                parse_args([]),
                env={
                    "CYBERMAP_AUTH": "on",
                    "CYBERMAP_USER": "bob",
                    "CYBERMAP_PASSWORD_FILE": pw_path,
                    "CYBERMAP_WEB_HOST": "127.0.0.1",
                    "CYBERMAP_WEB_PORT": "9090",
                    "CYBERMAP_JPEG_QUALITY": "90",
                    "CYBERMAP_MAX_WIDTH": "1280",
                    "CYBERMAP_MAX_PIXELS": "500000",
                    "CYBERMAP_MAX_STREAMS": "3",
                    "CYBERMAP_IDLE_SECONDS": "2.5",
                },
            )
        finally:
            os.unlink(pw_path)
        self.assertTrue(settings.auth_enabled)
        self.assertEqual(settings.username, "bob")
        self.assertEqual(settings.password, "file-secret")
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 9090)
        self.assertEqual(settings.jpeg_quality, 90)
        self.assertEqual(settings.max_width, 1280)
        self.assertEqual(settings.max_pixels, 500000)
        self.assertEqual(settings.max_streams, 3)
        self.assertAlmostEqual(settings.idle_seconds, 2.5)

        cli = load_settings(
            parse_args(["--port", "1234", "--user", "cli", "--password", "p", "--max-streams", "99"]),
            env={"CYBERMAP_WEB_PORT": "9090", "CYBERMAP_MAX_STREAMS": "2"},
        )
        self.assertEqual(cli.port, 1234)
        self.assertEqual(cli.username, "cli")
        self.assertEqual(cli.max_streams, 16)

        with self.assertRaises(ValueError):
            WebSettings(password="").validate()

    def test_env_rendering_config(self):
        cfg = load_config(
            parse_args([]),
            env={
                "CYBERMAP_WIDTH": "800",
                "CYBERMAP_HEIGHT": "600",
                "CYBERMAP_FPS": "12",
                "CYBERMAP_PALETTE": "ghost",
                "CYBERMAP_MOTION": "hyper",
                "CYBERMAP_DEMO_MODE": "1",
                "CYBERMAP_SHOW_FEED": "0",
                "CYBERMAP_SHOW_DAY_NIGHT": "0",
                "CYBERMAP_HOME_LABEL": "TEST // XX",
                "CYBERMAP_HOME_LAT": "1.5",
                "CYBERMAP_HOME_LON": "2.5",
            },
        )
        self.assertEqual((cfg.width, cfg.height), (800, 600))
        self.assertEqual(cfg.fps, 12)
        self.assertEqual(cfg.palette, "ghost")
        self.assertEqual(cfg.motion, "hyper")
        self.assertTrue(cfg.demo_mode)
        self.assertFalse(cfg.show_feed)
        self.assertFalse(cfg.show_day_night)
        self.assertEqual(cfg.home_label, "TEST // XX")
        self.assertAlmostEqual(cfg.home_lat, 1.5)
        self.assertAlmostEqual(cfg.home_lon, 2.5)


    def test_port_in_use_reports_configuration_error(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            with tempfile.TemporaryDirectory(prefix="cybermap-port-test-") as data:
                with self.assertLogs("cybermap.web", level="ERROR") as logs:
                    rc = web_main(
                        [
                            "--plugin-dir", str(ROOT),
                            "--data-dir", data,
                            "--host", "127.0.0.1",
                            "--port", str(port),
                            "--no-auth",
                            "--demo",
                        ]
                    )
            self.assertEqual(rc, 2)
            self.assertTrue(any("cannot listen" in line for line in logs.output))
            self.assertTrue(any(str(port) in line for line in logs.output))
        finally:
            sock.close()


class ViewportTests(unittest.TestCase):
    def test_normalize_viewport_size(self):
        self.assertEqual(normalize_viewport_size(1280, 720, max_width=1920, max_pixels=2073600), (1280, 720))
        self.assertEqual(normalize_viewport_size(1920, 1080, max_width=1920, max_pixels=2073600), (1920, 1080))
        self.assertEqual(normalize_viewport_size(3840, 2160, max_width=1920, max_pixels=2073600), (1920, 1080))
        self.assertEqual(normalize_viewport_size(860, 1864, max_width=1920, max_pixels=2073600), (860, 1864))
        # Ultrawide preserves aspect ratio while respecting the width cap.
        w, h = normalize_viewport_size(3440, 1440, max_width=1920, max_pixels=2073600)
        self.assertEqual(w, 1920)
        self.assertLessEqual(w * h, 2073600)
        self.assertAlmostEqual(w / h, 3440 / 1440, delta=0.01)
        # 8K square: width, side and pixel limits all hold, dimensions are even.
        w, h = normalize_viewport_size(8000, 8000, max_width=1920, max_pixels=2073600)
        self.assertLessEqual(w, 1920)
        self.assertLessEqual(w * h, 2073600)
        self.assertEqual((w % 2, h % 2), (0, 0))
        self.assertAlmostEqual(w / h, 1.0, delta=0.01)
        # Out-of-range/missing values fall back to defaults or minimum size.
        self.assertEqual(normalize_viewport_size(None, None, default_width=640, default_height=360), (640, 360))
        self.assertEqual(normalize_viewport_size("bad", "1", default_width=640, default_height=360), (640, 360))
        self.assertEqual(normalize_viewport_size(1, 1), (160, 160))
        w, h = normalize_viewport_size(4000, 2000, max_width=1280, max_pixels=921600)
        self.assertEqual((w, h), (1280, 640))


class ResponsiveLayoutTests(unittest.TestCase):
    def _render(self, width, height, **overrides):
        cfg = Config.from_dict(
            {
                "width": width,
                "height": height,
                "palette": "netrunner",
                "demo_mode": True,
                "show_feed": True,
                **overrides,
            }
        )
        renderer = Renderer(cfg, ROOT, geo_ok=True, start_time=0.0)
        snap = Snapshot(up_bps=420_000.0, down_bps=2_600_000.0, sockets=18, peers=7, demo=True, geo_ok=True)
        frame = renderer.render(2.0, 0.05, snap, [], wall=1_700_000_000.0)
        return renderer, frame

    def test_portrait_and_square_stack_panels_within_canvas(self):
        for width, height in ((360, 800), (430, 932), (800, 800), (1024, 1024)):
            with self.subTest(size=(width, height)):
                renderer, frame = self._render(width, height)
                self.assertEqual(len(frame), width * height * 4)
                self.assertTrue(renderer.compact)
                fx, fy, fw, fh = renderer.feed_rect
                sx, sy, sw, sh = renderer.stats_rect
                self.assertGreaterEqual(fx, 0)
                self.assertGreaterEqual(fy, 0)
                self.assertLessEqual(fx + fw, width)
                self.assertLessEqual(fy + fh, sy)
                self.assertLessEqual(sx + sw, width)
                self.assertLessEqual(sy + sh, height)
                self.assertLessEqual(renderer.map_rect.y + renderer.map_rect.h, fy)
                self.assertGreaterEqual(renderer.map_rect.x, 0)
                self.assertLessEqual(renderer.map_rect.x + renderer.map_rect.w, width)

    def test_landscape_and_ultrawide_keep_wide_layout(self):
        for width, height in ((900, 500), (1280, 720), (1720, 720), (1920, 1080)):
            with self.subTest(size=(width, height)):
                renderer, frame = self._render(width, height)
                self.assertEqual(len(frame), width * height * 4)
                self.assertFalse(renderer.compact)
                fx, fy, fw, fh = renderer.feed_rect
                sx, sy, sw, sh = renderer.stats_rect
                self.assertLessEqual(fx + fw, sx)
                self.assertLessEqual(sy + sh, height)
                self.assertGreaterEqual(renderer.map_rect.x, 0)
                self.assertLessEqual(renderer.map_rect.x + renderer.map_rect.w, width)
                self.assertLess(renderer.map_rect.x + renderer.map_rect.w, width)  # fills wide viewport
                if width >= 1600:
                    self.assertGreater(renderer.map_rect.w, 0.9 * width)


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cybermap-web-test-")
        self.settings = WebSettings(
            host="127.0.0.1",
            port=0,
            auth_enabled=True,
            username="admin",
            password="s3cret",
            jpeg_quality=70,
            max_width=1280,
            max_pixels=1280 * 720,
            max_streams=2,
            idle_seconds=0.6,
        ).validate()
        self.cfg = Config.from_dict(
            {
                "width": 640,
                "height": 360,
                "fps": 10,
                "demo_mode": True,
                "palette": "netrunner",
                "show_feed": True,
            }
        )
        self.resolver = GeoResolver(None)
        self.app = WebApplication(self.cfg, self.settings, ROOT, self.tmp.name, self.resolver)
        self.server = create_server(self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.app.start()
        self.thread.start()
        self.auth = "Basic " + base64.b64encode(b"admin:s3cret").decode()

    def tearDown(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self.app.stop()
            self.thread.join(timeout=2.0)
            self.tmp.cleanup()

    def _get(self, path, *, auth=True, method="GET", timeout=5.0):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {}
        if auth is True:
            headers["Authorization"] = self.auth
        elif isinstance(auth, str):
            headers["Authorization"] = auth
        try:
            conn.request(method, path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def test_healthz_is_public_json(self):
        status, headers, body = self._get("/healthz", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["service"], "cybermap-web")
        self.assertTrue(data["demo"])
        self.assertTrue(data["auth"])
        self.assertEqual(data["max_streams"], 2)
        self.assertNotIn("password", body.decode().lower())
        status, _, body = self._get("/healthz", auth=False, method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_page_and_endpoints_require_basic_auth(self):
        for path in ("/", "/stream.mjpg", "/snapshot.jpg"):
            status, headers, body = self._get(path, auth=False)
            self.assertEqual(status, 401, path)
            self.assertIn("Basic", headers.get("www-authenticate", ""))
            self.assertIn(b"Authentication required", body)
        status, _, _ = self._get("/", auth="Basic " + base64.b64encode(b"admin:wrong").decode())
        self.assertEqual(status, 401)
        status, headers, body = self._get("/", auth=self.auth)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("content-security-policy", headers)
        html = body.decode("utf-8")
        self.assertIn('name="viewport"', html)
        self.assertIn("stream.mjpg", html)
        self.assertIn("devicePixelRatio", html)
        self.assertIn("addEventListener('resize'", html)
        self.assertIn("object-fit: fill", html)
        self.assertIn("dvh", html)

    def test_snapshot_jpeg_and_dimension_clamping(self):
        status, headers, body = self._get("/snapshot.jpg?w=320&h=180")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertTrue(body.startswith(b"\xff\xd8"))
        self.assertTrue(body.endswith(b"\xff\xd9"))
        with Image.open(io.BytesIO(body)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (320, 180))
            self.assertTrue(any(lo != hi for lo, hi in image.convert("RGB").getextrema()))

        # Oversized request is clamped to max_width / max_pixels while
        # preserving aspect ratio.
        status, _, body = self._get("/snapshot.jpg?w=4000&h=2000")
        self.assertEqual(status, 200)
        with Image.open(io.BytesIO(body)) as image:
            w, h = image.size
        self.assertLessEqual(w, 1280)
        self.assertLessEqual(w * h, 1280 * 720)
        self.assertEqual((w % 2, h % 2), (0, 0))
        self.assertAlmostEqual(w / h, 2.0, delta=0.02)

        # Invalid dimensions fall back to the configured default size.
        status, _, body = self._get("/snapshot.jpg?w=nope&h=zzz")
        self.assertEqual(status, 200)
        with Image.open(io.BytesIO(body)) as image:
            self.assertEqual(image.size, (640, 360))

        status, _, _ = self._get("/missing")
        self.assertEqual(status, 404)

    def test_stream_mjpeg_first_frame_and_idle_cleanup(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8.0)
        conn.request("GET", "/stream.mjpg?w=320&h=180", headers={"Authorization": self.auth})
        resp = conn.getresponse()
        try:
            self.assertEqual(resp.status, 200)
            self.assertIn("multipart/x-mixed-replace", resp.getheader("Content-Type", ""))
            self.assertEqual(resp.getheader("X-Cybermap-Width"), "320")
            self.assertEqual(resp.getheader("X-Cybermap-Height"), "180")
            line = resp.fp.readline()
            self.assertEqual(line.strip(), b"--frame")
            headers = {}
            while True:
                raw = resp.fp.readline()
                if not raw or raw in (b"\r\n", b"\n"):
                    break
                key, _, value = raw.decode("ascii", "replace").partition(":")
                headers[key.strip().lower()] = value.strip()
            self.assertEqual(headers.get("content-type"), "image/jpeg")
            length = int(headers["content-length"])
            jpeg = resp.fp.read(length)
            self.assertEqual(len(jpeg), length)
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))
            self.assertTrue(jpeg.endswith(b"\xff\xd9"))
            with Image.open(io.BytesIO(jpeg)) as image:
                self.assertEqual(image.size, (320, 180))
            self.assertTrue(wait_until(lambda: self.app.hub.stream_count() == 1))
            self.assertEqual(self.app.hub.active_streams()[0]["subscribers"], 1)
        finally:
            resp.close()
            conn.close()

        self.assertTrue(wait_until(lambda: self.app.hub.stream_count() == 0))
        self.assertTrue(wait_until(lambda: self.app.hub.cached_stream_count() == 0, timeout=4.0))

    def test_hub_shares_same_size_and_caps_distinct_sizes(self):
        hub = self.app.hub
        s1, size1 = hub.subscribe(320, 180)
        s2, size2 = hub.subscribe(320, 180)
        self.assertIs(s1, s2)
        self.assertEqual((size1, size2), ((320, 180), (320, 180)))
        self.assertEqual(s1.subscribers, 2)
        try:
            s3, size3 = hub.subscribe(640, 360)
            self.assertIsNot(s3, s1)
            self.assertEqual(size3, (640, 360))
            # At max_streams the closest active size is reused (aspect match,
            # then area) instead of spawning another renderer.
            s4, size4 = hub.subscribe(1280, 720)
            self.assertIs(s4, s3)
            self.assertEqual(size4, (640, 360))
            self.assertEqual(s3.subscribers, 2)
        finally:
            hub.unsubscribe(s1)
            hub.unsubscribe(s2)
            if "s3" in locals():
                hub.unsubscribe(s3)
                hub.unsubscribe(s4)
        self.assertEqual(s1.subscribers, 0)
        self.assertEqual(s3.subscribers, 0)
        self.assertTrue(wait_until(lambda: hub.stream_count() == 0))
        self.assertTrue(wait_until(lambda: hub.cached_stream_count() == 0, timeout=4.0))

    def test_auth_can_be_disabled(self):
        settings = WebSettings(
            host="127.0.0.1",
            port=0,
            auth_enabled=False,
            username="",
            password="",
            jpeg_quality=65,
            max_width=640,
            max_pixels=640 * 360,
        ).validate()
        app = WebApplication(self.cfg, settings, ROOT, self.tmp.name, GeoResolver(None))
        server = create_server(app)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        app.start()
        thread.start()
        try:
            port = server.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn(b"Cybermap", resp.read())
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                data = json.loads(resp.read())
                self.assertFalse(data["auth"])
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            app.stop()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
