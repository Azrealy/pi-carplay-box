"""Map the visible part of the encoded frame onto a single Linux touch device."""

import struct


class Touch:
    def __init__(self, view):
        self.down, self.tid = False, 0
        self.ignore = False
        self.x0, self.x1 = view.x, view.x + view.width - 1
        self.y0, self.y1 = view.y, view.y + view.height - 1
        from evdev import AbsInfo, UInput, ecodes as e
        self.e = e
        x = AbsInfo(self.x0, self.x0, self.x1, 0, 0, 10)
        y = AbsInfo(self.y0, self.y0, self.y1, 0, 0, 10)
        caps = {e.EV_KEY: [e.BTN_TOUCH],
                e.EV_ABS: [(e.ABS_X, x), (e.ABS_Y, y),
                           (e.ABS_MT_SLOT, AbsInfo(0, 0, 0, 0, 0, 0)),
                           (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
                           (e.ABS_MT_POSITION_X, x), (e.ABS_MT_POSITION_Y, y)]}
        self.dev = UInput(caps, name="CarPlay Touchscreen", input_props=[e.INPUT_PROP_DIRECT])

    def close(self):
        try:
            self.release()
        finally:
            self.dev.close()

    def release(self):
        # The head unit can take the screen mid-gesture and never send "up".
        self.ignore = False
        if self.down:
            e, w = self.e, self.dev.write
            w(e.EV_ABS, e.ABS_MT_SLOT, 0)
            w(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
            w(e.EV_KEY, e.BTN_TOUCH, 0)
            self.dev.syn()
            self.down = False

    def report(self, cmd):
        r = cmd.get("hidReport") or b""
        if str(cmd.get("uuid")) != "0" or not isinstance(r, bytes) or len(r) < 5:
            return
        e, down = self.e, bool(r[0] & 1)
        x, y = struct.unpack_from("<HH", r, 1)
        if down and not self.down:
            # A swipe starting in a reserved border belongs to the receiver.
            if self.ignore or not (self.x0 <= x <= self.x1 and self.y0 <= y <= self.y1):
                self.ignore = True
                return
        x, y = max(self.x0, min(x, self.x1)), max(self.y0, min(y, self.y1))
        w = self.dev.write
        if down:
            if not self.down:
                self.tid = (self.tid + 1) & 0xFFFF
                w(e.EV_ABS, e.ABS_MT_SLOT, 0)
                w(e.EV_ABS, e.ABS_MT_TRACKING_ID, self.tid)
                w(e.EV_KEY, e.BTN_TOUCH, 1)
            w(e.EV_ABS, e.ABS_MT_POSITION_X, x)
            w(e.EV_ABS, e.ABS_MT_POSITION_Y, y)
            w(e.EV_ABS, e.ABS_X, x)
            w(e.EV_ABS, e.ABS_Y, y)
            self.dev.syn()
            self.down = True
        else:
            self.release()
