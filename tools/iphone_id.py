"""Optional owner-side ECID lookup for a single USB-connected iPhone. Pi Box never needs this."""

import argparse
import subprocess
import sys


def query(*command):
    # Device tools can include names and identifiers in failure messages too.
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=10)
    except FileNotFoundError:
        raise SystemExit("Install libimobiledevice and try again.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit("USB lookup failed. Check the cable and phone.") from None
    if result.returncode:
        raise SystemExit("USB lookup failed. Unlock your iPhone and check trust on this computer.")
    return result.stdout.strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show", action="store_true", help="owner only, in a private interactive terminal")
    args = parser.parse_args(argv)
    if args.show and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("Refusing to display an identifier through a pipe or redirected terminal.")
    if len(query("idevice_id", "-l").splitlines()) != 1:
        raise SystemExit("Connect exactly one unlocked iPhone by USB.")
    value = query("ideviceinfo", "-s", "-k", "UniqueChipID")
    if not value.isdigit() or len(value) > 20 or not 0 < int(value) < 2**64:
        raise SystemExit("No readable ECID. Check trust and device support. Installation can continue.")
    if args.show:
        if input("This will reveal your permanent iPhone ID. Type SHOW to continue: ") == "SHOW":
            print(f"ECID 0x{int(value):016X}")
            return
    print("iPhone ECID is readable. Value hidden.")


if __name__ == "__main__":
    main()
