"""Pi V4L2 buffers → H.264 configuration and length-prefixed frames → car."""

import re
import socket
import struct
import time
from contextlib import closing

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from control import stream
from display import REQUEST, SOCKET
from pairing import nonce64

MAX_BUFFER = 4 * 1024 * 1024
CAPTURE_TIMEOUT = 10
REPLAY_INTERVAL = 3
START = re.compile(b"\x00\x00+\x01")


def buffers(stop, view, path=SOCKET, *, rgb=True):
    """One local stream per view. A read may split or join V4L2 buffers."""
    request = REQUEST.pack(*view.checked(), int(rgb))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.5)
        deadline = time.monotonic() + 6
        while not stop.is_set():
            try:
                conn.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("desktop service unavailable")
                stop.wait(0.2)
        else:
            return
        conn.sendall(request)
        pending = bytearray()
        tick = time.monotonic()
        while not stop.is_set():
            try:
                data = conn.recv(256 * 1024)
            except TimeoutError:
                yield None
                tick = time.monotonic()
                continue
            if not data:
                raise ConnectionError("desktop closed the video stream")
            pending.extend(data)
            while len(pending) >= 4:
                length = struct.unpack_from("<I", pending)[0]
                if not 0 < length <= MAX_BUFFER:
                    raise ValueError("bad encoder buffer length")
                if len(pending) < 4 + length:
                    break
                yield bytes(pending[4:4 + length])
                del pending[:4 + length]
            # A trickle of partial data can keep recv() from ever timing out.
            if pending and time.monotonic() - tick >= 0.5:
                yield None
                tick = time.monotonic()


def header(length, timestamp, opcode=0, width=0, height=0):
    data = bytearray(128)
    struct.pack_into("<IH2xQ", data, 0, length, opcode, timestamp)
    if opcode == 1:
        struct.pack_into("<6f", data, 40, width, height, width, height, width, height)
    return bytes(data)


def config(sps, pps):
    return (b"\x01" + sps[1:4] + b"\xff\xe1" + struct.pack(">H", len(sps)) + sps
            + b"\x01" + struct.pack(">H", len(pps)) + pps)


class Frames:
    """Wait for an IDR after a format change. Preserve one short group for idle screens."""
    def __init__(self):
        self.sps = self.pps = self.sent_config = None
        self.gop = []
        self.size = 0

    def feed(self, buffer):
        slices = []
        idr = picture = False
        for nal in START.split(buffer):
            if not nal:
                continue
            kind = nal[0] & 31
            if kind == 7:
                self.sps = nal
            elif kind == 8:
                self.pps = nal
            elif kind != 9:
                idr |= kind == 5
                picture |= kind in (1, 5)
                slices.append(struct.pack(">I", len(nal)) + nal)
        if not picture or not self.sps or not self.pps:
            return None, None
        if idr:
            self.gop.clear()
            self.size = 0
        elif not self.gop or self.sent_config != (self.sps, self.pps):
            return None, None
        frame = b"".join(slices)
        self.size += len(frame)
        if self.size > 12 * 1024 * 1024 or len(self.gop) >= 120:
            self.gop.clear()
            return None, None
        self.gop.append(frame)
        if self.sent_config != (self.sps, self.pps):
            self.sent_config = (self.sps, self.pps)
            return config(self.sps, self.pps), frame
        return None, frame


def write_screen(sock, data, modes, stop):
    # A receiver may stop reading while its camera owns the screen. Keep the
    # same connection and frame offset until it gives the screen back.
    remaining = memoryview(data)
    progress = time.monotonic()
    while remaining:
        if stop.is_set():
            raise ConnectionError("session stopped")
        try:
            size = sock.send(remaining)
        except TimeoutError:
            now = time.monotonic()
            since = modes.check_screen(now)
            if since is not None and now - max(progress, since) >= 15:
                raise TimeoutError("receiver stopped reading video")
            continue
        if not size:
            raise ConnectionError("receiver closed video")
        remaining = remaining[size:]
        progress = time.monotonic()
        if remaining:
            modes.check_screen(progress)


def capture(modes, stop, view, rgb):
    frames = Frames()
    last_sent = last_frame = time.monotonic()
    with closing(buffers(stop, view, rgb=rgb)) as source:
        for buffer in source:
            if stop.is_set() or view is not modes.layout:
                return
            now = time.monotonic()
            cfg, frame = frames.feed(buffer) if buffer else (None, None)
            # Only new pictures prove the encoder is alive. A camera handoff
            # gives it a full grace period, even if the receiver paused reads.
            since = modes.check_screen(now)
            if frame:
                last_frame = now
            elif since is not None and now - max(since, last_frame) >= CAPTURE_TIMEOUT:
                raise TimeoutError("no fresh picture from wlcap")
            # The receiver may have discarded references while the camera was
            # up. Replay from an IDR through the latest picture, even at rest.
            if frames.gop and since is not None and modes.refresh.is_set():
                modes.refresh.clear()
                cfg, batch = config(*frames.sent_config), frames.gop
            elif frame:
                batch = (frame,)
            elif now - last_sent >= REPLAY_INTERVAL and frames.gop:
                batch = frames.gop  # keep the receiver alive on a still screen
            else:
                continue
            for picture in batch:
                if stop.is_set() or view is not modes.layout:
                    return
                yield cfg, picture
                cfg = None
            # The generator resumes only after send_screen wrote the whole batch.
            if frame:
                modes.picture_sent(view, now)
            last_sent = time.monotonic()


def pictures(modes, stop):
    # A new local stream discards any partial length, payload and old codec
    # references. Leave the TCP transport and its counters intact.
    failures = 0
    while not stop.is_set():
        try:
            yield from capture(modes, stop, modes.layout, rgb=failures == 0)
        except (ConnectionError, TimeoutError):
            modes.pause_touch()
            if failures >= 2:
                raise
            failures += 1
            if stop.wait(0.2):
                return
            print("Restarting capture with I420 input")


def send_screen(rtsp, url, host, shared, display, modes, stop):
    width, height = modes.layout.frame_width, modes.layout.frame_height
    options = {"uuid": display["uuid"]} if display.get("uuid") else {}
    info, key = stream(rtsp, url, shared, 110, **options)
    cipher = ChaCha20Poly1305(key)
    # The receiver connection and its counter span view changes.
    count = 0
    with socket.create_connection((host, info["dataPort"]), timeout=10) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        sock.settimeout(0.5)
        for cfg, frame in pictures(modes, stop):
            if cfg:
                write_screen(sock, header(len(cfg), rtsp.ntp(), 1, width, height) + cfg, modes, stop)
            prefix = header(len(frame) + 16, rtsp.ntp())
            write_screen(sock, prefix + cipher.encrypt(nonce64(count), frame, prefix), modes, stop)
            count += 1
            if count == 1:
                print("First video frame sent")
