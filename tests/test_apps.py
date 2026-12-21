"""App-only checks run on any development machine with Python 3."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import catalog
import programs

EXAMPLE = {"id": "example", "name": "Example", "url": "https://example.org/"}


class Apps(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "apps.json"
            path.write_text(json.dumps(data))
            return catalog.load_apps(path)

    def test_installed_registry(self):
        apps = catalog.load_apps()
        self.assertEqual(apps[0]["id"], "youtube")

    def test_codec_preference_stays_on_youtube(self):
        manifest = json.loads((programs.H264 / "manifest.json").read_text())
        self.assertFalse(manifest.get("permissions") or manifest.get("host_permissions"))
        script, = manifest["content_scripts"]
        self.assertEqual(set(script["matches"]), {"https://m.youtube.com/*", "https://www.youtube.com/*",
                                                   "https://youtube.com/*"})
        self.assertEqual((script["world"], script["run_at"]), ("MAIN", "document_start"))
        self.assertTrue(all((programs.H264 / f).is_file() for f in script["js"]))

    def test_new_tile_needs_only_data(self):
        extra, = self.load([EXAMPLE])
        command = programs.browser(extra, "/run/example")
        self.assertEqual(command[0], "chromium")
        self.assertEqual(command[-1], EXAMPLE["url"])
        self.assertIn("--user-data-dir=/run/example", command)
        self.assertFalse(any(x.startswith(("--user-agent", "--no-sandbox", "--remote-debugging"))
                             for x in command))

    @patch.object(os, "access", return_value=True)
    def test_chromium_preferences(self, access):
        entry = dict(EXAMPLE, layout="tablet", color="#ca0de9", zoom=1.25, video="software")
        extra, = self.load([entry])
        command = programs.browser(extra, "/tmp/profile")
        self.assertIn("--force-device-scale-factor=1.25", command)
        self.assertIn("--disable-accelerated-video-decode", command)
        self.assertTrue(any(x.startswith("--user-agent=") for x in command))
        youtube, = self.load([dict(EXAMPLE, url="https://m.youtube.com/", video="h264")])
        command = programs.browser(youtube, "/tmp/profile")
        self.assertTrue(any("AcceleratedVideoDecodeLinuxGL" in x for x in command))
        self.assertIn(f"--load-extension={programs.H264}", command)
        access.return_value = False
        self.assertFalse(any(x.startswith("--load-extension") for x in programs.browser(youtube, "/tmp/profile")))

    def test_invalid_chromium_settings(self):
        for override in [dict(layout="mobile"), dict(zoom="--flag"), dict(zoom=False), dict(zoom=0),
                         dict(zoom=2.01), dict(color="#aaa;"), dict(color="red"), dict(video="h264"),
                         dict(video="invalid"), dict(url="https://m.youtube.com.example.org/", video="h264")]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.load([dict(EXAMPLE, **override)])

    def test_rejects_privileged_fields_and_collisions(self):
        for bad in [None, {}, [], [EXAMPLE, EXAMPLE], [dict(EXAMPLE, id="share")],
                    [dict(EXAMPLE, name="iPhone SHARE")], [dict(EXAMPLE, name=" \n")],
                    [dict(EXAMPLE, id="../foo")], [dict(EXAMPLE, command="echo")],
                    [dict(EXAMPLE, flags=["--kiosk"])], [dict(EXAMPLE, url=None)]]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(bad)

    def test_invalid_destinations(self):
        for url in ("file:///etc/passwd", "--flag", "javascript:alert(0)", "http://example.org",
                    "https://a:b@example.org/", "https://127.0.0.1/", "https://[::1]/", "https://localhost",
                    "https://example.org:8000", "https://example.org\\evil", "https://example.org/\na",
                    "https://.example.org", "https://pi.local/", "https://example.org/ --flag"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                catalog.validate_url(url)

    def test_airplay_requires_a_code(self):
        command = programs.mirror(801, 481, 24)
        self.assertIn("800x480@24", command)
        self.assertIn("-pin", command)
        self.assertIn("-m", command)
        self.assertEqual(command[command.index("-n") + 1], programs.RECEIVER)
