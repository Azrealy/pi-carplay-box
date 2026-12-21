#!/bin/bash
# Build only when the kernel lacks raw_gadget. Keep the upstream GPL driver
# outside the application tree and check the pinned source before compiling.
set -euo pipefail
cd "$(dirname "$0")/.."
kernel=${1:-$(uname -r)}
headers="/lib/modules/$kernel/build"
[[ -e $headers/Makefile ]] || { echo "Missing headers for $kernel" >&2; exit 1; }
case "$kernel" in
    6.12.*|6.18.*) ;;
    *) echo "The driver fallback supports Linux 6.12 and 6.18. See docs/setup.md." >&2; exit 1 ;;
esac
dir="$PWD/build/raw-gadget"
mkdir -p "$dir"
fetch_source() {
    local file="$dir/gadget-$1.c" rev=$2 digest=$3
    if [[ ! -f $file ]]; then
        curl --proto '=https' --fail --location --silent --show-error --max-time 60 \
            "https://raw.githubusercontent.com/raspberrypi/linux/$rev/drivers/usb/gadget/legacy/raw_gadget.c" \
            -o "$file.new"
        echo "$digest  $file.new" | sha256sum --check
        mv "$file.new" "$file"
    fi
    echo "$digest  $file" | sha256sum --check
}
# DKMS must be able to rebuild during a kernel upgrade without network access.
fetch_source 6.12 ef065c4d4a2d84a010dd21f1e13a3a0b4a099840 \
    b8dd9b236a34750ba2db28f9ab275101b9edc0deb8e40b2800404b68e78a3ab1
fetch_source 6.18 0ee8ea6879f3fb11df93ec906ccc37a7ef93fc1f \
    8fe1f539ddf6672f52eacaba1473ff88a4790f814649d7c80b3fc5bcefb647b9
cat > "$dir/Makefile" <<'KBUILD'
obj-m := raw_gadget.o
raw_gadget-y := gadget-$(VERSION).$(PATCHLEVEL).o
KBUILD
make -C "$headers" M="$dir" clean
make -C "$headers" M="$dir" modules
