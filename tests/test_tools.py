"""Exercise the owner utilities using generated IDs and synthetic process descriptors."""

import io
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import check_video
import iphone_id


class OwnerTools(unittest.TestCase):
    @patch("iphone_id.subprocess.run")
    def test_lookup_is_masked_and_reads_only_the_chip_id(self, run):
        device = secrets.token_hex(12).encode()
        value = str(secrets.randbits(62) + 1).encode()
        run.side_effect = [Mock(stdout=s, returncode=0) for s in [device, value]]
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            iphone_id.main([])
        self.assertEqual(output.getvalue(), "iPhone ECID is readable. Value hidden.\n")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands, [("idevice_id", "-l"), ("ideviceinfo", "-s", "-k", "UniqueChipID")])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)

    @patch("iphone_id.subprocess.run")
    def test_lookup_rejects_ambiguous_or_invalid_results_without_echoing(self, run):
        for results in [[b""], [b"one\ntwo"], [b"one", b"0"], [b"one", b"private text"],
                        [b"one", b"-1"], [b"one", str(2**64).encode()]]:
            run.side_effect = [Mock(stdout=s, returncode=0) for s in results]
            with self.assertRaises(SystemExit) as error:
                iphone_id.main([])
            self.assertNotIn("private text", str(error.exception))
        run.side_effect = subprocess.TimeoutExpired("ideviceinfo", 10, output=b"private text")
        with self.assertRaises(SystemExit) as error:
            iphone_id.main([])
        self.assertNotIn("private text", str(error.exception))

    @patch("iphone_id.query")
    def test_show_needs_a_private_terminal_and_confirmation(self, query):
        with patch("sys.stdout", new_callable=io.StringIO), self.assertRaises(SystemExit):
            iphone_id.main(["--show"])
        query.assert_not_called()
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout", new_callable=io.StringIO) as out:
            out.isatty = lambda: True
            for answer in ["no", "SHOW"]:
                out.truncate(0)
                out.seek(0)
                value = secrets.randbits(62) + 1
                query.side_effect = [b"one", str(value).encode()]
                with patch("builtins.input", return_value=answer):
                    iphone_id.main(["--show"])
                self.assertEqual(f"0x{value:016X}" in out.getvalue(), answer == "SHOW")

    def test_device_use_is_scoped_to_the_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i, name, node, service in [(1, "chromium", "video10", "other.service"),
                                           (2, "wlcap", "video11", "pi-carplay-ui.service"),
                                           (3, "other", "video10", "pi-carplay-ui.service")]:
                proc = root / str(i)
                (proc / "fd").mkdir(parents=True)
                (proc / "comm").write_text(name)
                (proc / "cgroup").write_text("0::/system.slice/" + service + "\n")
                (proc / "fd/8").symlink_to("/dev/" + node)
            self.assertEqual(check_video.open_devices(root), {"video11"})
            (root / "1/cgroup").write_text("0::/system.slice/pi-carplay-ui.service\n")
            self.assertEqual(check_video.open_devices(root), {"video10", "video11"})
