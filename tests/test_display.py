"""Synthetic /info replies and desktop requests, with no car or Pi required."""

import os
import socket
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "link"), str(ROOT / "desktop")]
import serve
from display import Geometry, REQUEST, main_display, resolve


def area(w, h, x=0, y=0, **extra):
    return dict(widthPixels=w, heightPixels=h, originXPixels=x, originYPixels=y, **extra)


class Display(unittest.TestCase):
    def test_main_view_has_side_padding(self):
        display = area(1920, 1080, type=110, initialViewArea=0, maxFPS=30,
                       viewAreas=[area(1620, 1080, 150)])
        info = {"displays": [area(800, 480, type=111), display]}
        self.assertEqual(resolve(main_display(info)), (1920, 1080, 30, 150, 0, 1620, 1080))

    def test_full_frame_and_rate_limit(self):
        for w, h, fps in [(800, 480, 60), (1024, 600, 24), (1280, 720, 25.0), (1920, 720, 30)]:
            display = main_display({"displays": [area(w, h, maxFPS=fps)]})
            self.assertEqual(resolve(display), (w, h, min(30, fps), 0, 0, w, h))
        self.assertEqual(resolve(area(800, 480)).fps, 30)

    def test_view_selection_and_safe_insets(self):
        view = area(1024, 640, 128, 40, viewAreaIndex=4, safeArea=area(960, 600, 32, 20))
        display = area(1280, 720, viewAreas=[area(1280, 720), view], initialViewArea=4)
        self.assertEqual(resolve(display), (1280, 720, 30, 160, 60, 960, 600))
        view["safeArea"] = area(960, 600, 160, 60)
        self.assertEqual(resolve(display), (1280, 720, 30, 160, 60, 960, 600))
        display["activeViewArea"] = 0
        self.assertEqual(resolve(display).width, 1280)
        self.assertEqual(resolve(display, 4).width, 960)
        self.assertEqual(resolve(area(1280, 720, viewAreas=[view])).width, 960)

    def test_invalid_receiver_data_fails_before_capture(self):
        for displays in [[], None, [{}] * 2, [dict(type=111)], [dict(type=110)] * 2]:
            with self.subTest(displays=displays), self.assertRaises(ValueError):
                main_display({"displays": displays})
        for bad in [area(321, 240), area(2560, 1440), area(800, 480, maxFPS=0),
                    area(800, 480, maxFPS=True), area(800, 480, maxFPS=23.7),
                    area("1280", 720), area(800, 480, viewAreas=[area(800, 480, 1)]),
                    area(800, 480, viewAreas=[area(800, 100)]),
                    area(800, 480, viewAreas=[area(720, 400, -2)]),
                    area(800, 480, initialViewArea=1, viewAreas=[area(800, 480)]),
                    area(800, 480, viewAreas=[area(800, 480), area(640, 480, viewAreaIndex=0)]),
                    area(800, 480, safeArea=area(800, 480, 0, 10))]:
            with self.subTest(display=bad), self.assertRaises(ValueError):
                resolve(bad)

    def test_ambiguous_safe_origin_uses_canvas_unless_configured(self):
        view = area(1000, 680, 40, 20, safeArea=area(800, 480, 64, 32))
        display = area(1280, 720, viewAreas=[view])
        with patch.dict(os.environ, PI_BOX_SAFE_AREA_ORIGIN="canvas"):
            self.assertEqual(resolve(display)[3:], (64, 32, 800, 480))
        with patch.dict(os.environ, PI_BOX_SAFE_AREA_ORIGIN="view"):
            self.assertEqual(resolve(display)[3:], (104, 52, 800, 480))
            view["safeArea"] = area(1000, 680, 40, 20)
            self.assertEqual(resolve(display)[3:], (40, 20, 1000, 680))


class Desktop(unittest.TestCase):
    @patch("serve.time.sleep")
    @patch("serve.subprocess.check_output", return_value="    800x480 px, 60 Hz (current)")
    @patch("serve.subprocess.run", side_effect=[subprocess.TimeoutExpired("wlr-randr", 2), None])
    def test_compositor_can_be_slow_on_boot(self, run, output, sleep):
        serve.set_mode(resolve(area(800, 480)))
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once()

    @patch("serve.subprocess.Popen")
    def test_launcher_crash_requires_service_cleanup(self, start):
        process = start.return_value
        process.poll.return_value = process.returncode = -9
        with self.assertRaises(SystemExit):
            with serve.running(["launcher"], launcher=True):
                pass
        # Normal disconnection and an encoder fallback must leave labwc up.
        with serve.running(["capture"]):
            pass
        process.poll.return_value = process.returncode = 0
        with serve.running(["launcher"], launcher=True):
            pass

    def test_negotiated_view_drives_desktop_and_encoder(self):
        calls = []

        @contextmanager
        def running(command, **kwargs):
            calls.append((command, kwargs))
            yield Mock(poll=Mock(return_value=None))

        view = Geometry(1280, 720, 24, 40, 20, 1200, 680)
        client, server = socket.socketpair()
        with client, server, patch("serve.set_mode") as mode, patch("serve.running", running):
            client.sendall(REQUEST.pack(*view, 1))
            client.shutdown(socket.SHUT_WR)
            serve.serve(server)
            mode.assert_called_once_with(view)
            env = calls[0][1]["env"]
            self.assertEqual((env["VIEW_WIDTH"], env["VIEW_HEIGHT"], env["VIEW_FPS"]),
                             ("1200", "680", "24"))
            self.assertEqual(calls[1][0][1:9], ["--frame", "1280x720", "--offset", "40,20",
                                                "--max-fps", "24", "--gop", "24"])
            self.assertIs(calls[1][1]["stdout"], server)
            self.assertIn("--rgb-dmabuf", calls[1][0])

    def test_bad_request_never_launches_anything(self):
        client, server = socket.socketpair()
        with client, server, patch("serve.set_mode") as mode:
            client.sendall(REQUEST.pack(800, 480, 30, 0, 1, 800, 480, 0))
            with self.assertRaises(ValueError):
                serve.serve(server)
            mode.assert_not_called()
