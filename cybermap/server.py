"""Noctalia pixel-stream frame server.

Implements the protocol used by ``ui.pixelStream``:

* socket: ``AF_UNIX`` + ``SOCK_SEQPACKET``, mode ``0600``, same-UID peers only
* Noctalia sends ``(1, 1)`` (HELLO) then ``(2, 0)`` (REQUEST) for each frame
* the server replies once with ``BUFFER = (1, buffer_id, width, height)``
  carrying a sealed memfd via ``SCM_RIGHTS`` and then sends ``FRAME = (2, id)``
  for every frame ready to be read
* a memfd buffer is only written after a REQUEST, never while the previous
  frame is still being displayed

Adapted from the pixel-stream protocol description and official plugin
reference implementations (wallhaven/crop_stream.py).
"""

from __future__ import annotations

import array
import fcntl
import mmap
import os
import socket
import struct
import threading
import time
from pathlib import Path

HELLO = struct.pack("<II", 1, 1)
REQUEST = struct.pack("<II", 2, 0)
FRAME_MSG = struct.pack("<II", 2, 0)
MAX_SIDE = 4096
MAX_PIXELS = 4_194_304


def _recv_packet(client: socket.socket, timeout: float | None = None) -> tuple[tuple[int, int] | None, bool]:
    """Receive one 8-byte protocol packet; returns ((a, b), ok)."""
    if timeout is not None:
        client.settimeout(timeout)
    try:
        data, ancillary, flags, _addr = client.recvmsg(8, socket.CMSG_SPACE(16), socket.MSG_CMSG_CLOEXEC)
    except socket.timeout:
        return None, True
    except OSError:
        return None, False
    for level, kind, value in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            descriptors = array.array("i")
            descriptors.frombytes(value[: len(value) // descriptors.itemsize * descriptors.itemsize])
            for descriptor in descriptors:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
    if len(data) != 8 or ancillary or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        return None, False
    return struct.unpack("<II", data), True


class FrameServer:
    def __init__(self, path: str | os.PathLike[str], width: int, height: int):
        if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE and width * height <= MAX_PIXELS):
            raise ValueError(f"invalid frame size {width}x{height}")
        self.path = Path(path)
        self.width = int(width)
        self.height = int(height)
        self.stopped = threading.Event()
        self.condition = threading.Condition()
        self.latest: bytes | None = None
        self.version = 0
        self.client_count = 0

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            if self.path.exists():
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                try:
                    probe.connect(str(self.path))
                except OSError:
                    self.path.unlink(missing_ok=True)
                else:
                    probe.close()
                    raise RuntimeError(f"socket already in use: {self.path}")
                finally:
                    probe.close()
            self.server.bind(str(self.path))
            os.chmod(self.path, 0o600)
            self.server.listen(4)
            self.server.settimeout(0.25)
        except Exception:
            self.server.close()
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._thread = threading.Thread(target=self._serve, name="cybermap-accept", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------- public API
    @property
    def has_clients(self) -> bool:
        return self.client_count > 0

    def wait_for_client(self, timeout: float) -> bool:
        with self.condition:
            self.condition.wait_for(lambda: self.stopped.is_set() or self.client_count > 0, timeout=timeout)
            return self.client_count > 0 and not self.stopped.is_set()

    def update(self, frame: bytes) -> None:
        with self.condition:
            self.latest = frame
            self.version += 1
            self.condition.notify_all()

    def stop(self) -> None:
        self.stopped.set()
        with self.condition:
            self.condition.notify_all()
        try:
            self.server.close()
        except OSError:
            pass
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    # -------------------------------------------------------------- internals
    def _serve(self) -> None:
        while not self.stopped.is_set():
            try:
                client, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                raw = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                _pid, uid, _gid = struct.unpack("3i", raw)
            except OSError:
                client.close()
                continue
            if uid != os.geteuid():
                client.close()
                continue
            with self.condition:
                self.client_count += 1
                self.condition.notify_all()
            threading.Thread(target=self._handle_client, args=(client,), name="cybermap-client", daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        try:
            with client:
                self._stream(client)
        except (OSError, ValueError):
            pass
        finally:
            with self.condition:
                self.client_count = max(0, self.client_count - 1)
                self.condition.notify_all()

    def _receive(self, client: socket.socket, *, deadline: float | None = None) -> tuple[int, int] | None:
        while not self.stopped.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                return None
            packet, ok = _recv_packet(client, timeout=0.25)
            if not ok:
                return None
            if packet is None:
                continue
            return packet
        return None

    def _stream(self, client: socket.socket) -> None:
        if self._receive(client, deadline=time.monotonic() + 2.0) != (1, 1):
            return
        size = self.width * self.height * 4
        descriptor = os.memfd_create("cybermap-frame", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            os.ftruncate(descriptor, size)
            fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
            with mmap.mmap(descriptor, size, access=mmap.ACCESS_WRITE) as buffer:
                sent = -1
                attached = False
                while not self.stopped.is_set():
                    packet = self._receive(client)
                    if packet != (2, 0):
                        return
                    with self.condition:
                        while not self.stopped.is_set() and (self.latest is None or sent == self.version):
                            self.condition.wait(0.25)
                        if self.stopped.is_set():
                            return
                        frame, sent = self.latest, self.version
                    buffer[:] = frame
                    if not attached:
                        message = struct.pack("<IIII", 1, 0, self.width, self.height)
                        rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [descriptor]))]
                        if client.sendmsg([message], rights) != len(message):
                            return
                        attached = True
                    if client.send(FRAME_MSG) != 8:
                        return
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass
