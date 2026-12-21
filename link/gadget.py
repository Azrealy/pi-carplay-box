"""USB peripheral phase on the Pi 4 dual-role USB-C port.

The kernel releases raw-gadget when this process exits. Only then may run.sh
unbind dwc2 and switch to the host side of the wired session.
"""

import errno
import fcntl
import os
import queue
import struct
import threading
import time

from device import Identity
from iap2 import Phone
from usb_profile import CONFIGS, HID_EP_IN, HID_INPUT_SIZES, descriptor

UDC = "fe980000.usb"
SWITCH_TO_HOST = 51
VENDOR_REPLIES = {(0xc0, 0x53): bytes.fromhex("01000000"),
                  (0xc0, 0x45): bytes.fromhex("04040304")}


def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord("U") << 8) | nr


IOC_INIT = _ioc(1, 0, 257)
IOC_RUN = _ioc(0, 1, 0)
IOC_EVENT_FETCH = _ioc(2, 2, 8)
IOC_EP0_WRITE = _ioc(1, 3, 8)
IOC_EP0_READ = _ioc(3, 4, 8)
IOC_EP_ENABLE = _ioc(1, 5, 9)
IOC_EP_DISABLE = _ioc(1, 6, 4)
IOC_EP_WRITE = _ioc(1, 7, 8)
IOC_EP_READ = _ioc(3, 8, 8)
IOC_CONFIGURE = _ioc(0, 9, 0)
IOC_VBUS_DRAW = _ioc(1, 10, 4)
IOC_EP0_STALL = _ioc(0, 12, 0)


def endpoints_by_config(configs):
    """{bConfigurationValue: {(interface, alt): [7-byte endpoint descriptors]}}"""
    out = {}
    for c in configs:
        table, key, o = {}, None, 0
        while o + 2 <= len(c) and c[o]:
            d = c[o:o + c[o]]
            if d[1] == 4:
                key = (d[2], d[3])
                table[key] = []
            elif d[1] == 5 and key is not None:
                table[key].append(bytes(d[:7]))
            o += c[o]
        out[c[5]] = table
    return out


