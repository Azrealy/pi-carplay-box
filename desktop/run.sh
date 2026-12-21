#!/bin/bash
# Keep the compositor warm. No UI size or encoder is selected before /info.
set -euo pipefail
cd "$(dirname "$0")"
export WLR_RENDERER=gles2 WLR_BACKENDS=headless,libinput LIBSEAT_BACKEND=seatd
export WLR_LIBINPUT_NO_DEVICES=1 GDK_BACKEND=wayland WLR_HEADLESS_OUTPUTS=1
labwc -C "$PWD/labwc" &
compositor=$!
trap 'kill "$compositor" 2>/dev/null || true' EXIT
export WAYLAND_DISPLAY=wayland-0
python3 -u serve.py &
wait -n
exit 1
