"""Phone-side iAP2. Both the peripheral HID and host bulk transports use this state machine."""

import ipaddress
import os
import struct
import threading
import time
from collections import deque

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from cryptography.hazmat.primitives.serialization.pkcs7 import load_der_pkcs7_certificates

DETECT = bytes.fromhex("ff 55 02 00 ee 10")
SYN, ACK, EAK, RST = 0x80, 0x40, 0x20, 0x10


def cstr(text):
    return text.encode() + b"\0"


def checksum(data):
    return -sum(data) & 255


def packet(control, seq, ack, session=0, payload=b""):
    length = 9 + (len(payload) + 1 if payload else 0)
    head = struct.pack(">HHBBBB", 0xff5a, length, control, seq, ack, session)
    out = head + bytes([checksum(head)])
    if payload:
        out += payload + bytes([checksum(payload)])
    return out


def params(items):
    return b"".join(struct.pack(">HH", 4 + len(data), pid) + data for pid, data in items)


def message(mid, items=()):
    body = params(items)
    return struct.pack(">HHH", 0x4040, 6 + len(body), mid) + body


def parse_params(data):
    result = {}
    while data:
        if len(data) < 4:
            raise ValueError("short iAP2 parameter")
        length, pid = struct.unpack_from(">HH", data)
        if length < 4 or length > len(data):
            raise ValueError("invalid iAP2 parameter length")
        result.setdefault(pid, data[4:length])
        data = data[length:]
    return result


def wired_address(fields):
    """Only the directly attached USB link can be a session destination."""
    raw = parse_params(fields[0])[0].rstrip(b"\0").decode("ascii")
    address = ipaddress.IPv6Address(raw)
    port = int.from_bytes(fields[2], "big")
    if not address.is_link_local or "%" in raw or not 1 <= port <= 65535:
        raise ValueError("expected a USB link-local IPv6 endpoint")
    return str(address), port


def accessory_key(bundle):
    # The cable establishes first contact. Verify possession of the reported key.
    # This does not assert an Apple certificate chain or product certification.
    for cert in load_der_pkcs7_certificates(bundle):
        key = cert.public_key()
        if isinstance(key, (rsa.RSAPublicKey, ec.EllipticCurvePublicKey)):
            return key
    raise ValueError("unsupported accessory certificate")


def verify_accessory(key, challenge, signature):
    if isinstance(key, rsa.RSAPublicKey):
        # The legacy accessory uses a 20-byte digest as its challenge.
        key.verify(signature, challenge, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))
    else:
        if len(signature) == 64:
            signature = utils.encode_dss_signature(int.from_bytes(signature[:32], "big"),
                                                   int.from_bytes(signature[32:], "big"))
        key.verify(signature, challenge, ec.ECDSA(utils.Prehashed(hashes.SHA256())))


