"""Only send the Pi's stereo loopback mix while it has sound."""

import array
import os
import select
import socket
import struct
import subprocess
import time
from contextlib import ExitStack, closing

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from control import ResponseError, stream
from pairing import nonce64

FRAMES = 352  # 16-bit stereo plus headers fits in one UDP datagram
CHUNK = FRAMES * 4
SILENCE = bytes(CHUNK)
CAPTURE = ["arecord", "-q", "-D", "hw:Loopback,1,0", "-f", "S16_LE", "-r", "48000", "-c", "2",
           "-t", "raw", f"--period-size={FRAMES * 4}", f"--buffer-size={FRAMES * 16}"]


def packet(cipher, number, timestamp, pcm):
    samples = array.array("h", pcm)
    samples.byteswap()  # little-endian Pi → network byte order
    header = struct.pack(">BBHII", 0x80, 100 | (0x80 if not number else 0), number & 65535, timestamp, 0)
    nonce = nonce64(number)
    return header + cipher.encrypt(nonce, samples.tobytes(), header[4:]) + nonce[4:]


def pcm_chunks(source, stop):
    # ALSA may be waiting for playback when USB goes away. Keep shutdown
    # independent of the next audio period, even with a partially read chunk.
    pending = bytearray()
    while not stop.is_set():
        if not select.select([source], [], [], 0.25)[0]:
            continue
        data = os.read(source.fileno(), CHUNK - len(pending))
        if not data:
            raise OSError("ALSA loopback stopped")
        pending.extend(data)
        if len(pending) == CHUNK:
            yield bytes(pending)
            pending.clear()


def recordings(stop):
    # A loopback reset can end arecord in the middle of a sample. Drop any
    # partial chunk and let the car use its audio while we reopen the device.
    for attempt in range(3):
        if stop.is_set():
            return
        try:
            with subprocess.Popen(CAPTURE, stdout=subprocess.PIPE) as rec:
                try:
                    yield from pcm_chunks(rec.stdout, stop)
                    return
                finally:
                    rec.terminate()
        except OSError:
            if stop.is_set():
                return
            yield None
            if attempt == 2:
                raise
            if stop.wait(attempt + 1):
                return


class Output:
    def __init__(self, rtsp, url, shared):
        self.ntp = rtsp.ntp
        local, _, _, scope = rtsp.sock.getsockname()
        with ExitStack() as sockets:
            self.ctrl, self.data = [sockets.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_DGRAM))
                                    for _ in range(2)]
            for sock in (self.ctrl, self.data):
                sock.bind((local, 0, 0, scope))
            info, key = stream(rtsp, url, shared, 100, audioType="media", audioFormat=0x8000,
                               controlPort=self.ctrl.getsockname()[1])
            remote = rtsp.sock.getpeername()[0]
            self.dest = (remote, info["dataPort"], 0, scope)
            self.control = (remote, info["controlPort"], 0, scope) if info.get("controlPort") else None
            self.cipher = ChaCha20Poly1305(key)
            self.sent = self.last_sync = 0
            self.sockets = sockets.pop_all()

    def write(self, timestamp, pcm, now):
        if self.control and now - self.last_sync >= 1:
            sync = struct.pack(">BBHIQI", 0x90 if not self.last_sync else 0x80, 212, 4,
                               (timestamp - 150 * 48) & 0xffffffff, self.ntp(), timestamp)
            self.ctrl.sendto(sync, self.control)
            self.last_sync = now
        data = packet(self.cipher, self.sent, timestamp, pcm)
        self.sent += 1
        self.data.sendto(data, self.dest)


def send_audio(rtsp, url, shared, modes, stop):
    output = None
    timestamp = int.from_bytes(os.urandom(3), "big")
    last_sound = retry = 0
    with closing(recordings(stop)) as chunks:
        try:
            for pcm in chunks:
                timestamp = (timestamp + FRAMES) & 0xffffffff
                now = time.monotonic()
                if pcm and pcm != SILENCE and any(abs(v) > 12 for v in memoryview(pcm).cast("h")):
                    last_sound = now
                if output is None:
                    if not pcm or now < retry or now != last_sound or not modes.take_audio():
                        continue
                    try:
                        output = Output(rtsp, url, shared)
                    except ResponseError:
                        modes.release_audio()
                        retry = now + 30
                        continue
                elif pcm is None or now - last_sound > 8 or not modes.has_audio():
                    output.sockets.close()
                    output = None
                    rtsp.plist("TEARDOWN", url, {"streams": [{"type": 100}]})
                    if not modes.has_audio():
                        retry = now + 5
                    # Forget our permanent claim even if the car borrowed audio.
                    modes.release_audio()
                    continue
                output.write(timestamp, pcm, now)
        finally:
            if output:
                output.sockets.close()
            if modes.has_audio() and not stop.is_set():
                modes.release_audio()
