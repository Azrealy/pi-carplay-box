"""Report Pi 4 codec availability. Never print process arguments, URLs or file lists."""

import argparse
import os
import sys
from pathlib import Path


def present(node, direction):
    try:
        name = Path("/sys/class/video4linux", node, "name").read_text().strip()
    except OSError:
        return False
    return name == f"bcm2835-codec-{direction}" and Path("/dev", node).is_char_device()


def open_devices(proc=Path("/proc")):
    used = set()
    for process in proc.glob("[0-9]*"):
        try:
            name = (process / "comm").read_text().strip()
            if name not in {"chromium", "chrome", "wlcap"}:
                continue
            if "/pi-carplay-ui.service" not in (process / "cgroup").read_text():
                continue
            expected = "video11" if name == "wlcap" else "video10"
            for fd in (process / "fd").iterdir():
                try:
                    if os.readlink(fd) == f"/dev/{expected}":
                        used.add(expected)
                        break
                except OSError:
                    continue  # The browser can close a descriptor mid-scan.
        except OSError:
            continue
    return used


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--active", action="store_true", help="also check open devices during playback")
    args = parser.parse_args()
    if args.active and os.geteuid() != 0:
        parser.error("Use sudo with the installed copy to inspect service devices.")
    used = open_devices() if args.active else set()
    ok = True
    for node, direction, app in (("video10", "decode", "Chromium"), ("video11", "encode", "wlcap")):
        available = present(node, direction)
        state = "present" if available else "missing"
        if args.active:
            state += f", open by {app}" if node in used else f", no open handle seen for {app}"
        print(f"Pi 4 {direction} (/dev/{node}) {state}")
        ok &= available and (not args.active or node in used)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
