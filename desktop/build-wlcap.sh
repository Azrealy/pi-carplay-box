#!/bin/bash
# Run on the Pi: apt install gcc pkg-config libwayland-dev wayland-protocols
set -euo pipefail

DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
BUILD="$DIR/build"

for tool in wayland-scanner pkg-config gcc; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf 'build-wlcap: missing required tool: %s\n' "$tool" >&2
        exit 1
    fi
done

DMABUF_XML=
for candidate in \
    /usr/share/wayland-protocols/stable/linux-dmabuf/linux-dmabuf-v1.xml \
    /usr/share/wayland-protocols/unstable/linux-dmabuf/linux-dmabuf-unstable-v1.xml; do
    if [[ -f "$candidate" ]]; then
        DMABUF_XML=$candidate
        break
    fi
done
if [[ -z "$DMABUF_XML" ]]; then
    printf 'build-wlcap: linux-dmabuf XML not found under /usr/share/wayland-protocols; install wayland-protocols\n' >&2
    exit 1
fi

# Resolve dependency flags before generating anything. No eval of pkg-config.
WAYLAND_FLAGS=$(pkg-config --cflags --libs wayland-client)
read -r -a WAYLAND_ARGS <<< "$WAYLAND_FLAGS"
mkdir -p -- "$BUILD"

generate_protocol() {
    wayland-scanner client-header "$1" "$BUILD/$2-client-protocol.h"
    wayland-scanner private-code "$1" "$BUILD/$2-protocol.c"
}

generate_protocol "$DIR/wlr-screencopy-unstable-v1.xml" wlr-screencopy-unstable-v1
# Stable and unstable package paths expose the same zwp_* wire interfaces.
generate_protocol "$DMABUF_XML" linux-dmabuf-v1

gcc -std=c11 -O3 -pthread -Wall -Wextra -Wpedantic -o "$DIR/wlcap" \
    -I "$BUILD" "$DIR/wlcap.c" \
    "$BUILD/wlr-screencopy-unstable-v1-protocol.c" \
    "$BUILD/linux-dmabuf-v1-protocol.c" \
    "${WAYLAND_ARGS[@]}"
printf 'Built %s\n' "$DIR/wlcap" >&2
