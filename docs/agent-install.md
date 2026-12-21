# Install with a coding agent

Give your agent the following task in a reviewed checkout.

> Read AGENTS.md and docs/setup.md. Prepare a dedicated Pi 4 for Pi Box. Check compatibility
> first, show the system changes, and respect the install and reboot permissions I give you.
> Keep all device IDs and credentials private. Leave the car disconnected until I am parked
> and ready for a test. Do not publish anything.

## 1. Establish the target

Work on the owner's dedicated card. Confirm the authorized host from the session. Do not guess
a login, scan for devices or ask for passwords in chat. On a workstation run `make test`.
On the intended Pi check the following locally. Report just model, architecture and OS version.

```sh
tr -d '\0' </proc/device-tree/model
uname -m -r
grep '^PRETTY_NAME=' /etc/os-release
```

Target Raspberry Pi 4 Model B, aarch64, Raspberry Pi OS Lite based on Debian 13. If given
only a workstation, use the [offline checks](setup.md#development-checks) and provide the
reviewed source to the owner. Do not claim a hardware install.

## 2. Prepare while disconnected

- Follow [Prepare the Pi](setup.md#prepare-the-pi). Explain the packages, boot overlay,
  optional driver and services before system changes. Confirm a way to recover the SD card.
- Prefer the kernel's own `raw_gadget`. If absent, check for Linux 6.12 or 6.18, matching
  `rpi-v8` headers and DKMS. Explain that the local build downloads two pinned source files
  and registers the driver for supported kernel upgrades.
- Use the owner's existing network setup. Keep network names and credentials out of this repository.
  Back up the boot file before editing it. Add one active peripheral overlay. If an existing USB
  gadget or conflicting overlay is present, resolve that with the owner before continuing.
- Reboot only when authorized and reconnect to the same Pi. Use a reviewed local checkout
  or archive. Never pipe a network download into a root shell.
- Run the following as the regular Pi user. Preflight checks dependencies, devices, the app
  registry and offline tests. It never installs a service, loads a driver or starts the browser.

```sh
./install.sh --check
```

Resolve reported blockers before installation. A missing decoder is a warning. The encoder
is required. If requested, inspect an unprivileged staging tree with `make build` and
`./install.sh --stage "$(mktemp -d)"`.

## 3. Install and verify

Run `./install.sh` as the regular user when authorized. It uses sudo for system changes.
Record the backup directory if reported. After the approved reboot, check service status locally.

```sh
systemctl is-enabled pi-carplay-ui.service pi-carplay-link.service
systemctl is-active pi-carplay-ui.service pi-carplay-link.service
/usr/sbin/modinfo -F filename raw_gadget
python3 tools/check_video.py
```

The box creates its own private identity on first startup. There is no phone ID configuration.
The desktop can wait with no visible launcher until a head unit requests a screen.
If the optional driver was built, check `dkms status` for the running kernel. A built-in driver
can be checked through `/dev/raw-gadget`. A changed receiver key needs owner investigation.
Never reset trust automatically. See [receiver key recovery](setup.md#recover-after-a-head-unit-reset).

## 4. Parked acceptance test

Only with the owner's approval, connect to the wired CarPlay port. The owner controls sign-in,
trust prompts and video playback. Check the following in order.

- The display log in [diagnostics](setup.md#diagnostics) shows the advertised frame, fps and view.
  Home fits the visible area and taps near all four edges land correctly.
- Open YouTube. Try the keyboard, Back, Hide bar and Show bar. During a compatible video, check
  [hardware acceleration](setup.md#check-video-acceleration) and audio at low volume.
- Return Home. With the phone on the same trusted network, try iPhone Share. Have the owner
  enter the on-screen PIN privately. Confirm that Stop sharing closes the receiver.
- Disconnect and reconnect. Confirm that Home starts correctly again. Report each check as
  passed, failed or untested. If needed, use the [rollback steps](setup.md#update-apps) while disconnected.

Never copy the identity file, phone identifiers, pairing PIN, browser state or raw journals into
a report. A sanitized diagnostic needs only the step, version, geometry and error category.
