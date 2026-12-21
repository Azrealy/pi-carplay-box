"""RTSP messages, reverse events and clock synchronization over the wired link."""

import os
import plistlib
import socket
import struct
import threading
import time

from pairing import ControlCipher, hkdf

PLIST = "application/x-apple-binary-plist"


class ResponseError(Exception):
    pass


class Channel:
    def __init__(self, sock, cipher=None):
        self.sock, self.cipher = sock, cipher
        self.raw = self.plain = b""

    def send(self, message):
        self.sock.sendall(self.cipher.encrypt(message) if self.cipher else message)

    def read(self):
        while True:
            head, sep, body = self.plain.partition(b"\r\n\r\n")
            if len(head) > 16384:
                raise ValueError("oversized RTSP header")
            if sep:
                first, *lines = head.decode("ascii").split("\r\n")
                headers = {k.strip().lower(): v.strip() for k, v in
                           (line.split(":", 1) for line in lines if ":" in line)}
                size = int(headers.get("content-length", "0"))
                if not 0 <= size <= 2**20:
                    raise ValueError("invalid RTSP body size")
                if len(body) >= size:
                    self.plain = body[size:]
                    return first, headers, body[:size]
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("receiver closed channel")
            if self.cipher:
                data, self.raw = self.cipher.decrypt(self.raw + data)
            self.plain += data


class Rtsp(Channel):
    def __init__(self, sock):
        super().__init__(sock)
        self.seq = 0
        self.lock = threading.Lock()
        self.ntp = media_clock()

    def request(self, method, path, body=b"", ctype=None):
        # Feedback and media negotiation share both a stream and its cipher counters.
        with self.lock:
            lines = [f"{method} {path} RTSP/1.0", f"CSeq: {self.seq}", "User-Agent: AirPlay/450.14.1",
                     "X-Apple-HKP: 3", f"Content-Length: {len(body)}"]
            self.seq += 1
            if ctype:
                lines.append(f"Content-Type: {ctype}")
            self.send(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            first, headers, data = self.read()
            status = int(first.split()[1])
            if status != 200:
                raise ResponseError(f"{method} rejected with status {status}")
            return status, headers, data

    def plist(self, method, path, fields):
        body = plistlib.dumps(fields, fmt=plistlib.FMT_BINARY)
        _, _, reply = self.request(method, path, body, PLIST)
        return plistlib.loads(reply) if reply else {}


def events(host, port, shared, on_event, stop):
    # Some receivers advertise their event listener a fraction before it opens.
    for attempt in range(40):
        try:
            sock = socket.create_connection((host, port), timeout=5)
            break
        except ConnectionRefusedError:
            if attempt == 39:
                raise
            time.sleep(0.1)
    cipher = ControlCipher(hkdf(shared, "Events-Salt", "Events-Write-Encryption-Key"),
                           hkdf(shared, "Events-Salt", "Events-Read-Encryption-Key"))
    channel = Channel(sock, cipher)
    with sock:
        sock.settimeout(1)
        while not stop.is_set():
            try:
                first, headers, body = channel.read()
            except TimeoutError:
                continue
            if first.startswith("RTSP/"):
                continue
            seq = int(headers.get("cseq", 0))
            channel.send((f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nServer: AirPlay/860.7.1\r\n"
                          "Content-Length: 0\r\n\r\n").encode())
            if body:
                on_event(plistlib.loads(body))


def media_clock():
    """Anchor NTP once. A Wi-Fi clock correction must not jump a running stream."""
    epoch_ns = 2_208_988_800 * 10**9 + time.time_ns() - time.monotonic_ns()

    def ntp():
        return ((epoch_ns + time.monotonic_ns()) * 2**32 // 10**9) & (2**64 - 1)

    return ntp


def timing(sock, peer, ntp, stop):
    # Both sides ask for time. The receiver can refuse screen SETUP if left waiting.
    sock.connect(peer)
    sock.settimeout(0.5)
    deadline = 0
    while not stop.is_set():
        now = time.monotonic()
        try:
            if now >= deadline:
                sock.send(struct.pack(">BBH20xQ", 0x80, 210, 7, ntp()))
                deadline = now + 0.5
            data = sock.recv(2048)
            if len(data) >= 32 and data[1] == 210:
                sock.send(struct.pack(">BBH4x8sQQ", 0x80, 211, 7, data[24:32], ntp(), ntp()))
        except (TimeoutError, ConnectionRefusedError):
            continue


def stream(rtsp, url, secret, kind, **options):
    connection = int.from_bytes(os.urandom(8), "big") >> 1
    spec = dict(type=kind, streamConnectionID=connection, **options)
    answer = rtsp.plist("SETUP", url, {"streams": [spec]})
    for entry in answer["streams"]:
        if entry["type"] == kind and entry.get("dataPort"):
            return entry, hkdf(secret, f"DataStream-Salt{connection}", "DataStream-Output-Encryption-Key")
    raise ResponseError(f"no port for stream {kind}")
