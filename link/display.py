"""Resolve the main CarPlay display before starting an app, encoder or touch device."""

import os
import struct
from typing import NamedTuple

# One validated layout and a one-byte RGB flag per local connection.
REQUEST = struct.Struct("<7IB")
SOCKET = "/run/pi-carplay-ui/capture.sock"


class Geometry(NamedTuple):
    frame_width: int
    frame_height: int
    fps: int
    x: int
    y: int
    width: int
    height: int

    def checked(self):
        w, h = self.frame_width, self.frame_height
        if not (320 <= w <= 1920 and 240 <= h <= 1080 and w % 2 == h % 2 == 0):
            raise ValueError(f"unsupported Pi 4 H.264 frame {w}x{h}")
        if not 1 <= self.fps <= 30:
            raise ValueError("unsupported encoder frame rate")
        if not (self.x >= 0 and self.y >= 0 and 320 <= self.width <= w - self.x
                and 240 <= self.height <= h - self.y):
            raise ValueError("invalid or too small visible area")
        return self


def number(value):
    # Property lists may use either an integer or an integral real number.
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 65535:
        raise ValueError("invalid display number")
    return value


def main_display(info):
    displays = info.get("displays") if isinstance(info, dict) else None
    if not isinstance(displays, list) or not all(isinstance(d, dict) for d in displays):
        raise ValueError("missing receiver display list")
    main = [d for d in displays if d.get("type") == 110]
    if len(main) == 1:
        return main[0]
    if len(displays) == 1 and "type" not in displays[0]:
        return displays[0]
    raise ValueError("no unambiguous main screen")


def rectangle(area):
    if not isinstance(area, dict):
        raise ValueError("invalid display rectangle")
    return (number(area.get("originXPixels", 0)), number(area.get("originYPixels", 0)),
            number(area.get("widthPixels")), number(area.get("heightPixels")))


def resolve(display, index=None):
    w, h = number(display.get("widthPixels")), number(display.get("heightPixels"))
    fps = min(30, number(display.get("maxFPS", 30)))
    full = Geometry(w, h, fps, 0, 0, w, h).checked()
    areas = display.get("viewAreas", [])
    if not isinstance(areas, list) or len(areas) > 32:
        raise ValueError("invalid view area list")
    if index is None:
        index = display.get("activeViewArea", display.get("initialViewArea"))
    if not areas:
        if index is not None and number(index):
            raise ValueError("missing selected view area")
        view, area = full, display
    else:
        by_id = {}
        for pos, item in enumerate(areas):
            if not isinstance(item, dict):
                raise ValueError("invalid view area")
            key = number(item.get("viewAreaIndex", pos))
            if key in by_id:
                raise ValueError("duplicate view area index")
            by_id[key] = item
        index = next(iter(by_id)) if index is None else number(index)
        if index not in by_id:
            raise ValueError("unknown view area index")
        area = by_id[index]
        view = Geometry(w, h, fps, *rectangle(area)).checked()

    if "safeArea" not in area:
        return view
    x, y, width, height = rectangle(area["safeArea"])
    if (x, y, width, height) == (0, 0, w, h):
        return view
    # Some receivers give coordinates relative to the view. If both origins
    # fit, the numbers alone cannot tell us which one the receiver intended.
    canvas = (view.x <= x and view.y <= y and x + width <= view.x + view.width
              and y + height <= view.y + view.height)
    local = x + width <= view.width and y + height <= view.height
    if local and (not canvas or os.getenv("PI_BOX_SAFE_AREA_ORIGIN") == "view"):
        x, y = x + view.x, y + view.y
    elif not canvas:
        raise ValueError("safe area outside selected view")
    return Geometry(w, h, fps, x, y, width, height).checked()
