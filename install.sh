#!/bin/bash
# Run on a dedicated Pi 4 with the car disconnected. Nothing is started or
# restarted here. Review the staged files and reboot to activate the services.
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$PATH:/usr/sbin:/sbin"

stage() {
    local root=$1 app="$1/opt/pi-carplay"
    [[ $root == /* ]] || { echo "Use an absolute staging directory" >&2; exit 1; }
    mkdir -p "$root"
    [[ -d $root && -z $(find "$root" -mindepth 1 -maxdepth 1 -print -quit) ]] || {
        echo "Use an empty staging directory" >&2; exit 1; }
    python3 ui/catalog.py
    install -d "$app"/{desktop/labwc,link,ui/art,ui/youtube,config,tools} "$root/etc/"{systemd/system,udev/rules.d}
    install -m 644 apps.json LICENSE "$app/"
    install -m 644 ui/*.py ui/style.css "$app/ui/"
    install -m 644 ui/art/*.svg "$app/ui/art/"
    install -m 644 ui/youtube/{manifest.json,h264.js} "$app/ui/youtube/"
    install -m 644 tools/check_video.py "$app/tools/"
    install -m 644 link/*.py "$app/link/"
    install -m 755 link/run.sh "$app/link/"
    install -m 755 desktop/run.sh desktop/wlcap "$app/desktop/"
    install -m 644 desktop/serve.py "$app/desktop/"
    install -m 644 desktop/labwc/rc.xml "$app/desktop/labwc/"
    install -m 644 config/alsa.conf "$app/config/"
    install -m 644 config/*.service "$root/etc/systemd/system/"
    install -m 644 config/80-pi-carplay.rules "$root/etc/udev/rules.d/"
}

if [[ ${1:-} == --stage && $# == 2 ]]; then
    stage "$2"
    exit 0
fi

if [[ $# != 0 && ( $# != 1 || ${1:-} != --check ) ]]; then
    echo "Usage: ./install.sh [--check | --stage /absolute/directory]"
    exit 2
fi
if [[ $(uname -s) != Linux || $(uname -m) != aarch64 || ! -r /proc/device-tree/model ]] ||
   ! grep -aq 'Raspberry Pi 4 Model B' /proc/device-tree/model; then
    echo "This installer targets a Raspberry Pi 4 Model B with 64-bit Raspberry Pi OS." >&2
    exit 1
fi
if (( EUID == 0 )); then
    echo "Run as a regular user. The installer uses sudo for system files only." >&2
    exit 1
fi
[[ -d /sys/class/udc/fe980000.usb ]] || {
    echo "Enable dtoverlay=dwc2,dr_mode=peripheral and reboot first. See docs/setup.md." >&2; exit 1; }
if [[ $(cat /sys/class/udc/fe980000.usb/state) != "not attached" ]]; then
    echo "Disconnect the USB data cable from the car before installing." >&2
    exit 1
fi
if [[ -n $(cat /sys/class/udc/fe980000.usb/function 2>/dev/null) ]] &&
   ! systemctl is-active --quiet pi-carplay-link.service; then
    echo "Another gadget is using the USB-C controller. Use a separate SD card." >&2
    exit 1
fi
if [[ -e /opt/pi-carplay && ! -f /opt/pi-carplay/.installed ]]; then
    echo "Existing /opt/pi-carplay is not owned by this installer." >&2
    exit 1
fi
for tool in dtoverlay udevadm ip modinfo dbus-run-session labwc wlr-randr wtype chromium uxplay arecord \
        gst-inspect-1.0 seatd wayland-scanner pkg-config gcc make; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See docs/setup.md." >&2; exit 1; }
done
pkg-config --exists wayland-client || { echo "Missing libwayland-dev." >&2; exit 1; }
if [[ ! -c /dev/video11 || ! -c /dev/dma_heap/linux,cma ]] ||
   ! grep -qx bcm2835-codec-encode /sys/class/video4linux/video11/name; then
    echo "The Pi 4 H.264 encoder and CMA heap are required. See docs/setup.md." >&2
    exit 1
fi
python3 tools/check_video.py || echo "Hardware decoding unavailable. Chromium can fall back to software."
for plugin in waylandsink alsasink avdec_h264 h264parse avdec_aac; do
    gst-inspect-1.0 --exists "$plugin" || { echo "Missing GStreamer plugin $plugin." >&2; exit 1; }
done
python3 - <<'PY'
import gi
import cairo
from usb.backend import libusb1

gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
if libusb1.get_backend() is None:
    raise SystemExit("Missing libusb-1.0-0")
PY
python3 ui/catalog.py
python3 -B -m unittest discover -s tests -b
need_module=0
if ! modinfo raw_gadget >/dev/null 2>&1 && [[ ! -e /dev/raw-gadget ]]; then
    kernel=$(uname -r)
    if [[ ! $kernel =~ ^6\.(12|18)\. || ! -f /lib/modules/$kernel/build/Makefile ]]; then
        echo "Install raw_gadget or use Linux 6.12 or 6.18 with matching kernel headers." >&2
        exit 1
    fi
    command -v dkms >/dev/null || { echo "Install dkms for the optional driver. See docs/setup.md." >&2; exit 1; }
    command -v curl >/dev/null || { echo "Missing curl for the driver build." >&2; exit 1; }
    echo "Installation will build the pinned raw-gadget driver and register it with DKMS."
    need_module=1
fi
if [[ ${1:-} == --check ]]; then
    echo "Preflight passed. No services were installed or started."
    exit 0
fi
desktop/build-wlcap.sh
if (( need_module )); then link/build-module.sh; fi
stage_dir=$(mktemp -d)
trap 'rm -rf -- "$stage_dir"' EXIT
stage "$stage_dir"
touch "$stage_dir/opt/pi-carplay/.installed"

if ! id pi-carplay >/dev/null 2>&1; then
    sudo useradd --system --home-dir /var/lib/pi-carplay-ui --no-create-home \
        --user-group --shell /usr/sbin/nologin pi-carplay
elif [[ $(getent passwd pi-carplay | cut -d: -f6) != /var/lib/pi-carplay-ui ]]; then
    echo "The existing pi-carplay account has a different home. Stopping." >&2
    exit 1
fi

backup="/var/backups/pi-carplay-$(date +%Y%m%d-%H%M%S)"
for item in /opt/pi-carplay /etc/systemd/system/pi-carplay-{ui,link}.service /etc/udev/rules.d/80-pi-carplay.rules; do
    if [[ -e $item ]]; then
        sudo mkdir -p "$backup"
        sudo cp -a --parents "$item" "$backup/"
        sync
    fi
done
if (( need_module )); then
    source_dir=/usr/src/pi-carplay-raw-gadget-1.0
    sudo install -d -o root -g root -m 755 "$source_dir"
    sudo install -o root -g root -m 644 build/raw-gadget/{Makefile,gadget-6.12.c,gadget-6.18.c} \
        link/dkms.conf "$source_dir/"
    sudo dkms install -m pi-carplay-raw-gadget -v 1.0 -k "$kernel"
    modinfo -k "$kernel" raw_gadget >/dev/null
    sync
fi
# Files read by the root link service must stay root-owned. Never run from a checkout.
sudo install -d -m 755 /opt/pi-carplay /etc/udev/rules.d
while IFS= read -r -d '' source; do
    target=${source#"$stage_dir"}
    mode=644
    [[ -x $source ]] && mode=755
    sudo install -D -o root -g root -m "$mode" "$source" "$target.new"
    sudo mv -f "$target.new" "$target"
done < <(find "$stage_dir" -type f -print0)
sync
sudo systemctl daemon-reload
sudo systemctl enable pi-carplay-ui.service pi-carplay-link.service
sync
if [[ -d $backup ]]; then echo "Previous install saved under $backup"; fi
echo "Installed. Reboot while disconnected from the car to activate Pi Box."
