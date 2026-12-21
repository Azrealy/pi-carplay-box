#!/bin/bash
# A synthetic USB-C tree, a renaming network interface and no real system tools.
set -euo pipefail
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
driver=$root/sys/bus/platform/drivers/dwc2
export bind_file=$driver/bind
ctrl=$driver/fe980000.usb
device=$ctrl/usb3/3-1
export udc=$root/sys/class/udc/fe980000.usb test_net=$device/3-1:1.1/net
export calls=$root/calls overlay_file=$root/overlays
marker=$root/run/pi-carplay-link.host
mkdir -p "$udc" "$test_net/usb0/device" "$device/3-1:1.0/net/other0/device" "$root/bin" "$root/run"
ln -s "$root/cdc_ncm" "$test_net/usb0/device/driver"
ln -s "$root/other" "$device/3-1:1.0/net/other0/device/driver"
echo 3 > "$ctrl/usb3/busnum"
echo 7 > "$device/devnum"
touch "$root/raw-gadget" "$overlay_file"
sed "s@/sys/@$root/sys/@g;s@/run/@$root/run/@g;s@/dev/raw-gadget@$root/raw-gadget@g" \
    link/run.sh > "$root/run.sh"

cat > "$root/bin/stub" <<'STUB'
#!/bin/bash
set -eu
echo "$(basename "$0") $*" >> "$calls"
case "$(basename "$0") $1" in
    'dtoverlay -l') cat "$overlay_file" ;;
    'dtoverlay dwc2') rmdir "$udc"; echo '0:  dwc2  dr_mode=host' > "$overlay_file" ;;
    'dtoverlay -r')
        [[ $remove == yes ]] || exit 1
        : > "$overlay_file"
        mkdir "$udc" ;;
    'udevadm settle') if [[ -d $test_net/usb0 ]]; then mv "$test_net/usb0" "$test_net/car0"; fi ;;
    'sleep 0.1') if [[ ! -e $udc && ! -s $overlay_file && -s $bind_file ]]; then mkdir "$udc"; fi ;;
    'python3 -u') if [[ $2 == gadget.py ]]; then exit "$gadget"; else exit "$host"; fi ;;
esac
STUB
chmod 755 "$root/bin/stub"
for cmd in modprobe python3 ip dtoverlay udevadm sleep; do ln -s stub "$root/bin/$cmd"; done
for cmd in cat grep tail basename readlink mkdir rmdir mv dirname rm; do
    ln -s "$(command -v "$cmd")" "$root/bin/$cmd"
done

run_link() { PATH="$root/bin" /bin/bash "$root/run.sh"; }
export gadget=51 host=0 remove=yes
run_link
grep -Fxq 'python3 -u host.py 3 7 car0' "$calls"
grep -Fxq 'ip link set dev car0 up' "$calls"
if grep -qE 'other0|usb0' "$calls"; then exit 1; fi
[[ -d $udc && ! -e $marker ]]

host=4
run_link && exit 1 || rc=$?
[[ $rc == 4 && -d $udc && ! -e $marker ]]

# A failed removal leaves the same state as a process killed while hosting.
remove=no
run_link && exit 1
[[ -e $marker && ! -e $udc ]]
remove=yes gadget=0
: > "$calls"
run_link
grep -Fxq 'dtoverlay -r dwc2' "$calls"
[[ -d $udc && ! -e $marker ]]

# A kill after unbinding can leave no overlay to remove and no driver bound.
touch "$marker"
mv "$ctrl" "$root/unbound"
rmdir "$udc"
: > "$bind_file"
run_link
[[ -d $udc && ! -e $marker && $(<"$bind_file") == fe980000.usb ]]
mv "$root/unbound" "$ctrl"

# Never remove an overlay created outside this service.
gadget=51
echo '0:  dwc2  dr_mode=peripheral' > "$overlay_file"
: > "$calls"
run_link && exit 1
if grep -q 'dtoverlay -r' "$calls"; then exit 1; fi
[[ -d $udc && ! -e $marker ]]
# A normal unplug exits the service. Its next startup must not get slower.
grep -qx 'RestartSec=3' config/pi-carplay-link.service
if grep -qE '^Restart(Steps|MaxDelaySec)=' config/pi-carplay-link.service; then exit 1; fi
echo "USB role change, interface rename, failed cleanup and recovery passed"
