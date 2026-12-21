"""One unprivileged desktop and encoder per negotiated view, on a private Unix socket."""

import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "link"))
from display import Geometry, REQUEST, SOCKET


def set_mode(view):
    # On a cold boot labwc can appear after the first USB connection.
    size = f"{view.width}x{view.height}"
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        try:
            subprocess.run(["wlr-randr", "--output", "HEADLESS-1", "--custom-mode", size + "@60Hz"],
                           check=True, timeout=2)
            modes = subprocess.check_output(["wlr-randr"], text=True, timeout=2)
            if any(line.strip().startswith(size + " px") and "(current)" in line
                   for line in modes.splitlines()):
                return
        except subprocess.SubprocessError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"compositor failed to set {size}")


@contextmanager
def running(command, *, launcher=False, **options):
    process = subprocess.Popen(command, **options)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if launcher and process.returncode not in (0, -signal.SIGTERM):
            # The launcher owns the browser and AirPlay process groups. After
            # a crash only systemd can reliably clear all remaining children
            # and the private runtime directory before the next connection.
            raise SystemExit("Launcher crashed, resetting the desktop")


def serve(conn):
    # Only numeric fields cross this socket. Never interpret a receiver-supplied
    # filename, shell argument or environment setting.
    conn.settimeout(2)
    request = conn.makefile("rb")
    with request:
        *fields, rgb = REQUEST.unpack(request.read(REQUEST.size))
    if rgb not in (0, 1):
        raise ValueError("invalid capture format")
    view = Geometry(*fields).checked()
    conn.settimeout(None)
    set_mode(view)
    env = dict(os.environ, VIEW_WIDTH=str(view.width), VIEW_HEIGHT=str(view.height), VIEW_FPS=str(view.fps))
    encoder = [str(HERE / "wlcap"), "--frame", f"{view.frame_width}x{view.frame_height}",
               "--offset", f"{view.x},{view.y}", "--max-fps", str(view.fps),
               "--gop", str(view.fps), "--max-qp", "26", "--encode", "-"]
    if rgb:
        encoder.append("--rgb-dmabuf")
    # A failed encoder may leave half a frame on stdout. Only the sender can
    # start another capture, on a fresh socket with a fresh frame parser.
    with running([sys.executable, "-u", str(HERE.parent / "ui/main.py")], env=env, launcher=True) as ui, \
            running(encoder, stdout=conn) as capture:
        while capture.poll() is None and ui.poll() is None:
            if select.select([conn], [], [], 0.25)[0]:
                return  # disconnected or switched to a different view


def main():
    path = Path(SOCKET)
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen(1)
        while True:
            conn, _ = server.accept()
            with conn:
                _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != 0:
                    continue
                try:
                    serve(conn)
                except (OSError, RuntimeError, ValueError, struct.error, subprocess.SubprocessError) as exc:
                    print(f"Capture stopped: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