class Gadget:
    def __init__(self, me):
        self.serial = me.serial
        self.eps = endpoints_by_config(CONFIGS)
        self.config, self.alts, self.handles = 0, {}, {}
        self.hid_rx, self.hid_tx = b"", queue.Queue(128)
        self.phone = Phone(self.hid_send, me)
        self.fd = os.open("/dev/raw-gadget", os.O_RDWR)
        udc = UDC.encode()
        fcntl.ioctl(self.fd, IOC_INIT, struct.pack("128s128sB", udc, udc, 3))
        fcntl.ioctl(self.fd, IOC_RUN, 0)
        threading.Thread(target=self.hid_writer, daemon=True).start()
        print("USB peripheral ready")

    # ---- ep0 helpers
    def ep0_in(self, data, wlength):
        data = bytes(data[:wlength])
        flags = 1 if len(data) < wlength and len(data) % 64 == 0 else 0  # zero-length packet ends a short reply
        fcntl.ioctl(self.fd, IOC_EP0_WRITE, struct.pack("<HHI", 0, flags, len(data)) + data)
        return data

    def ep0_out(self, wlength):
        buf = bytearray(struct.pack("<HHI", 0, 0, wlength) + bytes(wlength))
        n = fcntl.ioctl(self.fd, IOC_EP0_READ, buf)
        return bytes(buf[8:8 + max(n, 0)])

    def stall(self):
        fcntl.ioctl(self.fd, IOC_EP0_STALL, 0)

    # ---- endpoints of the selected configuration
    def disable_all(self):
        for handle in self.handles.values():
            try:
                fcntl.ioctl(self.fd, IOC_EP_DISABLE, handle)
            except OSError:
                pass
        self.handles = {}

    def enable(self, intf, alt):
        for d in self.eps.get(self.config, {}).get((intf, alt), []):
            addr = d[2]
            if addr in self.handles:
                continue
            try:
                # bytearray, not bytes: with an immutable argument ioctl() returns the buffer, not the handle
                handle = fcntl.ioctl(self.fd, IOC_EP_ENABLE, bytearray(d + b"\0\0"))
            except OSError as e:
                print("  endpoint 0x%02x (interface %d alt %d): cannot enable here: %s" % (addr, intf, alt, e.strerror))
                continue
            self.handles[addr] = handle
            if not addr & 0x80:
                threading.Thread(target=self.reader, args=(addr, handle, self.config), daemon=True).start()

    def reader(self, addr, handle, config):
        label = "config %d EP 0x%02x OUT" % (config, addr)
        while self.handles.get(addr) == handle:
            buf = bytearray(struct.pack("<HHI", handle, 0, 16384) + bytes(16384))
            try:
                fcntl.ioctl(self.fd, IOC_EP_READ, buf)  # drain unused OUT endpoints
            except OSError as e:
                if e.errno not in (errno.ESHUTDOWN, errno.EINTR, errno.EBUSY, errno.ECONNRESET):
                    print("%s read error: %s" % (label, e.strerror))
                time.sleep(0.2)
                continue

    # ---- iAP over HID
    def hid_receive(self, report):
        """One output report from the car (HID SET_REPORT). Link control byte: bit 0 =
        continues the previous report, bit 1 = more reports follow."""
        if len(report) < 2:
            return
        lcb, body = report[1], bytes(report[2:])
        self.hid_rx = self.hid_rx + body if lcb & 1 else body
        if len(self.hid_rx) > 65536:
            self.hid_rx = b""
            return
        if not lcb & 2:
            data, self.hid_rx = self.hid_rx, b""
            self.phone.feed(data)

    def hid_send(self, raw):
        """Queue one iAP2 packet for the car as input report(s)."""
        # Bound writes to the existing 512-byte payload even on larger report IDs.
        biggest = 512
        chunks = [raw[o:o + biggest] for o in range(0, len(raw), biggest)]
        for n, chunk in enumerate(chunks):
            lcb = (1 if n else 0) | (2 if n < len(chunks) - 1 else 0)
            rid = min(i for i, size in HID_INPUT_SIZES.items() if size - 1 >= len(chunk))
            self.hid_tx.put_nowait(bytes([rid, lcb]) + chunk + bytes(HID_INPUT_SIZES[rid] - 1 - len(chunk)))

    def hid_writer(self):
        while True:
            report = self.hid_tx.get()
            handle = self.handles.get(HID_EP_IN)
            if handle is None:
                print("HID: dropped a %d-byte input report, endpoint 0x%02x is not enabled" % (len(report), HID_EP_IN))
                continue
            try:
                fcntl.ioctl(self.fd, IOC_EP_WRITE, bytearray(struct.pack("<HHI", handle, 0, len(report)) + report))
            except OSError as e:
                print("HID: input report not delivered: %s" % e.strerror)

    def link_down(self, why):
        while not self.hid_tx.empty():
            try:
                self.hid_tx.get_nowait()
            except queue.Empty:
                break
        self.hid_rx = b""
        self.phone.reset(why)

    def control(self, rt, req, val, idx, length):
        if rt & 0x60 == 0:
            if req == 6 and rt & 0x80:
                data = descriptor(val, idx, self.config, self.serial)
                if data is None:
                    self.stall()
                else:
                    self.ep0_in(data, length)
                return
            if req == 9 and not rt & 0x80:
                # A cached configuration from a different USB profile must
                # not tear down a working link or appear to have succeeded.
                if val and val not in self.eps:
                    self.stall()
                    return
                self.disable_all()
                self.link_down("")
                self.config, self.alts = val & 0xff, {}
                if self.config:
                    fcntl.ioctl(self.fd, IOC_VBUS_DRAW, 250)  # 500 mA in 2 mA units
                    fcntl.ioctl(self.fd, IOC_CONFIGURE, 0)
                    for (intf, alt) in self.eps.get(self.config, {}):
                        if alt == 0:
                            self.enable(intf, 0)
                self.ep0_out(0)
                return
            if req == 11 and not rt & 0x80:
                if (idx, val) not in self.eps.get(self.config, {}):
                    self.stall()
                    return
                self.alts[idx] = val
                for (intf, alt), eps in self.eps.get(self.config, {}).items():
                    if intf == idx and alt != val:
                        for d in eps:
                            handle = self.handles.pop(d[2], None)
                            if handle is not None:
                                try:
                                    fcntl.ioctl(self.fd, IOC_EP_DISABLE, handle)
                                except OSError:
                                    pass
                self.enable(idx, val)
                self.ep0_out(0)
                return
            if rt & 0x80:
                data = {0: b"\x01\x00" if rt == 0x80 else b"\x00\x00", 8: bytes([self.config]),
                        10: bytes([self.alts.get(idx, 0)])}.get(req)
                if data is None:
                    self.stall()
                else:
                    self.ep0_in(data, length)
                return
            self.ep0_out(length)
            return

        if rt & 0x80:
            if (rt, req) in VENDOR_REPLIES:
                self.ep0_in(VENDOR_REPLIES[rt, req], length)
            else:
                self.stall()
            return

        data = self.ep0_out(length)
        if (rt, req) == (0x21, 0x09):
            self.hid_receive(data)
        if (rt, req, val) == (0x40, 0x51, 1):
            print("Head unit requested USB role switch", flush=True)
            os._exit(SWITCH_TO_HOST)

    def run(self):
        errors = 0
        while True:
            buf = bytearray(struct.pack("<II", 0, 8) + bytes(8))
            try:
                fcntl.ioctl(self.fd, IOC_EVENT_FETCH, buf)
                errors = 0
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                errors += 1
                if errors >= 20:
                    raise
                time.sleep(0.5)
                continue
            etype = struct.unpack_from("<I", buf)[0]
            if etype != 2:
                if etype in (5, 6):
                    self.disable_all()
                    self.link_down("bus reset" if self.phone.state != "idle" else "")
                    self.config, self.alts = 0, {}
                continue
            try:
                self.control(*struct.unpack_from("<BBHHH", buf, 8))
            except OSError as e:
                print("  -> ep0 response error: %s" % e.strerror)


if __name__ == "__main__":
    Gadget(Identity()).run()
