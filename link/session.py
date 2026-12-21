"""One wired receiver session. The head unit can borrow the screen or audio at any time."""

import socket
import threading
import time
import uuid
from contextlib import closing

import audio
import control
import video
from display import main_display, number, resolve
from pairing import authenticate
from touch import Touch

BOX, CAR = 1, 2
SCREEN, AUDIO = 1, 2
TOUCH_TIMEOUT = 3


class Modes:
    def __init__(self, rtsp):
        self.rtsp = rtsp
        self.display = self.layout = self.touch = None
        self.pending_view = {}
        self.current = {SCREEN: CAR, AUDIO: CAR}
        self.permanent = self.current.copy()
        self.borrowed = set()
        # A camera can delay a screen request. Neither side has asked at startup.
        self.requested_screen_owner = None
        # Serialize ownership announcements, but never wait for an RTSP reply
        # while holding the lock needed by video and touch.
        self.mode_lock = threading.RLock()
        self.screen_lock = threading.RLock()
        self.refresh = threading.Event()
        self.screen_since = self.touch_until = None

    def close(self):
        with self.screen_lock:
            self.display = None
            self.screen_since = self.touch_until = None
            if self.touch:
                self.touch.close()
                self.touch = None

    def set_display(self, display):
        with self.screen_lock:
            self.display = display
            if self.pending_view:
                self.handle({"type": "updateViewArea", "params": self.pending_view})
            if self.layout is None:
                self.select_view({})

    def select_view(self, params):
        with self.screen_lock:
            if self.display is None:
                # Events can arrive before the reply to GET /info.
                self.pending_view = params
                return
            if params.get("uuid") and params["uuid"] != self.display.get("uuid"):
                return  # e.g. a separate instrument cluster
            view = resolve(self.display, params.get("viewAreaIndex"))
            if view == self.layout:
                return
            if self.touch:
                self.touch.close()
                self.touch = None
            self.touch = Touch(view)
            self.layout = view
            self.touch_until = None
            print(f"Display {view.frame_width}x{view.frame_height} at {view.fps} fps, "
                  f"view {view.width}x{view.height} at {view.x},{view.y}")

    def send(self):
        with self.screen_lock:
            # A camera borrow and return can both happen inside one blocked write.
            if self.has_screen() and self.screen_since is None:
                self.screen_since = time.monotonic()
                self.refresh.set()
            elif not self.has_screen() and self.screen_since is not None:
                self.screen_since = None
                self.pause_touch()
        resources = [{"resourceID": key, "entity": value, "permanentEntity": self.permanent[key]}
                     for key, value in self.current.items()]
        states = [{"appStateID": 1, "entity": 0, "speechMode": -1},
                  {"appStateID": 2, "entity": 0}, {"appStateID": 3, "entity": 0}]
        self.rtsp.plist("POST", "/command", {"type": "modesChanged",
                                             "params": {"appStates": states, "resources": resources}})

    def start(self):
        with self.mode_lock:
            self.send()
            # Events are already live. Respect a take received before RECORD.
            if self.requested_screen_owner is None:
                self.assign(SCREEN, BOX)

    def assign(self, resource, owner):
        with self.mode_lock:
            if resource == SCREEN:
                self.requested_screen_owner = owner
            if resource in self.borrowed and owner == BOX:
                return False
            self.current[resource] = self.permanent[resource] = owner
            self.send()
            return True

    def pause_touch(self):
        with self.screen_lock:
            self.touch_until = None
            if self.touch:
                self.touch.release()

    def picture_sent(self, view, captured_at):
        with self.screen_lock:
            # A late write from the old view or before a borrow cannot arm touch.
            if self.layout is view and self.screen_since is not None and captured_at >= self.screen_since:
                self.touch_until = captured_at + TOUCH_TIMEOUT

    def check_screen(self, now):
        """Release stale touches and return when the box last gained the screen."""
        with self.screen_lock:
            if self.touch_until is not None and now >= self.touch_until:
                self.pause_touch()
            return self.screen_since

    def has_screen(self):
        return self.current[SCREEN] == BOX

    def has_audio(self):
        return self.current[AUDIO] == BOX

    def take_audio(self):
        return self.assign(AUDIO, BOX)

    def release_audio(self):
        self.assign(AUDIO, CAR)

    def handle(self, cmd):
        if not isinstance(cmd, dict):
            return
        kind = cmd.get("type")
        params = cmd.get("params", {})
        if not isinstance(params, dict):
            return
        if kind == "hidSendReport":
            with self.screen_lock:
                self.check_screen(time.monotonic())
                if self.has_screen() and self.touch and self.touch_until is not None:
                    self.touch.report(cmd)
        elif kind == "forceKeyFrame":
            if not params.get("uuid") or params["uuid"] == (self.display or {}).get("uuid"):
                self.refresh.set()
        elif kind == "updateViewArea":
            try:
                number(params.get("viewAreaIndex"))
                self.select_view(params)
            except ValueError:
                print("Ignored invalid view change")
        elif kind == "requestUI":
            self.assign(SCREEN, BOX)
        elif kind == "changeModes":
            entries = params.get("resources")
            if not isinstance(entries, list):
                return
            with self.mode_lock:
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    key, transfer = entry.get("resourceID"), entry.get("transferType")
                    if type(key) is not int or key not in self.current or type(transfer) is not int:
                        continue
                    if key == SCREEN and transfer in (1, 2):
                        self.requested_screen_owner = CAR if transfer == 1 else BOX
                    if transfer == 1:  # take
                        self.borrowed.discard(key)
                        self.current[key] = self.permanent[key] = CAR
                    elif transfer in (2, 4):  # untake or unborrow
                        self.borrowed.discard(key)
                        if key == SCREEN and self.requested_screen_owner is not None:
                            self.permanent[key] = self.requested_screen_owner
                        self.current[key] = self.permanent[key]
                    elif transfer == 3:  # e.g. camera view
                        self.borrowed.add(key)
                        self.current[key] = CAR
                self.send()


