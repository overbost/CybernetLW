"""Unit tests for ss parsing, socket delta collection and the demo generator."""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.geoip import GeoLocation
from cybermap.network import (
    DemoSource,
    NetworkSource,
    Telemetry,
    TrafficEvent,
    is_public_ip,
    parse_endpoint,
    parse_proc_net_dev,
    parse_ss,
)

SAMPLE_SS = (
    '0      0      192.168.1.104:50204     199.165.136.101:443     users:(("firefox-esr",pid=4242,fd=88))\n'
    "\t cubic wscale:10,10 rto:344 rtt:140.156/9.446 ato:40 mss:1448 pmtu:1500 rcvmss:1448 "
    "cwnd:10 bytes_sent:1048001 bytes_acked:1048002 bytes_received:143865 segs_out:2923\n"
    '0      0      192.168.1.104:48426     3.232.38.117:443   users:(("gk_3_1_80-alpha",pid=883097,fd=7))\n'
    "\t cubic bytes_sent:2551 bytes_received:5817\n"
    '0      0      127.0.0.1:49374         127.0.0.1:42320     users:(("opencode-cli",pid=866211,fd=45))\n'
    "\t cubic bytes_sent:12 bytes_received:34\n"
    "0      0      [2001:db8::1]:5555      [2606:4700:4700::1111]:443\n"
    "\t cubic bytes_sent:99 bytes_received:101\n"
    '0      0      [::ffff:10.0.0.5]:8080   [::ffff:93.184.216.34]:443 users:(("curl",pid=123,fd=3))\n'
    "\t bytes_sent:500 bytes_received:600\n"
)


class ParsingTests(unittest.TestCase):
    def test_parse_endpoint(self):
        self.assertEqual(parse_endpoint("192.168.1.104:50204"), ("192.168.1.104", 50204))
        self.assertEqual(parse_endpoint("[2001:db8::1]:443"), ("2001:db8::1", 443))
        self.assertEqual(parse_endpoint("[fe80::1%eth0]:80"), ("fe80::1", 80))
        self.assertEqual(parse_endpoint("[::ffff:1.2.3.4]:443"), ("1.2.3.4", 443))
        self.assertEqual(parse_endpoint("*:22"), ("", 22))
        self.assertEqual(parse_endpoint("0.0.0.0:22"), ("", 22))
        self.assertEqual(parse_endpoint("garbage"), ("garbage", 0))

    def test_is_public_ip(self):
        for ip in ("1.1.1.1", "199.165.136.101", "2606:4700:4700::1111"):
            self.assertTrue(is_public_ip(ip), ip)
        for ip in (
            "127.0.0.1", "10.0.0.1", "192.168.1.5", "172.16.5.4", "169.254.1.1",
            "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fd00::1", "", "not-an-ip",
        ):
            self.assertFalse(is_public_ip(ip), ip)

    def test_parse_ss(self):
        sockets = parse_ss(SAMPLE_SS)
        self.assertEqual(len(sockets), 5)
        first = sockets[0]
        self.assertEqual(parse_endpoint(first.peer)[0], "199.165.136.101")
        self.assertEqual(first.bytes_sent, 1048001)
        self.assertEqual(first.bytes_received, 143865)
        self.assertEqual(first.pid, 4242)
        self.assertTrue(first.process)
        fourth = sockets[3]
        self.assertEqual(fourth.bytes_sent, 99)
        self.assertEqual(fourth.bytes_received, 101)
        self.assertEqual(fourth.process, "unknown")
        self.assertEqual(sockets[2].bytes_sent, 12)
        # process name resolution returns a non-empty string for known pids or fallback
        self.assertTrue(sockets[1].process)

    def test_parse_ss_with_state_column_and_junk(self):
        text = (
            "State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
            'ESTAB 0 0 10.0.0.2:40000 1.1.1.1:443 users:(("curl",pid=9,fd=4)) '
            "bytes_sent:10 bytes_received:20\n"
            "warning: something odd\n"
        )
        sockets = parse_ss(text)
        self.assertEqual(len(sockets), 1)
        self.assertEqual(sockets[0].bytes_sent, 10)
        self.assertEqual(sockets[0].bytes_received, 20)

    def test_parse_proc_net_dev(self):
        text = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
            "    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0\n"
            "  eth0: 5000 20 0 0 0 0 0 0 7000 30 0 0 0 0 0 0\n"
            " wlan0: 300 3 0 0 0 0 0 0 400 4 0 0 0 0 0 0\n"
        )
        self.assertEqual(parse_proc_net_dev(text), (5300, 7400))


class _FakeResolver:
    available = True

    def __init__(self):
        self.calls = []
        self._cache = {}

    def lookup(self, ip):
        if ip not in self._cache:
            self.calls.append(ip)
            self._cache[ip] = GeoLocation(50.0, 8.0, "Testville", "DE", "Germany")
        return self._cache[ip]


def _ss_line(local, peer, sent, recv, pid=1, proc="curl"):
    return (
        f'0 0 {local} {peer} users:(("{proc}",pid={pid},fd=3))\n'
        f"\t cubic bytes_sent:{sent} bytes_received:{recv}\n"
    )


