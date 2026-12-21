"""Validate the USB handshake profile without a phone, raw-gadget or Linux."""

import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "link"))
import usb_profile as usb


class Profile(unittest.TestCase):
    def setUp(self):
        self.serial = uuid.uuid4().hex[:24].upper()

    def get(self, kind, index=0, interface=0, config=0):
        return usb.descriptor(kind << 8 | index, interface, config, self.serial)

    def test_only_the_generated_serial_identifies_the_box(self):
        device = self.get(1)
        self.assertEqual((device[0], device[1]), (len(device), 1))
        self.assertEqual(int.from_bytes(device[2:4], "little"), 0x0200)
        self.assertIsNone(self.get(0x0f))  # No BOS or platform chip identifier.
        self.assertIsNone(self.get(1, 1))
        self.assertEqual(self.get(3)[2:], (0x0409).to_bytes(2, "little"))
        other = uuid.uuid4().hex[:24].upper()
        changed = []
        for index in range(1, 256):
            string = self.get(3, index)
            if string is not None:
                self.assertEqual((string[0], string[1]), (len(string), 3))
                if string != usb.descriptor(0x0300 | index, 0, 0, other):
                    changed.append(index)
        self.assertEqual(changed, [device[16]])
        self.assertEqual(self.get(3, device[16])[2:].decode("utf-16-le"), self.serial)

    def test_configuration_lengths_and_endpoints_at_both_speeds(self):
        for kind, count, packet in ((2, self.get(1)[17], 512), (7, self.get(6)[8], 64)):
            self.assertEqual(count, 4)
            self.assertIsNone(self.get(kind, count))
            for index in range(count):
                cfg = self.get(kind, index)
                self.assertEqual((cfg[0], cfg[1], cfg[5]), (9, kind, index + 1))
                self.assertEqual(int.from_bytes(cfg[2:4], "little"), len(cfg))
                self.assertTrue(self.get(3, cfg[6]))
                offset, expected, interfaces = cfg[0], 0, set()
                while offset < len(cfg):
                    size = cfg[offset]
                    self.assertGreaterEqual(size, 2)
                    record = cfg[offset:offset + size]
                    self.assertEqual(len(record), size)
                    if record[1] == 4:
                        self.assertEqual(expected, 0)
                        interfaces.add((record[2], record[3]))
                        expected = record[4]
                    if record[1] == 5:
                        expected -= 1
                        if record[3] == 2:
                            self.assertEqual(int.from_bytes(record[4:6], "little"), packet)
                    offset += size
                self.assertEqual(expected, 0)
                self.assertEqual({i for i, alt in interfaces if alt == 0}, set(range(cfg[4])))

    def test_hid_is_bound_to_the_selected_interface(self):
        for kind in (0x21, 0x22):
            self.assertIsNone(self.get(kind, interface=2, config=0))
            self.assertIsNone(self.get(kind, interface=1, config=2))
            self.assertIsNone(self.get(kind, interface=2, config=3))
        hid = self.get(0x21, interface=2, config=2)
        report = self.get(0x22, interface=2, config=2)
        self.assertIn(hid, self.get(2, 1))
        self.assertEqual(int.from_bytes(hid[7:9], "little"), len(report))
        # Read the HID short items as a host would. Verify the advertised sizes
        # independently of the code used to serialize them.
        tables = {0x80: {}, 0x90: {}}
        offset, fields = 0, {}
        while offset < len(report):
            tag = report[offset] & 0xfc
            width = (0, 1, 2, 4)[report[offset] & 3]
            offset += 1
            fields[tag] = int.from_bytes(report[offset:offset + width], "little")
            offset += width
            if tag in tables:
                self.assertEqual(fields[0x74], 8)
                self.assertNotIn(fields[0x84], tables[tag])
                tables[tag][fields[0x84]] = fields[0x94]
        self.assertEqual(offset, len(report))
        self.assertEqual(tables[0x80], usb.HID_INPUT_SIZES)
        self.assertEqual(tables[0x90], usb.HID_OUTPUT_SIZES)
