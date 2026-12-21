"""A new installation gets one persistent identity, independent of the owner's phone."""

import json
import os
import tempfile
import uuid
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

STATE = Path("/var/lib/pi-carplay/identity.json")


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


class Identity:
    def __init__(self, path=STATE):
        self.path = Path(path)
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.id = str(uuid.uuid4()).upper()
            self.key = ed25519.Ed25519PrivateKey.generate()
            self.peers = {}
            self.save()
        else:
            # A corrupted file needs explicit recovery. A silent reset would lose the pairing.
            self.id = str(uuid.UUID(saved["id"])).upper()
            self.key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(saved["key"]))
            self.peers = saved["peers"]

        digits = uuid.UUID(self.id).hex.upper()
        self.serial = digits[:24]
        self.usb_id = self.serial[:8] + "-" + self.serial[8:]
        self.mac = ":".join(["02"] + [digits[i:i+2] for i in range(0, 10, 2)])
        self.mac2 = "06" + self.mac[2:]
        self.ltpk = public_bytes(self.key)

    def save(self):
        private = self.key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                         serialization.NoEncryption())
        # The SD card can lose power right after pairing. Never truncate a working identity.
        with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as tmp:
            json.dump({"id": self.id, "key": private.hex(), "peers": self.peers}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, self.path)
        directory = os.open(self.path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def forget_receivers(path):
    # Leave the Pi's identity and private key intact after a head-unit reset.
    if not path.is_file():
        raise SystemExit("No saved identity")
    me = Identity(path)
    me.peers.clear()
    me.save()


if __name__ == "__main__":
    import subprocess
    import sys
    if sys.argv[1:] != ["--forget-receivers"]:
        raise SystemExit("See docs/setup.md for receiver key recovery")
    state = subprocess.check_output(["/usr/bin/systemctl", "show", "-p", "ActiveState",
                                     "--value", "pi-carplay-link.service"], text=True)
    if state.strip() != "inactive":
        raise SystemExit("Disconnect the car and stop the link service first")
    forget_receivers(STATE)
    print("Forgot all receiver keys. Pair again only with trusted head units.")
