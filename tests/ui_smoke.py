"""Run only in a disposable Xvfb display. No browser, AirPlay or car is involved."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import main
from controls import keys


class Preview(unittest.TestCase):
    def test_share_pin_is_transient_and_cannot_cross_launches(self):
        home = main.Home(preview=True)
        self.addCleanup(home.window.destroy)
        child = home.process = unittest.mock.Mock()
        child.stdout = [b'*** CLIENT MUST NOW ENTER PIN = "0123" AS AIRPLAY PASSWORD',
                        b'raop_rtp_mirror starting mirroring', b'enter pin=4567', b'TEARDOWN request']
        shown = []

        def idle(fn, *args):
            if fn == home.show_pin:
                fn(*args)
                shown.append(home.status.get_text())

        with patch("main.GLib.idle_add", side_effect=idle):
            home.watch(child, "iPhone Share", None)
        self.assertEqual(shown, ["AirPlay code   0123", "Waiting for iPhone",
                                 "AirPlay code   4567", "Waiting for iPhone"])
        self.assertIsNone(home.pin_timer)
        home.process = None
        home.show_pin(child, "1234")
        self.assertNotIn("1234", home.status.get_text())

    def test_tap_and_return(self):
        with patch("main.subprocess.Popen") as start:
            home = main.Home(preview=True)
            self.addCleanup(home.window.destroy)
            youtube, share = home.cards.get_children()
            self.assertEqual(home.window.get_size(), (1620, 1080))
            self.assertEqual(youtube.get_name(), "tile-youtube")
            self.assertEqual(share.get_name(), "tile-share")
            youtube.clicked()
            self.assertIn(home.apps[0]["url"], home.notice.get_text())
            share.clicked()
            self.assertEqual(home.stack.get_visible_child_name(), "guide")
            home.home()
            self.assertEqual(home.stack.get_visible_child_name(), "home")
            start.assert_not_called()

    def test_extra_apps_paginate(self):
        apps = [main.load_apps()[0]] + [
            {"id": f"app-{i}", "name": f"App {i}", "url": f"https://example.org/{i}"}
            for i in range(3)]
        with patch("main.load_apps", return_value=apps):
            home = main.Home(preview=True)
        self.addCleanup(home.window.destroy)
        home.turn(-1)
        last, = home.cards.get_children()
        last.clicked()
        self.assertIn("https://example.org/2", home.notice.get_text())
        home.home()
        self.assertEqual(home.counter.get_text(), "1 / 3")
        home.turn(1)
        self.assertEqual([x.get_name() for x in home.cards.get_children()], ["tile-app-0", "tile-app-1"])

    def test_small_wide_and_offset_views_fit(self):
        for w, h in [(320, 240), (640, 480), (800, 480), (1024, 600), (1280, 720), (1620, 640)]:
            with self.subTest(width=w, height=h):
                apps = main.load_apps() + [{"id": "test", "name": "A" * 28,
                                            "url": "https://example.org/", "color": "#eebb55"}]
                with patch("main.load_apps", return_value=apps):
                    home = main.Home(preview=True, width=w, height=h)
                for action in (lambda: home.turn(1), lambda: home.open(home.apps[1])):
                    action()
                    minimum, _ = home.window.get_preferred_size()
                    self.assertLessEqual(minimum.width, w)
                    self.assertLessEqual(minimum.height, h)
                home.window.destroy()

    @patch("controls.subprocess.run")
    def test_minus_is_keyboard_input(self, run):
        keys(text="-")
        self.assertEqual(run.call_args.kwargs["input"], "-")
        self.assertEqual(run.call_args.args[0][-1], "-")

    @patch("main.subprocess.Popen")
    def test_browser_data_lives_in_a_fresh_temporary_profile(self, launch):
        home = main.Home(preview=True)
        self.addCleanup(home.window.destroy)
        home.preview = False
        home.controls = unittest.mock.Mock()
        with tempfile.TemporaryDirectory() as runtime, patch.dict(os.environ, XDG_RUNTIME_DIR=runtime), \
                patch("main.threading.Thread") as watcher:
            child = launch.return_value
            child.stdout = None
            child.wait.return_value = 0
            home.open(home.apps[0])
            env = launch.call_args.kwargs["env"]
            profile = Path(env["HOME"])
            self.assertEqual(profile.parent, Path(runtime))
            self.assertTrue(profile.is_dir())
            self.assertIn(f"--user-data-dir={profile}", launch.call_args.args[0])
            for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
                self.assertEqual(Path(env[key]).parent, profile)
            home.watch(*watcher.call_args.kwargs["args"])
            self.assertFalse(profile.exists())


if __name__ == "__main__":
    unittest.main()
