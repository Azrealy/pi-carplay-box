"""Fixed commands for the two launch modes. No shell or browser control port."""

import os
from pathlib import Path

from catalog import validate_url

RECEIVER = "Pi Box"
H264 = Path(__file__).resolve().parent / "youtube"


def browser(app, profile):
    validate_url(app["url"])
    command = ["chromium", "--ozone-platform=wayland", "--class=pibox-browser",
               "--kiosk", "--no-first-run", "--noerrdialogs", "--no-default-browser-check",
               "--disable-notifications", "--disable-background-mode", "--hide-crash-restore-bubble",
               "--disable-features=Translate,MediaRouter", "--overscroll-history-navigation=0",
               f"--user-data-dir={profile}", f"--disk-cache-dir={profile}/cache",
               "--disk-cache-size=8388608", "--media-cache-size=16777216"]
    if app.get("video") == "software":
        command.append("--disable-accelerated-video-decode")
    elif os.access("/dev/video10", os.R_OK | os.W_OK):
        command += ["--enable-features=AcceleratedVideoDecodeLinuxGL,AcceleratedVideoDecodeLinuxZeroCopyGL",
                    "--ignore-gpu-blocklist"]
        if app.get("video") == "h264":
            command.append(f"--load-extension={H264}")
    if "zoom" in app:
        command.append(f"--force-device-scale-factor={app['zoom']}")
    if app.get("layout") == "tablet":
        # Request the touch layout instead of YouTube TV, which expects a remote.
        command.append("--user-agent=Mozilla/5.0 (Linux; Android 13; Tablet) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")
    return command + [app["url"]]


def mirror(width, height, fps):
    # The receiver exists only until Home. Let UxPlay generate the PIN and
    # a temporary device ID. Don't write client names or passcodes to the journal.
    # Keep software decode for mirroring. Some portrait streams have dimensions
    # rejected by the Pi 4 decoder. Chromium has its own accelerated media path.
    return ["stdbuf", "-oL", "-eL", "uxplay", "-n", RECEIVER, "-nh", "-m", "-pin",
            "-s", f"{width & ~1}x{height & ~1}@{fps}", "-fps", str(fps), "-avdec", "-vs", "waylandsink",
            "-fs", "-as", "alsasink", "-nofreeze"]
