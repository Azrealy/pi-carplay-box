"""Bulk iAP2 on the same physical port after the car switches to device mode."""

import queue
import sys
import threading
import time

import usb.core
import usb.util

import iap2
import session
from device import Identity


def packets(buffer):
    """A single bulk transfer can end partway through an iAP2 packet."""
    while buffer:
        if iap2.DETECT.startswith(buffer) and len(buffer) < len(iap2.DETECT):
            return
        if buffer.startswith(iap2.DETECT):
            size = len(iap2.DETECT)
        elif buffer[:2] == b"\xff\x5a":
            if len(buffer) < 4:
                return
            size = int.from_bytes(buffer[2:4], "big")
            if size < 9:
                del buffer[:2]
                continue
            if len(buffer) < size:
                return
        else:
            next_header = buffer.find(b"\xff", 1)
            del buffer[:next_header if next_header > 0 else len(buffer)]
            continue
        frame = bytes(buffer[:size])
        del buffer[:size]
        yield frame


def endpoints(device):
    for intf in device.get_active_configuration():
        if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) != (0xff, 0xf0, 0):
            continue
        bulk = {usb.util.endpoint_direction(e.bEndpointAddress): e for e in intf
                if usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK}
        usb.util.claim_interface(device, intf.bInterfaceNumber)
        return bulk[usb.util.ENDPOINT_IN], bulk[usb.util.ENDPOINT_OUT]
    raise RuntimeError("no iAP2 bulk interface on the USB-C accessory")


def run(bus, address, interface):
    device = usb.core.find(bus=bus, address=address)
    if device is None:
        raise RuntimeError("USB accessory disconnected")
    rx, tx = endpoints(device)
    incoming = queue.Queue(64)
    stop = threading.Event()
    started = threading.Event()
    me = Identity()

    def send(raw):
        tx.write(raw, timeout=2000)

    def listen():
        # Always keep the IN endpoint serviced while negotiating the session.
        try:
            while not stop.is_set():
                try:
                    incoming.put(bytes(rx.read(65536, timeout=250)))
                except usb.core.USBTimeoutError:
                    continue
        except usb.core.USBError:
            stop.set()

    def start(ip, port, cert):
        def connect():
            try:
                session.run(f"{ip}%{interface}", port, me, cert, stop)
            except Exception as exc:
                print(f"Session stopped: {type(exc).__name__}: {exc}")
            finally:
                stop.set()

        if not started.is_set():
            started.set()
            threading.Thread(target=connect, daemon=True).start()

    phone = iap2.Phone(send, me, start)
    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    begin = time.monotonic()
    detected = False
    buffer = bytearray()
    try:
        while not stop.is_set():
            age = time.monotonic() - begin
            if not started.is_set() and age > 45:
                raise TimeoutError("no wired start session message")
            if not detected and age > 1.5:
                send(iap2.DETECT)
                detected = True
            phone.check_clock()
            try:
                data = incoming.get(timeout=0.5)
            except queue.Empty:
                continue
            buffer.extend(data)
            for frame in packets(buffer):
                detected = True
                phone.feed(frame)
    finally:
        stop.set()
        thread.join(1)
        phone.reset()
        usb.util.dispose_resources(device)


if __name__ == "__main__":
    run(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
