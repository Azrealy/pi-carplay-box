# Install Pi Box

Use a spare microSD card and keep the car disconnected during installation. This is a first release
for a specific hardware profile. Use the system only while parked. A Pi and a car are optional for
[previewing the launcher](#preview-without-a-car) or [checking app changes](#development-checks).
For an assisted install, start with the [agent checklist](agent-install.md).

## Hardware

- **Raspberry Pi 4 Model B**, with 4 GB RAM and a 32 GB card recommended. The build uses the
  USB-C dual-role controller, the Pi 4 H.264 encoder at `/dev/video11` and the CMA DMA heap.
  It has no Pi 5 or software encoder path.
- **[Raspberry Pi OS Lite](https://www.raspberrypi.com/software/operating-systems/), 64-bit, Debian 13 (Trixie)**.
  The optional USB driver builds against `rpi-v8` kernels 6.12 and 6.18.
  Use a dedicated installation without another desktop or USB gadget service.
- **Wired CarPlay port** and a USB data cable that connects to the Pi's USB-C port.
  Check the [Pi 4 power requirements](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#power-supply)
  first. The Pi needs stable power through the USB role switch. A car port may provide too little
  current or briefly remove power. Use a properly rated power and data arrangement. Avoid improvised
  cables that connect two power sources.
- **Wi-Fi** with internet for YouTube. For mirroring use a trusted network that lets the iPhone
  reach the Pi and discover Bonjour services. Guest network isolation can block discovery.

## Automatic display sizing

The link reads the main screen from the receiver's `/info` reply at every connection. It selects
the active or initial view and its safe rectangle. When no view areas are supplied it uses the full
frame. The desktop uses the visible dimensions. The encoder pads that picture to the full frame
and touch input uses the same horizontal and vertical offsets. No display file needs editing.

For example, a head unit can advertise 1920 × 1080 with 1620 × 1080 visible from x = 150.
A full-screen 800 × 480 receiver uses zero offsets. The sender caps the advertised rate at 30 fps
and defaults to 30 when unspecified. It accepts even frames up to 1920 × 1080 and a usable
rectangle of at least 320 × 240. Invalid initial geometry stops capture. A supported
`updateViewArea` request reopens the desktop at Home, closing any app. An unsupported update
leaves the current view in place. A single touchscreen with HID identifier 0 and coordinates in
the frame is assumed. Other touch formats or receiver handshakes may need work.
The [Pi's codec driver](https://github.com/raspberrypi/linux/blob/rpi-6.12.y/drivers/staging/vc04_services/bcm2835-codec/bcm2835-v4l2-codec.c)
can allocate wider rows than the picture requires. Capture uses the returned row size for
memory access while keeping the negotiated frame dimensions for video and touch.

If a safe rectangle fits both the full frame and the selected view, Pi Box uses frame
coordinates. If the picture and taps are displaced by exactly the view offset, disconnect
the car and run `sudo systemctl edit pi-carplay-link.service`. Add these lines, save and
reboot. This affects only ambiguous rectangles. Remove the setting to restore the default.

```ini
[Service]
Environment=PI_BOX_SAFE_AREA_ORIGIN=view
```

## Prepare the Pi

1. Configure the Pi's user, Wi-Fi, local time zone and remote access in Raspberry Pi Imager.
   Boot it away from the car. Check `uname -r -m` for a 64-bit kernel.
2. Install the packages below from Raspberry Pi OS. Keep the normal KMS graphics overlay enabled.

```sh
sudo apt update
sudo apt install -y git ca-certificates curl build-essential pkg-config \
  libwayland-dev libwayland-bin wayland-protocols iproute2 kmod libusb-1.0-0 \
  python3 python3-cryptography python3-usb python3-evdev \
  python3-gi python3-gi-cairo python3-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1 \
  librsvg2-common fonts-inter fonts-noto-core labwc seatd wlr-randr wtype dbus-x11 \
  chromium avahi-daemon uxplay alsa-utils gstreamer1.0-tools gstreamer1.0-alsa \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav
```

3. Check `/usr/sbin/modinfo raw_gadget` and `ls /dev/raw-gadget`. If neither is present, install
   [matching kernel headers](https://www.raspberrypi.com/documentation/computers/linux_kernel.html#kernel-headers)
   and [DKMS](https://manpages.debian.org/trixie/dkms/dkms.8.en.html) with
   `sudo apt install linux-headers-rpi-v8 dkms`. Kernels outside 6.12 and 6.18 need their
   own working raw-gadget driver.
4. Back up the boot configuration with
   `sudo cp -a /boot/firmware/config.txt "/boot/firmware/config.txt.before-pibox-$(date +%s)"`
   and edit it with `sudoedit /boot/firmware/config.txt`.
   Put this line under the active `[all]` section, once. Resolve any conflicting `dwc2` settings first.

```ini
dtoverlay=dwc2,dr_mode=peripheral
```

5. Run `sudo reboot`. After reconnecting, check the devices and the running kernel.

```sh
uname -r -m
ls -d /sys/class/udc/fe980000.usb /dev/video11 /dev/dma_heap/linux,cma
```

If building the driver, check that `/lib/modules/$(uname -r)/build/Makefile` exists.
The headers must match the running kernel. Reboot after a kernel update before building.

## Install and connect

Open a reviewed checkout or unpack a reviewed source archive. Once the project is published,
you can also use `git clone https://github.com/Azrealy/pi-carplay-box.git`. Run the following
from the project directory as the normal Pi user. Preflight runs offline checks first. Proceed
to installation only after it passes. The installer uses sudo for system changes.

```sh
./install.sh --check
./install.sh
sudo reboot
```

The installer builds the encoder, checks the app list and dependencies, runs offline tests, and
enables two boot services. It uses the kernel's raw-gadget driver when available. Otherwise,
it downloads both [pinned source files](../link/build-module.sh), verifies their SHA-256 hashes,
builds the matching module and registers it with DKMS. Supported kernel updates can then
rebuild the module offline. The services start on the next boot.
Review the commands in [install.sh](../install.sh) before giving them privileges.

Once booted, plug the USB data cable into the car's wired CarPlay port while parked. Select
CarPlay on the head unit if it does not open automatically. Allow time for the first connection.
Test a tap near each edge, open YouTube, check audio at low volume and return Home. Then test
[iPhone Share](../README.md#using-the-screen) and confirm that Stop sharing returns to Home.
Check a fresh connection before relying on the installation.

## What gets installed

| Path or service | Purpose |
| --- | --- |
| `/opt/pi-carplay` | Root-owned runtime files copied from this checkout |
| `pi-carplay-ui.service` | Unprivileged `pi-carplay` user, headless labwc, GTK, selected app, audio mix and H.264 encoder |
| `pi-carplay-link.service` | Root service for USB switching, wired pairing, media and virtual touch |
| `/etc/udev/rules.d/80-pi-carplay.rules` | Keeps NetworkManager off the Pi 4 USB-C link during a session |
| `/run/pi-carplay-ui` | Volatile per-launch browser profiles, Wayland and private capture sockets |
| `/var/lib/pi-carplay/identity.json` | Private device key and remembered receiver keys, generated on the Pi |
| `/var/lib/pi-carplay-ui` | Home directory for the UI service |
| `/run/pi-carplay-link.host` | Temporary record of a USB role change, used to recover after a crash |
| `/usr/src/pi-carplay-raw-gadget-1.0` | Optional verified USB driver sources and DKMS configuration |
| `/lib/modules/<kernel>/updates/dkms` | Optional locally compiled raw-gadget module |

Connect only to trusted head units. The [USB profile](../link/usb_profile.py) builds four
USB 2.0 configurations in memory from interface definitions. The car selects configuration 2
to talk to the Pi over HID. After the USB role switch, the Pi uses the car's network interface.
This profile omits the platform chip ID. Its only device-specific USB string is the serial.
The Pi derives that serial and the session network addresses from its own random installation UUID.
The box never reads a phone dump. A head unit that requires additional capabilities may fail
to switch roles. Check compatibility while parked.

Do not clone the initialized state to other cards.
If you need your phone's ID for independent diagnostics, see the [optional lookup](iphone-id.md).
The first physical connection establishes trust. The link checks the accessory's signatures,
matches the USB and session certificates, and remembers the receiver key. It does not validate
an Apple certification chain. Keep the identity file private. A changed receiver key stops pairing
and deserves investigation. Never post raw session logs, a pairing file or a browser profile in an issue.

The car can temporarily take the screen or sound. If the camera is active at startup,
the box waits for the screen to return. It resends a complete picture on return and
waits for a fresh frame before accepting touches. A permanent takeover cancels the request.

If the encoder stops producing pictures, touch pauses after three seconds. After ten seconds
with the screen back under Pi control, the box retries capture up to twice using I420.
Restarting capture or tapping Home closes the current app and returns to the launcher.
The receiver advertises on the local network only while iPhone Share is open.
Audio goes through the kernel's ALSA loopback.

## Recover after a head-unit reset

If a receiver key changes unexpectedly, disconnect and investigate. Only after confirming
a legitimate replacement or factory reset, disconnect the USB data cable and run the
following on the Pi. This clears **all remembered head units** and keeps the box's own key
and USB identity. Each receiver will need to establish trust again.

```sh
sudo systemctl stop pi-carplay-link.service &&
  sudo /usr/bin/python3 -I /opt/pi-carplay/link/device.py --forget-receivers &&
  sudo systemctl start pi-carplay-link.service
```

Reconnect only to a trusted wired port while parked. If any command failed, inspect the
error locally before starting the link again. Never upload the state file.

## Check video acceleration

Run `python3 tools/check_video.py` on the Pi to check for the decoder and encoder.
The Chromium app requests accelerated decoding when it can access the Pi 4 decoder.
For YouTube, `"video": "h264"` loads a small [content script](../ui/youtube/h264.js)
using [Chromium's extension API](https://developer.chrome.com/docs/extensions/develop/concepts/content-scripts).
On the listed YouTube domains it filters VP9 and AV1 support checks when H.264 is supported.
This can restrict available quality levels. Change the option to `"auto"` for the site's
normal choices, or `"software"` to diagnose decoder issues. Other apps default to `"auto"`.

With the owner's permission, while parked, play an H.264 video. YouTube's **Stats for nerds**
shows `avc1` for H.264. Check the installed service's open device handles at the same time.

```sh
sudo /usr/bin/python3 -I /opt/pi-carplay/tools/check_video.py --active
```

Look for Chromium on `/dev/video10` (decode) and wlcap on `/dev/video11` (encode).
An open handle during playback is evidence of device use. It cannot prove every frame took
the hardware path. The tool prints only device status. If the decoder stays closed, check
the codec, Raspberry Pi OS Chromium build and device permissions. A website can request other
codecs and some Chromium packages disable unpacked extensions. The app still has software
decoding available. iPhone Share uses software decoding for portrait-stream compatibility.
The outgoing screen always needs the Pi's hardware encoder, even if capture falls back to
CPU color conversion.

## Update apps

Review `git diff -- apps.json` and run `make test`. With the box disconnected, apply a list-only
change from the checkout on the Pi. Reboot before connecting again.

```sh
make test &&
  sudo install -o root -g root -m 644 apps.json /opt/pi-carplay/apps.json.new &&
  sudo mv /opt/pi-carplay/apps.json.new /opt/pi-carplay/apps.json &&
  sync
```

For code changes rerun the installer while disconnected, then reboot. Prior installations
are backed up under `/var/backups/pi-carplay-*`. For kernel updates, keep the matching headers
installed. Check `dkms status` if using the optional driver, then check `/usr/sbin/modinfo raw_gadget`
after reboot. Resolve build errors before reconnecting to the car.

To disable the project while disconnected, run
`sudo systemctl disable pi-carplay-link.service pi-carplay-ui.service`, restore the boot overlay
setting you changed, and reboot. If you installed the optional driver, remove just that DKMS
package with `sudo dkms remove -m pi-carplay-raw-gadget -v 1.0 --all`.
Keep the original card available for a complete rollback.

## Diagnostics

```sh
systemctl status pi-carplay-ui pi-carplay-link --no-pager
journalctl -b -u pi-carplay-ui -u pi-carplay-link --no-pager -n 80
```

- **No connection** — Check for `USB peripheral ready` and then `USB network ready`. Check power,
  the data cable, the boot overlay and kernel module. Wireless-only ports cannot switch roles.
- **No picture** — Check for `First video frame sent`, the frame size in the log and access to
  `/dev/video11` and `/dev/dma_heap/linux,cma`. Verify `seatd` is running.
- **Browser closes** — Check `df -h /run` and `free -h`. The private profile uses RAM.
  Chromium requests 8 MiB for disk cache and 16 MiB for media cache. These settings do
  not cap total browser memory. Going Home discards the profile.
- **No touch** — Check `/dev/uinput`, the seatd socket and the receiver's touch coordinate system.
- **No sound** — Check `cat /proc/asound/cards` for Loopback. Sound is requested only when audio plays.
- **No iPhone discovery** — Keep the sharing screen open, check `systemctl status avahi-daemon`,
  and confirm both devices use a network that allows multicast and peer-to-peer traffic.

Never restart the link service, unload a module or rebind the USB controller during a live session.

## Preview without a car

Use a Debian 13 desktop with a display. From a checkout run the following commands.

```sh
sudo apt install make python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1 \
  librsvg2-common fonts-inter fonts-noto-core
make preview
```

For a headless preview install `xvfb xauth` and run
`xvfb-run -a -s '-screen 0 1620x1080x24' python3 ui/main.py --snapshot /tmp/home.png`.
Add `--share` to preview the phone instructions. The preview shows the URL when a web tile is tapped.

## Development checks

`make test` checks the registry, launch arguments, geometry, USB profile and owner utilities with Python 3 and Make.
For the full offline check use the packages above on Debian 13, plus the following test tools.

```sh
sudo apt install xvfb xauth shellcheck python3-pyflakes
make check
```

This builds the encoder, checks padded pixel rows and paused video writes, simulates USB recovery,
runs the link, media, app and virtual-display tests, and stages the
runtime in a temporary directory. It does not load modules, install services or access car hardware.
To inspect the staged tree, run `make build` followed by `./install.sh --stage /tmp/pi-box-stage`
with an empty destination. Use test credentials and synthetic frames only.
