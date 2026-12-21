"""Exercise both USB transports without a USB controller or a saved identity."""

import queue
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from cryptography.hazmat.primitives.serialization import pkcs7

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "link"))
import device
import gadget
import host
import iap2
import pairing
import usb_profile


def certificate(key):
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Test receiver")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return pkcs7.serialize_certificates([cert], serialization.Encoding.DER)


class Usb(unittest.TestCase):
    def test_forgetting_receivers_preserves_the_box_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            with self.assertRaises(SystemExit):
                device.forget_receivers(path)
            me = device.Identity(path)
            me.peers = {"receiver": "test-key"}
            me.save()
            device.forget_receivers(path)
            after = device.Identity(path)
            self.assertEqual(after.peers, {})
            self.assertEqual((after.serial, after.ltpk), (me.serial, me.ltpk))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_identity_persists_only_in_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            me = device.Identity(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(me.ltpk, device.Identity(path).ltpk)
            self.assertNotEqual(me.serial, device.Identity(Path(tmp) / "other.json").serial)
            self.assertNotEqual(me.mac, me.mac2)
            response = usb_profile.descriptor(0x0303, 0, 0, me.serial)
            self.assertEqual(response[2:].decode("utf-16-le"), device.Identity(path).serial)
            path.write_text("{")
            with self.assertRaises(ValueError):
                device.Identity(path)

    def test_usb_enumeration_to_hid(self):
        g = gadget.Gadget.__new__(gadget.Gadget)
        g.serial, g.config = "test", 0
        g.eps = gadget.endpoints_by_config(usb_profile.CONFIGS)
        g.ep0_in, g.ep0_out, g.stall = Mock(), Mock(return_value=b""), Mock()
        g.fd, g.disable_all, g.link_down, g.enable = -1, Mock(), Mock(), Mock()
        g.control(0x80, 6, 0x0f00, 0, 5)
        g.stall.assert_called_once()
        g.stall.reset_mock()
        g.control(0x80, 6, 0x0100, 0, 18)
        g.ep0_in.assert_called_with(usb_profile.DEVICE, 18)
        for index, cfg in enumerate(usb_profile.CONFIGS):
            for size in (9, len(cfg)):
                g.control(0x80, 6, 0x0200 + index, 0, size)
                g.ep0_in.assert_called_with(cfg, size)
        with patch("gadget.fcntl.ioctl"):
            g.control(0, 9, 2, 0, 0)
        g.enable.assert_any_call(2, 0)
        self.assertEqual(g.eps[2][2, 0][0][2], gadget.HID_EP_IN)
        g.control(0x81, 6, 0x2200, 2, len(usb_profile.HID_REPORT))
        g.ep0_in.assert_called_with(usb_profile.HID_REPORT, len(usb_profile.HID_REPORT))
        g.stall.assert_not_called()

    def test_unsupported_usb_selections_preserve_the_current_link(self):
        g = gadget.Gadget.__new__(gadget.Gadget)
        g.config, g.alts = 2, {1: 0}
        g.eps = gadget.endpoints_by_config(usb_profile.CONFIGS)
        g.stall, g.disable_all = Mock(), Mock()
        g.control(0, 9, len(usb_profile.CONFIGS) + 1, 0, 0)
        g.control(1, 11, 2, 1, 0)
        self.assertEqual(g.stall.call_count, 2)
        g.disable_all.assert_not_called()
        self.assertEqual((g.config, g.alts), (2, {1: 0}))

    def test_role_switch_is_an_explicit_request(self):
        g = gadget.Gadget.__new__(gadget.Gadget)
        g.ep0_out = Mock(return_value=b"")
        with patch("gadget.os._exit") as exit_process:
            g.control(0x40, 0x51, 0, 0, 0)
            exit_process.assert_not_called()
            g.control(0x40, 0x51, 1, 0, 0)
            exit_process.assert_called_once_with(gadget.SWITCH_TO_HOST)

    def test_hid_reports_and_padding(self):
        g = gadget.Gadget.__new__(gadget.Gadget)
        g.hid_rx, g.hid_tx, g.phone = b"", queue.Queue(), Mock()
        data = bytes(range(256)) * 5
        g.hid_send(data)
        while not g.hid_tx.empty():
            report = g.hid_tx.get_nowait()
            self.assertEqual(len(report), 1 + gadget.HID_INPUT_SIZES[report[0]])
            g.hid_receive(report)
        g.phone.feed.assert_called_once()
        received, = g.phone.feed.call_args.args
        self.assertEqual(received[:len(data)], data)
        self.assertFalse(any(received[len(data):]))

    def test_usb_bulk_read_boundaries(self):
        frame = iap2.packet(iap2.ACK, 7, 8, 1, b"some data")
        stream = b"junk" + iap2.DETECT + frame + frame
        for step in (1, 2, 8, len(stream)):
            pending, found = bytearray(), []
            for pos in range(0, len(stream), step):
                pending.extend(stream[pos:pos + step])
                found.extend(host.packets(pending))
            self.assertEqual(found, [iap2.DETECT, frame, frame])
            self.assertFalse(pending)


class Negotiation(unittest.TestCase):
    def setUp(self):
        self.sent, self.start = [], Mock()
        self.phone = iap2.Phone(self.sent.append, Mock(usb_id="test"), self.start)
        self.addCleanup(self.phone.reset)
        options = struct.pack(">BBHHHBB3B", 1, 1, 2048, 5000, 80, 3, 1, 5, 0, 1)
        self.phone.feed(iap2.DETECT + iap2.packet(iap2.SYN, 254, 0, payload=options))
        self.assertEqual(self.sent[0], iap2.DETECT)
        self.assertEqual(self.sent[1][4], iap2.SYN | iap2.ACK)
        self.ack()

    def ack(self):
        self.phone.feed(iap2.packet(iap2.ACK, self.phone.peer, self.phone.seq))

    def incoming(self, mid, fields):
        frame = iap2.packet(iap2.ACK, (self.phone.peer + 1) % 256, self.phone.seq, 5,
                            iap2.message(mid, fields))
        self.phone.feed(frame)
        return frame

    def test_usb_to_session(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = certificate(key)
        self.incoming(0xAA01, [(0, cert)])
        signed = key.sign(self.phone.challenge, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))
        self.incoming(0xAA03, [(0, signed)])
        self.ack()
        self.incoming(0x1D01, [(16, b""), (7, b"\x43\x00")])
        self.ack()
        self.assertEqual(self.sent[-1][13:15], b"\x43\x00")
        frame = self.incoming(0x4301, [(0, iap2.params([(0, b"fe80::1\0")])), (2, b"\x1b\x58")])
        self.phone.feed(frame)  # lost ACK must not start a second session
        self.start.assert_called_once_with("fe80::1", 7000, cert)

    def test_bad_signature_blocks_session(self):
        key = ec.generate_private_key(ec.SECP256R1())
        self.incoming(0xAA01, [(0, certificate(key))])
        self.incoming(0xAA03, [(0, bytes(64))])
        self.incoming(0x4301, [])
        self.assertEqual(self.phone.state, "failed")
        self.start.assert_not_called()

    def test_accessory_ec_signature(self):
        key = ec.generate_private_key(ec.SECP256R1())
        challenge = bytes(range(32))
        sig = key.sign(challenge, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        iap2.verify_accessory(key.public_key(), challenge, sig)
        raw = b"".join(x.to_bytes(32, "big") for x in utils.decode_dss_signature(sig))
        iap2.verify_accessory(key.public_key(), challenge, raw)
        with self.assertRaises(InvalidSignature):
            iap2.verify_accessory(key.public_key(), bytes(32), raw)

    def test_rejects_invalid_link_address_or_port(self):
        for address, port in [(b"::1", 7000), (b"fe80::1%wlan0", 7000), (b"fe80::1", 0)]:
            with self.assertRaises(ValueError):
                iap2.wired_address({0: iap2.params([(0, address)]), 2: port.to_bytes(2, "big")})

    def test_checksum_and_length_checks(self):
        bad = iap2.packet(iap2.ACK, 255, self.phone.seq, 5, iap2.message(0xAA01))
        self.phone.feed(bad[:-1] + bytes([bad[-1] ^ 1]))
        self.assertEqual(self.phone.peer, 254)
        with self.assertRaises(ValueError):
            iap2.parse_params(b"\0\0\0\0")

    def test_changed_receiver_is_not_silently_trusted(self):
        me = Mock(peers={"test": "old"})
        with patch("pairing.pair_setup", return_value=(b"test", b"other")), self.assertRaises(pairing.PairingError):
            pairing.authenticate(Mock(), me, b"")
        me.save.assert_not_called()
