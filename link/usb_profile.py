"""Build the USB 2.0 profile for the wired handshake, without importing a phone dump.

The head unit looks for audio and iAP over HID in configuration 2. After the
role switch the Pi becomes the host and discovers the car's own NCM interface.
"""

import struct

HID_CONFIG = 2
HID_INTERFACE = 2
HID_EP_IN = 0x83
# Counts include the link-control byte, but exclude the report ID. Keep the
# report declaration and the actual packet padding in sync.
_SMALL = (5, 9, 13, 17, 25, 49, 95, 193)
HID_INPUT_SIZES = dict(enumerate((*_SMALL, 257, 385, 513, 767), 1))
HID_OUTPUT_SIZES = dict(enumerate((*_SMALL, 255), 13))


def _report():
    # HID 1.11 short items. Use a vendor application collection of byte
    # buffers. A 16-bit report count is needed for the larger reports.
    def item(tag, value, width=None):
        width = width or (1 if value < 256 else 2)
        return bytes([tag | width]) + value.to_bytes(width, "little")

    data = bytearray(item(0x04, 0xff00) + item(0x08, 1) + item(0xa0, 1))
    data += item(0x14, 0) + item(0x24, 255, 2) + item(0x74, 8)  # range and bit width
    for tag, sizes in ((0x80, HID_INPUT_SIZES), (0x90, HID_OUTPUT_SIZES)):
        for report_id, count in sizes.items():
            data += item(0x84, report_id) + item(0x94, count)
            data += item(0x08, 1) + item(tag, 0x102)  # Data, Variable, Buffered Bytes
    data.append(0xc0)  # End Collection
    return bytes(data)


def _record(kind, fmt, *fields):
    body = struct.pack("<" + fmt, *fields)
    return bytes([2 + len(body), kind]) + body


def _interface(number, endpoints, cls, subclass, protocol=0, alt=0):
    return _record(4, "7B", number, alt, endpoints, cls, subclass, protocol, 0)


def _endpoint(address, transfer, packet, interval=0):
    return _record(5, "BBHB", address, transfer, packet, interval)


HID_REPORT = _report()
HID = _record(0x21, "HBBBH", 0x0111, 0, 1, 0x22, len(HID_REPORT))


def _audio(high_speed):
    # USB Audio Class 1.0, stereo PCM. The control and streaming interfaces
    # precede HID so that the car can discover it at interface number 2.
    source = _record(0x24, "BBHBBHBB", 2, 1, 0x0603, 0, 2, 3, 0, 0)
    sink = _record(0x24, "BBHBBB", 3, 2, 0x0101, 0, 1, 0)
    header = _record(0x24, "BHHBB", 1, 0x0100, 9 + len(source + sink), 1, 1)
    control = _interface(0, 0, 1, 1) + header + source + sink
    idle = _interface(1, 0, 1, 2)
    stream = _interface(1, 1, 1, 2, alt=1) + _record(0x24, "BBBH", 1, 2, 1, 1)
    stream += _record(0x24, "6B3s", 2, 1, 2, 2, 16, 1, (44100).to_bytes(3, "little"))
    # One millisecond per packet at either speed, up to 45 stereo samples.
    stream += _record(5, "BBHBBB", 0x81, 0x0d, 45 * 4, 4 if high_speed else 1, 0, 0)
    return control, idle + stream + _record(0x25, "BBBH", 1, 0, 0, 0)


def _configs(high_speed):
    def config(value, *interfaces):
        body = b"".join(interfaces)
        kind = 2 if high_speed else 7  # CONFIGURATION or OTHER_SPEED_CONFIGURATION
        return _record(kind, "H5B", 9 + len(body), len(interfaces), value, value + 3, 0xc0, 250) + body

    def bulk_pair(number):
        packet = 512 if high_speed else 64
        return _endpoint(0x80 | number, 2, packet) + _endpoint(number, 2, packet)

    # These are discovery interfaces. Media travels over the switched link.
    ptp = _interface(0, 3, 6, 1, 1) + bulk_pair(1) + _endpoint(0x82, 3, 16, 7 if high_speed else 8)
    mux = _interface(1, 2, 0xff, 0xfe, 2) + bulk_pair(3)
    network = _interface(2, 0, 0xff, 0xfd, 1)
    network += _interface(2, 2, 0xff, 0xfd, 1, alt=1) + bulk_pair(4)
    iap = _interface(HID_INTERFACE, 1, 3, 0) + HID + _endpoint(HID_EP_IN, 3, 64, 1)
    return (
        config(1, ptp),
        config(HID_CONFIG, *_audio(high_speed), iap),
        config(3, ptp, mux),
        config(4, ptp, mux, network),
    )


CONFIGS = _configs(True)
OTHER_SPEED = _configs(False)
# The USB class and vendor/product codes select the head unit's phone driver.
# USB 2.0 needs no BOS platform capability or chip identifier.
DEVICE = _record(1, "H4BHHH4B", 0x0200, 0, 0, 0, 64, 0x05ac, 0x12a8, 0x1001, 1, 2, 3, len(CONFIGS))
QUALIFIER = _record(6, "H6B", 0x0200, 0, 0, 0, 64, len(OTHER_SPEED), 0)


def descriptor(value, interface, config, serial):
    kind, index = divmod(value, 256)
    if kind == 1 and index == 0:
        return DEVICE
    if kind in (2, 7) and index < len(CONFIGS):
        return (CONFIGS if kind == 2 else OTHER_SPEED)[index]
    if kind == 3:
        if index == 0:
            return _record(3, "H", 0x0409)
        names = ("Apple Inc.", "iPhone", serial, "PTP", "iPod USB Interface",
                 "PTP + Apple Mobile Device", "PTP + Apple Mobile Device + Apple USB Ethernet")
        if index <= len(names):
            data = names[index - 1].encode("utf-16-le")
            return bytes([len(data) + 2, 3]) + data
    if kind == 6 and index == 0:
        return QUALIFIER
    if config == HID_CONFIG and interface == HID_INTERFACE and index == 0:
        return {0x21: HID, 0x22: HID_REPORT}.get(kind)
    return None
