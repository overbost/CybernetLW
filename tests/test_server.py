"""Pixel-stream protocol tests against the real FrameServer implementation."""

import array
import fcntl
import mmap
import os
import socket
import stat
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "vendor"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cybermap.server import FrameServer

HELLO = struct.pack("<II", 1, 1)
REQUEST = struct.pack("<II", 2, 0)


def wait_until(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class FrameServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cmsock-")
        self.sock = Path(self.tmp.name) / "stream.sock"
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.stop()
        self.tmp.cleanup()

    def _connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(3.0)
        client.connect(str(self.sock))
        self.assertTrue(wait_until(lambda: self.server.has_clients))
        return client

    def test_invalid_dimensions(self):
        bad = [(0, 10), (4097, 10), (3000, 1500), (2048, 2049)]
        for idx, (w, h) in enumerate(bad):
            with self.assertRaises(ValueError):
                FrameServer(Path(self.tmp.name) / f"bad{idx}.sock", w, h)

    def test_socket_permissions_and_cleanup(self):
        self.server = FrameServer(self.sock, 8, 6)
        self.assertTrue(self.sock.exists())
        mode = stat.S_IMODE(self.sock.stat().st_mode)
        self.assertEqual(mode, 0o600)
        # Second server on the same live socket is refused.
        with self.assertRaises(RuntimeError):
            FrameServer(self.sock, 8, 6)
        self.server.stop()
        self.assertFalse(self.sock.exists())
        self.server = None

    def test_full_stream_exchange(self):
        self.server = FrameServer(self.sock, 8, 6)
        size = 8 * 6 * 4
        client = self._connect()
        try:
            client.send(HELLO)
            frame1 = bytes((i * 7 + 3) % 256 for i in range(size))
            self.server.update(frame1)
            client.send(REQUEST)

            msg, ancillary, _flags, _addr = client.recvmsg(16, socket.CMSG_SPACE(16))
            self.assertEqual(struct.unpack("<IIII", msg), (1, 0, 8, 6))
            fds = []
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    arr = array.array("i")
                    arr.frombytes(value[: len(value) - (len(value) % arr.itemsize)])
                    fds.extend(arr)
            self.assertEqual(len(fds), 1)
            fd = fds[0]
            try:
                seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
                self.assertTrue(seals & fcntl.F_SEAL_SHRINK)
                self.assertTrue(seals & fcntl.F_SEAL_GROW)
                frame_msg = client.recv(16)
                self.assertEqual(frame_msg, struct.pack("<II", 2, 0))
                with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as mm:
                    self.assertEqual(bytes(mm), frame1)

                # Next REQUEST: no second BUFFER message, only FRAME; memfd updated.
                frame2 = bytes((255 - i) % 256 for i in range(size))
                self.server.update(frame2)
                client.send(REQUEST)
                frame_msg = client.recv(16)
                self.assertEqual(frame_msg, struct.pack("<II", 2, 0))
                with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as mm:
                    self.assertEqual(bytes(mm), frame2)
            finally:
                os.close(fd)
        finally:
            client.close()
        self.assertTrue(wait_until(lambda: not self.server.has_clients))

    def test_rejects_bad_hello(self):
        self.server = FrameServer(self.sock, 8, 6)
        client = self._connect()
        try:
            client.send(struct.pack("<II", 9, 9))
            self.assertEqual(client.recv(16), b"")
        finally:
            client.close()
        self.assertTrue(wait_until(lambda: not self.server.has_clients))

    def test_request_waits_for_first_frame(self):
        self.server = FrameServer(self.sock, 4, 4)
        size = 4 * 4 * 4
        client = self._connect()
        try:
            client.send(HELLO)
            client.send(REQUEST)  # requested before any renderer.update()
            time.sleep(0.2)
            frame = bytes(range(size))
            self.server.update(frame)
            msg, ancillary, _flags, _addr = client.recvmsg(16, socket.CMSG_SPACE(16))
            self.assertEqual(struct.unpack("<IIII", msg), (1, 0, 4, 4))
            fd = None
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    arr = array.array("i")
                    arr.frombytes(value[: len(value) - (len(value) % arr.itemsize)])
                    fd = arr[0]
            self.assertIsNotNone(fd)
            try:
                self.assertEqual(client.recv(16), struct.pack("<II", 2, 0))
                with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as mm:
                    self.assertEqual(bytes(mm), frame)
            finally:
                os.close(fd)
        finally:
            client.close()

    def test_wait_for_client(self):
        self.server = FrameServer(self.sock, 4, 4)
        self.assertFalse(self.server.wait_for_client(0.05))
        client = self._connect()
        try:
            self.assertTrue(self.server.wait_for_client(0.5))
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
