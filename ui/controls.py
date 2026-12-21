"""A non-focusing Wayland layer keeps touch controls available over fullscreen apps."""

import subprocess

from gi.repository import Gtk, GtkLayerShell as Layer


def surface(layer, full=False, compact=False):
    window = Gtk.Window()
    Layer.init_for_window(window)
    Layer.set_layer(window, layer)
    Layer.set_keyboard_mode(window, Layer.KeyboardMode.NONE)
    Layer.set_exclusive_zone(window, -1)
    Layer.set_anchor(window, Layer.Edge.BOTTOM, True)
    for edge in (Layer.Edge.LEFT, Layer.Edge.RIGHT):
        Layer.set_anchor(window, edge, not compact)
    Layer.set_anchor(window, Layer.Edge.TOP, full)
    return window


def button(text, action):
    widget = Gtk.Button(label=text)
    widget.set_can_focus(False)
    widget.connect("clicked", lambda _: action())
    return widget


def keys(*args, text=None):
    # Chromium drops punctuation in the first virtual key slot on labwc.
    # Give the new keymap time to settle and use a released Shift for that slot.
    if text is not None:
        args = ("-",)
    subprocess.run(["wtype", "-s", "40", "-k", "Shift_L", *args],
                   input=text, text=True, check=True, timeout=2)


class Controls:
    def __init__(self, home, px):
        self.home = home
        self.window = surface(Layer.Layer.OVERLAY)
        # A separate narrow surface lets taps reach the player's bottom corners.
        self.handle = surface(Layer.Layer.OVERLAY, compact=True)
        self.handle.set_name("handle")
        self.handle.add(button("Show bar", self.expand))
        self.panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.window.add(self.panel)
        self.keyboard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=px(8), name="keys")
        self.panel.pack_start(self.keyboard, False, False, 0)
        self.row = Gtk.Box(homogeneous=True, spacing=px(12), name="controls")
        self.panel.add(self.row)
        self.caps = False
        self.letters = []
        for text in ("1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm.-/"):
            row = Gtk.Box(homogeneous=True, spacing=px(8))
            for char in text:
                key = button(char, lambda c=char: keys(text=c.upper() if self.caps else c))
                row.add(key)
                self.letters.append((char, key))
            self.keyboard.add(row)
        row = Gtk.Box(homogeneous=True, spacing=px(8))
        for name, action in [("Shift", self.shift), ("Space", lambda: keys(text=" ")),
                             ("Delete", lambda: keys("-k", "BackSpace")), ("Enter", self.enter),
                             ("Hide", self.keyboard.hide)]:
            key = button(name, action)
            key.get_style_context().add_class("action")
            row.add(key)
        self.keyboard.add(row)

    def shift(self):
        self.caps = not self.caps
        for char, key in self.letters:
            key.set_label(char.upper() if self.caps else char)

    def enter(self):
        keys("-k", "Return")
        self.keyboard.hide()

    def toggle(self):
        self.keyboard.set_visible(not self.keyboard.get_visible())

    def hide(self):
        self.window.hide()
        self.handle.hide()

    def collapse(self):
        self.keyboard.hide()
        self.window.hide()
        self.handle.show_all()

    def expand(self):
        self.handle.hide()
        self.window.show()

    def show(self, sharing):
        if self.caps:
            self.shift()
        for child in self.row.get_children():
            child.destroy()
        if not sharing:
            self.row.add(button("Back", lambda: keys("-M", "alt", "-k", "Left", "-m", "alt")))
            self.row.add(button("Reload", lambda: keys("-M", "ctrl", "-k", "r", "-m", "ctrl")))
        home = button("Stop sharing  ·  Home" if sharing else "Home", self.home)
        home.set_name("home-key")
        self.row.add(home)
        if not sharing:
            self.row.add(button("Keyboard", self.toggle))
        self.row.add(button("Hide bar", self.collapse))
        self.window.show_all()
        self.keyboard.hide()
