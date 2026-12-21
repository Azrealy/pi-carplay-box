#!/bin/bash
# One systemd run = one physical connection. The EXIT trap restores device mode
# before the next run. Rebinding under a running raw-gadget can hang the kernel.
set -euo pipefail
cd "$(dirname "$0")"
controller=fe980000.usb
driver=/sys/bus/platform/drivers/dwc2
udc=/sys/class/udc/$controller
marker=/run/pi-carplay-link.host

# The marker survives a killed service, but not a reboot. Only remove our
# own topmost host overlay. Removing an older one reloads unrelated devices.
restore() {
    local overlays failed=0
    overlays=$(dtoverlay -l) || return 1
    if grep -Eq '^[0-9]+: +dwc2( |$)' <<<"$overlays"; then
        if ! tail -n 1 <<<"$overlays" | grep -Eq '^[0-9]+: +dwc2 +dr_mode=host *$' || [[ -d $udc ]]; then
            echo "Unexpected active USB overlay. Check dtoverlay -l while disconnected." >&2
            return 1
        fi
        if [[ -e $driver/$controller ]]; then echo "$controller" > "$driver/unbind" || return 1; fi
        dtoverlay -r dwc2 || failed=1
    fi
    # Even if removal failed, leave the controller bound for the next attempt.
    if [[ ! -e $driver/$controller ]]; then echo "$controller" > "$driver/bind" || return 1; fi
    for _ in {1..20}; do
        if (( ! failed )) && [[ -d $udc ]]; then rm -f "$marker"; return; fi
        sleep 0.1
    done
    echo "Could not restore peripheral mode. Will retry on the next start." >&2
    return 1
}
if [[ -e $marker ]]; then restore; fi
[[ -d $udc ]] || { echo "Enable dwc2 peripheral mode first" >&2; exit 1; }
[[ -e /dev/raw-gadget ]] || modprobe raw_gadget
modprobe uinput
modprobe cdc_ncm
for _ in {1..30}; do
    [[ -e /dev/raw-gadget ]] && break
    sleep 0.1
done

rc=0
python3 -u gadget.py || rc=$?
[[ $rc == 51 ]] || exit "$rc"

overlays=$(dtoverlay -l)
if grep -Eq '^[0-9]+: +dwc2( |$)' <<<"$overlays"; then
    echo "A runtime dwc2 overlay is already active. Check docs/setup.md." >&2
    exit 1
fi
: > "$marker"
trap restore EXIT
echo "$controller" > "$driver/unbind"
dtoverlay dwc2 dr_mode=host
echo "$controller" > "$driver/bind"

# Scope both libusb and network setup to the USB-C controller. A modem or
# tethered phone on another port can also have a CDC-NCM interface.
shopt -s nullglob
for _ in {1..300}; do
    for root in "$driver/$controller"/usb*; do
        [[ -r $root/busnum ]] || continue
        bus=$(<"$root/busnum")
        dev="$root/$bus-1"
        for net in "$dev"/"$bus"-1:*/net/*; do
            # The kernel's initial usb0 name can change under us on hotplug.
            udevadm settle --timeout=2 || continue
            [[ -r $dev/devnum && -e $net ]] || continue
            name=$(basename "$net")
            [[ $(readlink -f "$net/device/driver") == */cdc_ncm ]] || continue
            echo "USB network ready on $name"
            ip link set dev "$name" up
            ip -6 address replace fe80::cafe:1/64 dev "$name" nodad
            python3 -u host.py "$bus" "$(<"$dev/devnum")" "$name"
            exit 0
        done
    done
    sleep 0.1
done
echo "No USB-C CDC-NCM interface. Check the cable, power and wired CarPlay port." >&2
exit 1
