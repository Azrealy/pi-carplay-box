"""Pi Box home and iPhone Share. Run with --preview for a local, offline UI."""

import argparse
import locale
import os
import re
import signal
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, GtkLayerShell as Layer, Pango

from catalog import load_apps
from controls import Controls, button, surface
from programs import RECEIVER, browser, mirror

HERE = Path(__file__).resolve().parent


def art(name, size):
    path = HERE / "art" / (name + ".svg")
    return Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True))


def label(text, name, align=0):
    return Gtk.Label(label=text, name=name, xalign=align)


def column(spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def network_up():
    # Route availability only. Opening Home should not contact an outside server.
    try:
        return any(row.split()[1] == "00000000" for row in Path("/proc/net/route").read_text().splitlines()[1:])
    except (OSError, IndexError):
        return False


class Home:
    def __init__(self, preview=False, width=1620, height=1080, fps=30):
        self.preview = preview
        self.view = (width, height, fps)
        self.process = None
        self.pin_timer = None
        self.page = 0
        self.apps = load_apps()
        self.px = load_style(width, height, self.apps)
        self.apps.insert(1, {"id": "share", "name": "iPhone Share"})
        self.window = Gtk.Window(title="Pi Box preview") if preview else surface(Layer.Layer.BACKGROUND, True)
        self.window.set_name("home")
        if preview:
            self.window.set_default_size(width, height)
        self.window.connect("destroy", lambda _: self.quit())
        self.controls = None if preview else Controls(self.home, self.px)
        self.stack = Gtk.Stack(homogeneous=False)
        self.window.add(self.stack)
        self.stack.add_named(self.home_page(), "home")
        self.stack.add_named(self.guide(), "guide")
        self.tick()
        GLib.timeout_add_seconds(10, self.tick)
        self.window.show_all()
        self.stack.set_visible_child_name("home")

    def home_page(self):
        page = column()
        page.set_name("page")
        header = Gtk.Box(spacing=self.px(16))
        header.add(art("box", self.px(48)))
        header.add(label("Pi Box", "brand"))
        self.network = label("", "network")
        header.pack_end(self.network, False, False, 0)
        page.pack_start(header, False, False, 0)
        clock = column()
        clock.set_valign(Gtk.Align.CENTER)
        self.time = label("", "clock")
        self.date = label("", "date")
        clock.add(self.time)
        clock.add(self.date)
        page.pack_start(clock, True, True, 0)
        self.notice = label("", "notice")
        self.notice.set_ellipsize(Pango.EllipsizeMode.END)
        page.pack_start(self.notice, False, False, self.px(8))
        self.cards = Gtk.Box(homogeneous=True, spacing=self.px(30))
        self.cards.set_size_request(-1, self.px(284))
        page.pack_start(self.cards, False, False, 0)
        footer = Gtk.Box(spacing=self.px(14))
        footer.set_margin_top(self.px(42))
        footer.add(art("park", self.px(34)))
        narrow = self.view[0] < 640 and len(self.apps) > 2
        footer.add(label("Parked only" if narrow else "Use video only while parked", "safety"))
        self.counter = label("", "safety")
        if len(self.apps) > 2:
            footer.pack_end(button("Next", lambda: self.turn(1)), False, False, 0)
            footer.pack_end(self.counter, False, False, self.px(8))
            footer.pack_end(button("Previous", lambda: self.turn(-1)), False, False, 0)
        page.pack_start(footer, False, False, 0)
        self.turn(0)
        return page

    def turn(self, delta):
        pages = (len(self.apps) + 1) // 2
        self.page = (self.page + delta) % pages
        self.counter.set_text(f"{self.page + 1} / {pages}")
        for child in self.cards.get_children():
            child.destroy()
        for app in self.apps[2*self.page:2*self.page+2]:
            tile = Gtk.Button(name="tile-" + app["id"], can_focus=False)
            tile.get_style_context().add_class("tile")
            tile.get_accessible().set_name(app["name"])
            content = column()
            icons = Gtk.Box()
            if app["id"] in ("youtube", "share"):
                icon = art(app["id"], self.px(114))
            else:
                icon = label(app["name"][0].upper(), "initial")
                icon.get_style_context().add_class("monogram")
            icons.add(icon)
            icons.pack_end(art("arrow", self.px(42)), False, False, 0)
            content.pack_start(icons, False, False, 0)
            name = label(app["name"], "app-name")
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.get_style_context().add_class("tile-name")
            content.pack_end(name, False, False, 0)
            tile.add(content)
            tile.connect("clicked", lambda _, entry=app: self.open(entry))
            self.cards.pack_start(tile, True, True, 0)
        self.cards.show_all()

    def tick(self):
        now = datetime.now()
        self.time.set_text(now.strftime("%H:%M"))
        self.date.set_text(now.strftime("%A, %B ") + str(now.day))
        self.network.set_text("" if network_up() else "No network")
        return True

    def guide(self):
        panel = column(self.px(28))
        panel.set_valign(Gtk.Align.CENTER)
        panel.set_margin_start(self.px(62))
        panel.set_margin_end(self.px(62))
        panel.set_margin_bottom(self.px(72))
        panel.set_name("guide")
        row = Gtk.Box(spacing=self.px(32))
        if self.view[0] >= 640:
            row.add(art("phone", self.px(430)))
        instructions = column(self.px(24))
        instructions.set_valign(Gtk.Align.CENTER)
        instructions.add(label("iPhone Share", "heading"))
        self.status = label("", "status")
        instructions.add(self.status)
        for i, text in enumerate(("Connect your iPhone and Pi to the same Wi-Fi.",
                                  "Open Control Center and tap Screen Mirroring.",
                                  f"Select {RECEIVER} and enter the code if asked."), 1):
            line = Gtk.Box(spacing=self.px(18))
            n = label(str(i), "number", .5)
            n.set_size_request(self.px(48), self.px(48))
            n.set_valign(Gtk.Align.CENTER)
            line.add(n)
            hint = label(text, "step")
            hint.set_line_wrap(True)
            hint.set_max_width_chars(40)
            hint.get_style_context().add_class("step")
            line.pack_start(hint, True, True, 0)
            instructions.add(line)
        row.pack_start(instructions, True, True, 0)
        panel.add(row)
        if self.preview:
            panel.add(button("Back to Home", self.home))
        return panel

    def open(self, app):
        if self.process:
            return
        self.notice.set_text("")
        sharing = app["id"] == "share"
        if sharing:
            self.status.set_text("Preview · Receiver off" if self.preview else "Waiting for iPhone")
            self.stack.set_visible_child_name("guide")
        if self.preview:
            if not sharing:
                self.notice.set_text("Preview · " + app["url"])
            return
        if not sharing:
            self.notice.set_text("Opening " + app["name"] + "…")
        # Extensions are normally disabled in incognito windows. Give each app
        # a fresh private profile in the service's volatile runtime directory.
        profile = None
        try:
            env = None
            if sharing:
                command = mirror(*self.view)
            else:
                profile = tempfile.TemporaryDirectory(dir=os.environ["XDG_RUNTIME_DIR"], prefix="browser-")
                command = browser(app, profile.name)
                # Crash reports and saved site data can live outside --user-data-dir.
                env = dict(os.environ, HOME=profile.name, XDG_CONFIG_HOME=profile.name + "/config",
                           XDG_CACHE_HOME=profile.name + "/cache", XDG_DATA_HOME=profile.name + "/data",
                           XDG_STATE_HOME=profile.name + "/state")
            self.process = subprocess.Popen(command, env=env,
                                            stdout=subprocess.PIPE if sharing else subprocess.DEVNULL,
                                            stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            if profile:
                profile.cleanup()
            self.home()
            self.notice.set_text("Could not launch " + app["name"] + ". Check the Pi packages.")
            return
        self.controls.show(sharing)
        threading.Thread(target=self.watch, args=(self.process, app["name"], profile)).start()

    def watch(self, child, name, profile):
        if child.stdout:
            for line in child.stdout:
                pin = re.search(rb'\bENTER\s+PIN\s*=\s*"?([0-9]{4})\b', line, re.I)
                if pin:
                    GLib.idle_add(self.show_pin, child, pin[1].decode())
                elif any(marker in line for marker in (b"starting mirroring", b"TEARDOWN request",
                                                       b"closed by client", b"lost connection with client")):
                    GLib.idle_add(self.show_pin, child, None)
        status = child.wait()
        try:
            if profile:
                profile.cleanup()
        finally:
            GLib.idle_add(self.finished, child, name, status)

    def show_pin(self, child, pin):
        if self.process is not child:
            return
        if self.pin_timer:
            GLib.source_remove(self.pin_timer)
            self.pin_timer = None
        if pin:
            self.status.set_text(f"AirPlay code   {pin}")
            # Some UxPlay builds omit disconnect messages at normal verbosity.
            self.pin_timer = GLib.timeout_add_seconds(60, self.expire_pin)
        else:
            self.expire_pin()

    def expire_pin(self):
        self.pin_timer = None
        self.status.set_text("Waiting for iPhone")

    def finished(self, child, name, status):
        if self.process is child:
            self.home()
            if status:
                self.notice.set_text(f"{name} closed. Check its installation and network.")

    def home(self):
        if self.pin_timer:
            self.show_pin(self.process, None)
        child, self.process = self.process, None
        if child and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.controls:
            self.controls.hide()
        self.status.set_text("")
        self.notice.set_text("")
        if self.page:
            self.turn(-self.page)
        self.stack.set_visible_child_name("home")

    def quit(self):
        self.home()
        if Gtk.main_level():
            Gtk.main_quit()


def load_style(width, height, apps):
    # Scale the native home screen, keyboard, bar and artwork together. Chromium
    # sees the actual view size and keeps its own per-site scale setting.
    scale = min(1, width / 1500, height / 900)

    def px(value):
        return max(1, round(scale * value))

    def resize(match):
        size = int(match[2])
        scaled = (1 if size > 0 else -1) * px(abs(size))
        if match[1]:
            scaled = max(10, scaled)
        return (match[1] or "") + str(scaled) + "px"

    source = (HERE / "style.css").read_text()
    source = re.sub(r"(font-size: )?(-?\d+)px", resize, source)
    source = source.replace("art/landscape.svg", (HERE / "art/landscape.svg").as_uri())
    for app in apps:
        if "color" in app:
            tile = "#tile-" + app["id"]
            source += f"\n{tile} {{ border-color: {app['color']}; }}"
            source += f"\n{tile} .monogram {{ color: {app['color']}; }}"
    css = Gtk.CssProvider()
    css.load_from_data(source.encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    return px


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="disable Chromium, keyboard and AirPlay")
    parser.add_argument("--snapshot", type=Path, help="save a PNG of the offline preview and exit")
    parser.add_argument("--share", action="store_true", help="preview the sharing guide")
    args = parser.parse_args()
    locale.setlocale(locale.LC_TIME, "C")
    app = Home(bool(args.preview or args.snapshot), int(os.getenv("VIEW_WIDTH", "1620")),
               int(os.getenv("VIEW_HEIGHT", "1080")), int(os.getenv("VIEW_FPS", "30")))
    if not app.preview:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, app.quit)
    if args.share and app.preview:
        app.open(app.apps[1])
    if args.snapshot:
        def capture():
            window = app.window.get_window()
            pix = Gdk.pixbuf_get_from_window(window, 0, 0, window.get_width(), window.get_height())
            pix.savev(str(args.snapshot), "png", [], [])
            app.quit()
        GLib.timeout_add(350, capture)
    Gtk.main()


if __name__ == "__main__":
    main()