class NetworkSourceTests(unittest.TestCase):
    def _poll(self, source, text):
        with mock.patch("cybermap.network.run_ss", return_value=text):
            source.poll_once()

    def test_deltas_events_and_totals(self):
        telemetry = Telemetry()
        resolver = _FakeResolver()
        source = NetworkSource(telemetry, resolver, interval=1.0, min_event_bytes=100)
        first = _ss_line("192.168.1.5:40000", "199.165.136.101:443", 10_000, 20_000)
        private = _ss_line("192.168.1.5:40001", "192.168.1.1:445", 5_000, 5_000, pid=990002, proc="smbd")
        self._poll(source, first + private)
        snap = telemetry.snapshot()
        self.assertEqual(telemetry.drain_events(), [])  # baselined on first poll
        self.assertEqual((snap.up_total, snap.down_total), (0, 0))
        self.assertEqual(snap.sockets, 2)
        self.assertEqual(snap.peers, 1)
        self.assertTrue(snap.geo_ok)

        second = _ss_line("192.168.1.5:40000", "199.165.136.101:443", 12_000, 25_000)
        self._poll(source, second + private + _ss_line("192.168.1.5:40002", "1.1.1.1:443", 500, 50, pid=990003, proc="wget"))
        events = telemetry.drain_events()
        directed = sorted((e.direction, e.size, e.ip, e.process) for e in events)
        self.assertEqual(len(events), 3)
        # existing socket: sent +2000, recv +5000; new socket: out 500, in 50 below threshold
        self.assertIn(("out", 2000, "199.165.136.101", events[0].process), directed)
        self.assertIn(("in", 5000, "199.165.136.101", events[0].process), directed)
        self.assertIn(("out", 500, "1.1.1.1", "wget"), directed)
        snap = telemetry.snapshot()
        self.assertEqual(snap.up_total, 2500)
        # totals include the 50-byte inbound delta even though it is below the event threshold
        self.assertEqual(snap.down_total, 5050)
        self.assertEqual(snap.peers, 2)
        self.assertEqual(snap.sockets, 3)
        self.assertGreater(snap.up_bps, 0)
        self.assertGreater(snap.down_bps, 0)
        self.assertEqual(len(resolver.calls), 2)

        # Socket closed and later reappears -> treated as new from zero counters
        self._poll(source, "")
        telemetry.drain_events()
        self._poll(source, _ss_line("192.168.1.5:40000", "199.165.136.101:443", 300, 400))
        events = telemetry.drain_events()
        self.assertEqual(sorted(e.size for e in events), [300, 400])
        # Counter decrease resets baseline without negative deltas
        self._poll(source, _ss_line("192.168.1.5:40000", "199.165.136.101:443", 100, 150))
        self.assertEqual(telemetry.drain_events(), [])
        snap = telemetry.snapshot()
        self.assertEqual((snap.up_total, snap.down_total), (2800, 5450))

    def test_ss_failure_falls_back_to_proc(self):
        telemetry = Telemetry()
        source = NetworkSource(telemetry, _FakeResolver(), interval=1.0)
        with mock.patch("cybermap.network.run_ss", return_value=""), mock.patch(
            "cybermap.network.read_proc_net_dev", side_effect=[(1000, 2000), (1500, 2400)]
        ):
            source.poll_once()
            self.assertEqual(telemetry.snapshot().up_bps, 0.0)
            source.poll_once()
        snap = telemetry.snapshot()
        self.assertGreater(snap.down_bps, 0)
        self.assertGreater(snap.up_bps, 0)
        self.assertEqual(snap.down_total, 500)
        self.assertEqual(snap.up_total, 400)


class DemoTests(unittest.TestCase):
    def test_demo_deterministic(self):
        def run_once():
            telemetry = Telemetry()
            source = DemoSource(telemetry, seed=77, motion="normal")
            source.advance(20.0, now_wall=1_700_000_000.0)
            events = telemetry.drain_events()
            snap = telemetry.snapshot()
            return [(e.ts, e.direction, e.size, e.ip, e.process, e.geo.label if e.geo else "") for e in events], snap

        events_a, snap_a = run_once()
        events_b, snap_b = run_once()
        self.assertEqual(events_a, events_b)
        self.assertEqual(len(events_a), len(events_b))
        self.assertGreater(len(events_a), 8)
        directions = {e[1] for e in events_a}
        self.assertEqual(directions, {"in", "out"})
        self.assertTrue(all(e[5] for e in events_a))
        self.assertTrue(snap_a.demo)
        self.assertTrue(snap_a.geo_ok)
        self.assertGreater(snap_a.down_total, 0)
        self.assertGreater(snap_a.up_total, 0)
        self.assertEqual((snap_a.down_total, snap_a.up_total), (snap_b.down_total, snap_b.up_total))
        self.assertGreater(snap_a.down_bps, 0)
        self.assertGreater(snap_a.peers, 0)

    def test_demo_volume_is_lively(self):
        telemetry = Telemetry()
        source = DemoSource(telemetry, seed=11, motion="normal")
        source.advance(30.0, now_wall=1_700_000_000.0)
        events = telemetry.drain_events()
        # Base chatter (~2.6/s) plus frequent sustained bursts (~5/s overall).
        self.assertGreaterEqual(len(events), 110)
        self.assertGreaterEqual(sum(e.size for e in events), 25_000_000)
        snap = telemetry.snapshot()
        self.assertGreater(snap.down_bps, 500_000)
        self.assertGreater(snap.up_bps, 100_000)
        self.assertGreaterEqual(snap.peers, 6)
        # Hyper mode is denser than calm mode for the same seed.
        def count(motion):
            tel = Telemetry()
            src = DemoSource(tel, seed=11, motion=motion)
            src.advance(30.0, now_wall=1_700_000_000.0)
            return len(tel.drain_events())

        self.assertGreater(count("hyper"), count("calm"))

    def test_fake_ips_are_public(self):
        telemetry = Telemetry()
        source = DemoSource(telemetry, seed=3)
        source.advance(15.0, now_wall=1_700_000_000.0)
        events = telemetry.drain_events()
        self.assertTrue(events)
        self.assertTrue(all(is_public_ip(e.ip) for e in events))


if __name__ == "__main__":
    unittest.main()