class Phone:
    def __init__(self, send, me, on_start=None):
        self.send, self.me, self.on_start = send, me, on_start
        self.lock = threading.RLock()
        self.timer = None
        self.reset()

    def reset(self, why=""):
        with self.lock:
            if self.timer:
                self.timer.cancel()
            self.state = "idle"
            self.seq, self.peer = os.urandom(1)[0], 0
            self.control = self.pending = self.clock_offset = None
            self.queue = deque()
            if why:
                print("iAP2 reset:", why)

    def feed(self, data):
        with self.lock:
            while data:
                data = data.lstrip(b"\0")  # HID reports are zero padded
                if data.startswith(DETECT):
                    self.send(DETECT)
                    data = data[len(DETECT):]
                    continue
                if len(data) < 9 or not data.startswith(b"\xff\x5a"):
                    return
                length = int.from_bytes(data[2:4], "big")
                if length < 9 or length > len(data):
                    return
                frame, data = data[:length], data[length:]
                if not checksum(frame[:9]) and not checksum(frame[9:]):
                    self.receive(frame)

    def receive(self, frame):
        control, seq, ack, channel = frame[4:8]
        payload = frame[9:-1]
        if control & RST:
            self.reset("accessory")
            return
        if control & SYN:
            if len(payload) < 13:
                return
            self.reset()
            self.peer = seq
            self.retry = max(int.from_bytes(payload[4:6], "big") / 1000, 0.2)
            self.attempts = max(payload[8], 1)
            for index in range(10, len(payload) - 2, 3):
                if payload[index + 1] == 0:
                    self.control = payload[index]
            self.state = "syn"
            self.send(packet(SYN | ACK, self.seq, self.peer, 0, payload))
            return
        if control & ACK and ack == self.seq:
            if self.state == "syn" and self.control is not None:
                self.state = "certificate"
                self.enqueue(0xAA00)
            elif self.pending:
                self.timer.cancel()
                self.pending = None
                self.pump()
        if not payload or control & EAK:
            return
        expected = (self.peer + 1) & 255
        if seq == expected:
            self.peer = seq
        self.send(packet(ACK, self.seq, self.peer))
        if seq != expected or channel != self.control:
            return  # ACK a duplicate again, without repeating its side effects
        while len(payload) >= 6 and payload.startswith(b"@@"):
            size, mid = struct.unpack_from(">HH", payload, 2)
            if not 6 <= size <= len(payload):
                return
            self.handle(mid, parse_params(payload[6:size]))
            payload = payload[size:]

    def handle(self, mid, fields):
        if mid == 0xAA01 and self.state == "certificate":
            self.certificate = fields[0]
            self.key = accessory_key(self.certificate)
            self.challenge = os.urandom(20 if isinstance(self.key, rsa.RSAPublicKey) else 32)
            self.state = "challenge"
            self.enqueue(0xAA02, [(0, self.challenge)])
        elif mid == 0xAA03 and self.state == "challenge":
            try:
                verify_accessory(self.key, self.challenge, fields[0])
            except (InvalidSignature, ValueError, KeyError):
                self.state = "failed"
                self.enqueue(0xAA04)
                print("Accessory authentication failed")
                return
            self.enqueue(0xAA05)
            self.state = "identify"
            self.enqueue(0x1D00)
        elif mid == 0x1D01 and self.state == "identify":
            self.enqueue(0x1D02)
            self.state = "identified"
            supported = {n for n, in struct.iter_unpack(">H", fields.get(7, b""))}
            if self.on_start and 16 in fields and 0x4300 in supported:
                self.announce(supported)
        elif mid == 0x4301 and self.state == "available":
            address, port = wired_address(fields)
            self.state = "streaming"
            self.on_start(address, port, self.certificate)

    def announce(self, supported):
        # The receiver associates the following SETUP with these exact identifiers.
        me = self.me
        for mid, value in ((0x4E09, "Pi CarPlay"), (0x4E0A, "en")):
            if mid in supported:
                self.enqueue(mid, [(0, cstr(value))])
        if 0x4E0B in supported:
            self.send_time()
        if 0x4E0C in supported:
            self.enqueue(0x4E0C, [(0, cstr(me.id))])
        if 0x4E0E in supported:
            self.enqueue(0x4E0E, [(0, cstr(me.mac)), (1, cstr(me.usb_id))])
        self.state = "available"
        self.enqueue(0x4300, [(0, params([(0, b"\x01"), (1, cstr(me.usb_id))]))])
        print("Announced wired CarPlay")

    def send_time(self):
        tz = time.localtime().tm_gmtoff // 60
        self.enqueue(0x4E0B, [(0, struct.pack(">Q", int(time.time() - 978307200))),
                              (1, struct.pack(">h", tz)), (2, b"\0")])
        self.clock_offset = time.time() - time.monotonic()

    def check_clock(self):
        # The Pi can boot with yesterday's clock and sync over Wi-Fi after connection.
        with self.lock:
            if self.clock_offset is not None and abs(time.time() - time.monotonic() - self.clock_offset) > 20:
                self.send_time()

    def enqueue(self, mid, items=()):
        self.queue.append(message(mid, items))
        self.pump()

    def pump(self):
        if not self.pending and self.queue:
            self.seq = (self.seq + 1) & 255
            self.pending = self.queue.popleft()
            self.transmit(self.pending, self.attempts)

    def transmit(self, body, retries):
        with self.lock:
            if body is not self.pending:
                return
            self.send(packet(ACK, self.seq, self.peer, self.control, body))
            if retries:
                self.timer = threading.Timer(self.retry, self.transmit, (body, retries - 1))
                self.timer.daemon = True
                self.timer.start()