def run(host, port, me, certificate, stop):
    def launch(target, *args, required=True):
        def worker():
            try:
                target(*args, stop)
            except Exception as exc:
                if not stop.is_set():
                    print(f"{target.__name__} stopped: {type(exc).__name__}: {exc}")
            finally:
                if required:
                    stop.set()
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    with socket.create_connection((host, port), timeout=10) as sock, \
            socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as clock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        rtsp = control.Rtsp(sock)
        shared = authenticate(rtsp, me, certificate)
        local, _, _, scope = sock.getsockname()
        clock.bind((local, 0, 0, scope))
        url = "rtsp://[%s]/%d" % (host.split("%")[0], uuid.uuid4().int >> 64)
        setup = rtsp.plist("SETUP", url, {
            "name": "Pi CarPlay", "model": "iPhone15,4", "osName": "iPhone OS", "osVersion": "18.0",
            "osBuildVersion": "22A3354", "sourceVersion": "860.7.1",
            "deviceID": me.mac, "macAddress": me.mac2.lower(),
            "features": ["viewAreas", "cornerMasks", "focusTransfer", "h.264Level5.1",
                         "mainBuffered", "sessionManagement", "videoPlayback"],
            "keepAliveLowPower": False, "statsCollectionEnabled": False,
            "sessionUUID": str(uuid.uuid4()).upper(), "sessionCorrelationUUID": str(uuid.uuid4()).upper(),
            "timingPort": clock.getsockname()[1], "updateSessionRequest": False,
        })
        peer = (sock.getpeername()[0], setup["timingPort"], 0, scope)
        launch(control.timing, clock, peer, rtsp.ntp)
        with closing(Modes(rtsp)) as modes:
            launch(control.events, host, setup["eventPort"], shared, modes.handle)
            display = main_display(rtsp.plist("GET", "/info", {}))
            modes.set_display(display)
            rtsp.request("RECORD", url)
            modes.start()
            launch(video.send_screen, rtsp, url, host, shared, display, modes)
            # A missing ALSA device should leave the display and touch usable.
            recorder = launch(audio.send_audio, rtsp, url, shared, modes, required=False)
            print("CarPlay session ready")
            try:
                while not stop.wait(2):
                    rtsp.request("POST", "/feedback")
            finally:
                stop.set()
                recorder.join(timeout=1)
