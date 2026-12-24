#!/usr/bin/python3
"""Freefall companion for KDE Plasma (Wayland): a small cursor that lives next to yours.

Meta+Space opens a typing box beside the pointer. While Freefall works, the companion flies to each spot, says what
it is doing and asks before risky steps. It draws in a small click-through window above the desktop, never takes keyboard
focus except while you type to it, and KWin leaves it out of screenshots, so the model never sees it.

Needs: python-gobject, python-cairo, gtk-layer-shell. Talks to freefall_gui.py over its local API.
"""
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, GtkLayerShell as Layer, Pango, PangoCairo  # noqa: E402

BASE = f"http://127.0.0.1:{os.environ.get('FREEFALL_GUI_PORT', '8790')}/api/"
TOKEN = os.environ.get("FREEFALL_GUI_TOKEN", "")
NAME, PATH = "local.freefall.Companion", "/Companion"
SHORTCUT = os.environ.get("FREEFALL_SHORTCUT", "Meta+Space")
CYAN, GOLD, RED, GREEN = (.31, .82, 1), (1, .82, .48), (1, .48, .45), (.37, .83, .6)
REST = (20, 22)                       # where the companion sits, relative to your pointer
MODES = (("dry-run", "Plan only"), ("guide", "Explain"), ("drive", "Full control"))
DOING = {"click": "Clicking", "double": "Double-clicking", "type": "Typing", "press": "Pressing keys", "scroll": "Scrolling",
         "drag": "Dragging", "open": "Opening", "move": "Moving", "wait": "Waiting", "point": "Here"}

# Runs inside KWin: tells us where the pointer is, registers the shortcut, hides our windows from screenshots.
KWIN_JS = """
const PID = %(pid)d;
function send(method, text) { callDBus("%(name)s", "%(path)s", "%(name)s", method, String(text)); }
function here() { const p = workspace.cursorPos; return Math.round(p.x) + "," + Math.round(p.y); }
function hide(w) {
  if (!w || w.pid !== PID) return;
  const can = w.excludeFromCapture !== undefined;
  if (can) w.excludeFromCapture = true;
  send("Hidden", can && w.excludeFromCapture ? "yes" : "no");
}
workspace.windowAdded.connect(hide);
workspace.windowList().forEach(hide);
let last = 0;
workspace.cursorPosChanged.connect(function () {
  const now = Date.now();
  if (now - last < 12) return;
  last = now;
  send("Cursor", here());
});
registerShortcut("FreefallAsk", "Freefall: ask or stop", "%(shortcut)s", function () { send("Ask", here()); });
send("Cursor", here());
"""

CSS = b"""
window { background: transparent; }
.box { background: rgba(42,54,69,.98); border: 1px solid #4d5d71; border-radius: 9px; padding: 12px; color: #edf1f5; }
.box.ask { background: rgba(74,63,34,.98); border-color: #8a733a; }
entry { background: #1c2530; color: #edf1f5; border: none; border-radius: 6px; box-shadow: none; font-size: 15px; min-height: 36px; padding: 0 10px; caret-color: #86c9e8; }
button { background: transparent; background-image: none; color: #a7b4c3; border: 1px solid transparent; border-radius: 5px; padding: 4px 9px; box-shadow: none; text-shadow: none; font-size: 13px; min-height: 22px; }
button:hover { color: #edf1f5; border-color: #5b6b7f; }
button:focus { outline: 2px solid #86c9e8; }
button:disabled { opacity: .45; }
button.on { color: #edf1f5; background: #3b4d61; font-weight: bold; }
button.on.drive { color: #f3c559; background: #4a3f22; }
.ask button { color: #edf1f5; border-color: #8a733a; }
button.primary, .ask button.primary { background: #86c9e8; color: #10222e; border-color: #86c9e8; font-weight: bold; }
button.stop { background: #4c2c2b; color: #ffd9d1; border-color: #ff9d8d; font-weight: bold; }
.note { color: #ff9d8d; font-size: 13px; } .title { font-weight: bold; } .dim { color: #c9c0a4; font-size: 13px; }
"""


def api(path, body, done=None):
    """POST in the background; `done(error or None)` runs on the UI thread."""
    def work():
        error = None
        try:
            req = urllib.request.Request(BASE + path, json.dumps(body).encode(),
                                         {"X-Token": TOKEN, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=60).read()
        except urllib.error.HTTPError as e:
            try:
                error = json.loads(e.read())["error"]
            except (ValueError, KeyError):
                error = f"HTTP {e.code}"
        except OSError:
            error = "Freefall isn't running. Start it with: freefall-gui restart"
        if done:
            GLib.idle_add(done, error)
    threading.Thread(target=work, daemon=True).start()


def layer(win, monitor=None, keyboard=False):
    Layer.init_for_window(win)
    Layer.set_namespace(win, "freefall-companion")
    Layer.set_layer(win, Layer.Layer.OVERLAY)
    Layer.set_exclusive_zone(win, -1)
    Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE if keyboard else Layer.KeyboardMode.NONE)
    if monitor:
        Layer.set_monitor(win, monitor)
    win.set_visual(win.get_screen().get_rgba_visual() or win.get_visual())
    win.set_app_paintable(True)


class Overlay:
    """The companion's own small, click-through window on one monitor. It moves with the companion, so following your
    pointer costs next to nothing even at 4K. Only the monitor the companion is on draws anything."""
    W, H = 420, 220

    def __init__(self, app, monitor):
        self.app, self.monitor, g = app, monitor, monitor.get_geometry()
        self.x, self.y, self.w, self.h = g.x, g.y, g.width, g.height
        self.at = self.origin = None
        self.empty = True
        self.win = Gtk.Window()
        self.win.set_default_size(self.W, self.H)
        layer(self.win, monitor)
        Layer.set_anchor(self.win, Layer.Edge.LEFT, True)
        Layer.set_anchor(self.win, Layer.Edge.TOP, True)
        self.area = Gtk.DrawingArea()
        self.area.set_size_request(self.W, self.H)
        self.area.connect("draw", lambda _, cr: app.draw(cr, self))
        self.win.add(self.area)
        self.win.show_all()
        self.win.input_shape_combine_region(cairo.Region())

    def follow(self, x, y, redraw):
        """Keep the companion near the corner that leaves room for its words."""
        left, up = x + 350 > self.x + self.w, y + 160 > self.y + self.h
        origin = (round(x) - (self.W - 60 if left else 44), round(y) - (self.H - 60 if up else 44))
        turned = (left, up) != self.at
        self.at = (left, up)
        if origin != self.origin:
            self.origin = origin
            Layer.set_margin(self.win, Layer.Edge.LEFT, origin[0] - self.x)
            Layer.set_margin(self.win, Layer.Edge.TOP, origin[1] - self.y)
        if redraw or turned or self.empty:
            self.empty = False
            self.area.queue_draw()

    def clear(self):
        if not self.empty:
            self.empty = True
            self.area.queue_draw()


class Box(Gtk.Window):
    """A small panel near a point on the desktop."""

    def __init__(self, app, keyboard):
        super().__init__()
        self.app, self.keyboard = app, keyboard
        self.set_default_size(400, -1)
        self.set_resizable(False)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.body.get_style_context().add_class("box")
        self.add(self.body)
        self.ready = False

    def place(self, x, y):
        o = self.app.overlay_at(x, y)
        if not self.ready:
            layer(self, o.monitor, self.keyboard)
            Layer.set_anchor(self, Layer.Edge.LEFT, True)
            Layer.set_anchor(self, Layer.Edge.TOP, True)
            self.ready = True
        Layer.set_monitor(self, o.monitor)
        self.body.show_all()
        h = max(90, self.body.get_preferred_height_for_width(400)[1])
        left = min(max(8, x - o.x + 26), o.w - 408)
        top = y - o.y + 30
        if top + h > o.h - 8:
            top = max(8, y - o.y - h - 18)
        self.corner = (o.x + left - 9, o.y + top - 11)      # the companion waits here, clear of the text
        Layer.set_margin(self, Layer.Edge.LEFT, int(left))
        Layer.set_margin(self, Layer.Edge.TOP, int(top))


def button(text, cb, *classes):
    b = Gtk.Button(label=text)
    for c in classes:
        b.get_style_context().add_class(c)
    b.connect("clicked", lambda *_: cb())
    return b


def text_label(text, cls=None, lines=4):
    w = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=50)
    w.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    w.set_lines(lines)
    w.set_ellipsize(Pango.EllipsizeMode.END)
    if cls:
        w.get_style_context().add_class(cls)
    return w


class AskBox(Box):
    def __init__(self, app):
        super().__init__(app, True)
        self.entry = Gtk.Entry(placeholder_text="What should I do?")
        self.connect("key-press-event", self.key)
        self.task = text_label("", "title", 2)
        self.stop = button("Stop", app.stop, "stop")
        self.note = text_label("", "note", 3)
        self.row = Gtk.Box(spacing=6)
        self.modes = {}
        for m, name in MODES:
            self.modes[m] = button(name, lambda m=m: self.mode(m), *(["drive"] if m == "drive" else []))
            self.row.pack_start(self.modes[m], False, False, 0)
        self.setup = button("Settings", app.settings)
        self.row.pack_end(button("Quit", app.quit), False, False, 0)
        self.row.pack_end(self.setup, False, False, 0)
        for w in (self.task, self.entry, self.note, self.stop, self.row):
            self.body.pack_start(w, False, False, 0)

    def paint(self):
        s, busy = self.app.status, self.app.busy
        for w, show in ((self.entry, not busy), (self.setup, not busy), (self.task, busy), (self.stop, busy),
                        *((b, not busy) for b in self.modes.values()), (self.note, bool(self.note.get_text()))):
            w.set_visible(show)
        self.task.set_text((s.get("task") or {}).get("title", ""))
        for m, b in self.modes.items():
            c = b.get_style_context()
            (c.add_class if m == s.get("mode") else c.remove_class)("on")

    def open(self, x, y, note=""):
        self.note.set_text(note)
        self.place(x, y)
        self.paint()
        self.show()
        (self.stop if self.app.busy else self.entry).grab_focus()
        self.app.animate()

    def mode(self, m):
        self.note.set_text("")
        api("settings", {"mode": m}, self.answer)
        self.entry.grab_focus()

    def answer(self, error):
        self.note.set_text(error or "")
        self.paint()

    def submit(self):
        text = self.entry.get_text().strip()
        if not text:
            return
        self.hide()                                     # out of the way, and the keyboard goes back to your app

        def done(error):
            if error:
                self.open(*self.app.pointer, note=error)
            else:
                self.entry.set_text("")
        self.app.thinking = True
        self.app.animate()
        api("task", {"text": text}, done)

    def key(self, _, e):
        if e.keyval == Gdk.KEY_Escape:
            self.hide()
            return True
        if e.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.entry.has_focus():
            self.submit()
            return True
        return False


class ConfirmBox(Box):
    """Allow or refuse. It never takes the keyboard, so your app keeps its focus and Return can't press it."""

    def __init__(self, app):
        super().__init__(app, False)
        self.body.get_style_context().add_class("ask")
        self.cid = None
        self.what = text_label("", None, 6)
        self.left = text_label("", "dim", 1)
        row = Gtk.Box(spacing=6, homogeneous=True)
        self.no, self.yes = button("Refuse", lambda: self.reply(False)), button("Allow", lambda: self.reply(True), "primary")
        self.rest = button("Allow, and don't ask again in this task", lambda: self.reply(True, True))
        row.pack_start(self.no, True, True, 0)
        row.pack_start(self.yes, True, True, 0)
        for w in (text_label("Allow this step?", "title", 1), self.what, row, self.rest, self.left):
            self.body.pack_start(w, False, False, 0)

    def open(self, c, x, y):
        self.cid, self.until = c["id"], c["until"]
        self.what.set_text(c["summary"])
        self.place(x, y)
        self.rest.set_visible(bool(c.get("rest")))
        # a click already on its way must not press Allow
        self.yes.set_sensitive(False)
        self.rest.set_sensitive(False)
        GLib.timeout_add(600, lambda: (self.yes.set_sensitive(True), self.rest.set_sensitive(True)) and False)
        self.tick(c["id"])
        GLib.timeout_add(1000, self.tick, c["id"])
        self.show()

    def tick(self, cid):
        if self.cid != cid:
            return False
        n = max(0, round(self.until - time.time()))
        self.left.set_text(f"Refused by itself in {n} s")
        if n == 0:
            self.close()
        return n > 0

    def close(self):
        self.cid = None
        self.hide()

    def reply(self, yes, rest=False):
        cid = self.cid
        self.close()
        if cid:
            api("confirm", {"id": cid, "approved": yes, "rest": rest})


class Companion:
    def __init__(self):
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.status, self.busy, self.thinking = {}, False, False
        self.overlays = []
        self.pointer = [200.0, 200.0]
        self.pos, self.vel = [220.0, 222.0], [0.0, 0.0]
        self.flight = self.parked = None                   # a flight in progress; where it waits afterwards
        self.trail, self.ripples = [], []
        self.bubble, self.bubble_until, self.colour = "", 0, CYAN
        self.boxed, self.look = False, None
        self.hidden = None                                 # does KWin keep us out of screenshots? None: not known
        self.ticking, self.t = False, time.monotonic()
        self.monitors()
        d = Gdk.Display.get_default()
        d.connect("monitor-added", lambda *_: GLib.timeout_add(500, self.monitors))
        d.connect("monitor-removed", lambda *_: GLib.timeout_add(500, self.monitors))
        self.ask, self.confirm = AskBox(self), ConfirmBox(self)
        for b in (self.ask, self.confirm):
            b.connect("hide", lambda *_: self.animate())
        self.serve_dbus()
        threading.Thread(target=self.listen, daemon=True).start()
        self.animate()

    def monitors(self):
        for o in self.overlays:
            o.win.destroy()
        d = Gdk.Display.get_default()
        self.overlays = [Overlay(self, d.get_monitor(i)) for i in range(d.get_n_monitors())]
        return False

    def overlay_at(self, x, y):
        return next((o for o in self.overlays if o.x <= x < o.x + o.w and o.y <= y < o.y + o.h), self.overlays[0])

    # ---- KWin and the launcher reach us over D-Bus
    def serve_dbus(self):
        xml = f"""<node><interface name="{NAME}">
          <method name="Cursor"><arg type="s" direction="in"/></method>
          <method name="Ask"><arg type="s" direction="in"/></method>
          <method name="Hidden"><arg type="s" direction="in"/></method></interface></node>"""
        self.iface = Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0]
        Gio.bus_own_name(Gio.BusType.SESSION, NAME, Gio.BusNameOwnerFlags.NONE,
                         lambda bus, _: bus.register_object(PATH, self.iface, self.on_call, None, None),
                         lambda bus, _: self.load_kwin(bus),
                         lambda *_: (print("The companion is already running", file=sys.stderr), Gtk.main_quit()))

    def on_call(self, _c, _s, _p, _i, method, args, call):
        value = args.unpack()[0]
        call.return_value(None)
        if method == "Hidden":
            self.hidden = value == "yes"
            return
        if value:
            try:
                self.pointer = [float(v) for v in value.split(",")][:2]
            except ValueError:
                return
        if method == "Cursor":
            self.animate()
        elif self.ask.get_visible():
            self.ask.hide()
        elif not self.confirm.cid:
            self.ask.open(*self.pointer)

    def load_kwin(self, bus):
        path = Path(GLib.get_user_runtime_dir()) / "freefall-companion.js"
        path.write_text(KWIN_JS % {"pid": os.getpid(), "name": NAME, "path": PATH, "shortcut": SHORTCUT})

        self.bus = bus

        def call(obj, iface, method, args):
            return bus.call_sync("org.kde.KWin", obj, iface, method, args, None, Gio.DBusCallFlags.NONE, 4000, None)
        try:
            call("/Scripting", "org.kde.kwin.Scripting", "unloadScript", GLib.Variant("(s)", ("freefall-companion",)))
            call("/Scripting", "org.kde.kwin.Scripting", "loadScript", GLib.Variant("(ss)", (str(path), "freefall-companion")))
            call("/Scripting", "org.kde.kwin.Scripting", "start", None)
        except GLib.Error as e:
            print(f"KWin didn't accept the helper script, so there is no shortcut or following: {e.message}", file=sys.stderr)

    def unload_kwin(self):
        try:
            self.bus.call_sync("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "unloadScript",
                               GLib.Variant("(s)", ("freefall-companion",)), None, Gio.DBusCallFlags.NONE, 1000, None)
        except (AttributeError, GLib.Error):
            pass

    # ---- live events from the engine
    def listen(self):
        while True:
            try:
                req = urllib.request.Request(BASE + "events?companion=1", headers={"X-Token": TOKEN})
                with urllib.request.urlopen(req, timeout=40) as r:
                    for line in r:
                        if line.startswith(b"data: "):
                            GLib.idle_add(self.event, json.loads(line[6:]))
            except (OSError, ValueError):
                pass
            time.sleep(2)

    def say(self, text, colour=CYAN, seconds=None):
        self.bubble, self.colour = text[:280], colour
        self.bubble_until = time.monotonic() + (seconds or max(3.5, len(text) * .065))

    def event(self, e):
        kind = e["type"]
        if kind == "status":
            s = self.status = e["status"]
            was, self.busy = self.busy, s["busy"]
            if self.busy != was:
                self.thinking = self.busy
                if not self.busy:
                    self.confirm.close()          # it stays where it pointed until its words are gone (see tick)
            c = s.get("confirm")
            if c and self.confirm.cid != c["id"]:
                self.ask.hide()
                self.thinking = False
                self.confirm.open(c, *(self.parked or self.pointer))
            elif not c and self.confirm.cid:
                self.confirm.close()
            if self.ask.get_visible():
                self.ask.paint()
        elif kind == "aim":
            self.thinking = False
            self.say(e.get("label") or DOING.get(e["verb"], "Working"), seconds=20)
            if e.get("at"):
                if e["mode"] != "drive":              # your pointer stays put; the companion shows the spot
                    self.fly(*e["at"])
                self.click = e["verb"] in ("click", "double")
        elif kind == "step":
            if not e["ok"]:
                self.say(e.get("note") or "That didn't work", RED)
            elif e.get("at") and e["line"].split(" ")[0] in ("click", "double") and e["mode"] == "drive":
                self.ripples.append((*e["at"], time.monotonic()))
            self.thinking = self.busy
        elif kind == "say":
            self.say(e["text"])
        elif kind == "error":
            self.say(e["text"], RED)
        elif kind == "finished":
            self.thinking = False
            if e["state"] != "done":
                self.say(e["title"] if e["title"].startswith("Stopped here") else "Stopped", GOLD, 5 if "here" in e["title"] else 2.5)
            elif time.monotonic() > self.bubble_until or self.bubble in DOING.values():
                self.say("Done", GREEN, 2.5)
            else:
                self.bubble_until = min(self.bubble_until, time.monotonic() + max(4, len(self.bubble) * .08))
        self.animate()
        return False

    def stop(self):
        self.ask.hide()
        api("stop", {})

    def quit(self):
        """Stop the task and close everything: this cursor, the engine and the model in GPU memory."""
        self.ask.hide()

        def close(_error):
            try:                                # --no-block: this program is one of the two being stopped
                subprocess.Popen(["systemctl", "--user", "--no-block", "stop", "freefall-gui", "freefall-companion"])
            except OSError as e:
                self.say(f"Couldn't quit: {e}", RED)
                self.animate()
        api("stop", {}, close)

    def settings(self):
        self.ask.hide()
        subprocess.Popen([str(Path.home() / ".local/bin/freefall-gui"), "window", "settings"], start_new_session=True)

    # ---- movement
    def fly(self, x, y):
        sx, sy = self.pos
        d = max(1.0, math.hypot(x - sx, y - sy))
        nx, ny = -(y - sy) / d, (x - sx) / d
        if ny > 0:
            nx, ny = -nx, -ny
        lift = min(120, d * .18)
        self.flight = {"a": (sx, sy), "c": ((sx + x) / 2 + nx * lift, (sy + y) / 2 + ny * lift), "b": (x, y),
                       "t": time.monotonic(), "d": min(.75, .22 + d / 2600)}
        self.animate()

    def animate(self):
        if not self.ticking:
            self.ticking, self.t = True, time.monotonic()
            GLib.timeout_add(16, self.tick, priority=GLib.PRIORITY_DEFAULT)

    def visible(self):
        """If KWin can't hide us from screenshots, stay out of the model's sight while it works."""
        return not (self.busy and self.hidden is False)

    def tick(self):
        now = time.monotonic()
        dt, self.t = min(.05, now - self.t), now
        moving = False
        if self.flight:
            f = self.flight
            u = min(1, (now - f["t"]) / f["d"])
            e = 4 * u ** 3 if u < .5 else 1 - (-2 * u + 2) ** 3 / 2
            self.pos = [(1 - e) ** 2 * f["a"][i] + 2 * (1 - e) * e * f["c"][i] + e * e * f["b"][i] for i in (0, 1)]
            self.vel, moving = [0.0, 0.0], True
            if u >= 1:
                self.parked, self.flight = f["b"], None
                if getattr(self, "click", False):
                    self.ripples.append((*f["b"], now))
        else:
            box = next((b for b in (self.confirm, self.ask) if b.get_visible()), None)
            goal = box.corner if box else self.parked or (self.pointer[0] + REST[0], self.pointer[1] + REST[1])
            for _ in range(2):                               # a critically damped spring: quick, with no wobble
                for i in (0, 1):
                    self.vel[i] += (420 * (goal[i] - self.pos[i]) - 41 * self.vel[i]) * dt / 2
                    self.pos[i] += self.vel[i] * dt / 2
            moving = math.hypot(goal[0] - self.pos[0], goal[1] - self.pos[1]) > .3 or math.hypot(*self.vel) > 4
        if self.busy or self.flight:
            self.trail = [p for p in self.trail if now - p[2] < .28] + [(*self.pos, now)]
        else:
            self.trail = [p for p in self.trail if now - p[2] < .28]
        self.ripples = [r for r in self.ripples if now - r[2] < .5]
        talking = bool(self.bubble) and now < self.bubble_until
        self.boxed = self.ask.get_visible() or self.confirm.get_visible()
        if not talking:
            self.bubble, self.colour = "", CYAN
            if self.parked and not self.busy:
                self.parked, moving = None, True
        look = (self.thinking, talking, self.bubble, self.colour, self.boxed, self.visible(), bool(self.ripples or self.trail))
        redraw = self.thinking or self.ripples or self.trail or look != self.look
        self.look, here = look, self.overlay_at(*self.pos)
        for o in self.overlays:
            if o is here:
                o.follow(*self.pos, redraw)
            else:
                o.clear()
        self.ticking = moving or self.thinking or talking or bool(self.ripples) or bool(self.trail)
        return self.ticking

    # ---- drawing
    def bubble_rect(self, o):
        lay = PangoCairo.create_layout(cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)))
        lay.set_font_description(Pango.FontDescription("Noto Sans 10.5"))
        lay.set_width(300 * Pango.SCALE)
        lay.set_wrap(Pango.WrapMode.WORD_CHAR)
        lay.set_text(self.bubble, -1)
        w, h = lay.get_pixel_size()
        left, up = o.at
        x = self.pos[0] - w - 34 if left else self.pos[0] + 26
        y = self.pos[1] - h if up else self.pos[1] + 4
        return x, y, w + 22, h + 14, lay

    def draw(self, cr, o):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if o.empty or not self.visible():
            return False
        cr.translate(-o.origin[0], -o.origin[1])
        now, c = time.monotonic(), self.colour
        x, y = round(self.pos[0]), round(self.pos[1])
        for tx, ty, t in self.trail:
            k = 1 - (now - t) / .28
            cr.set_source_rgba(*c, .4 * k)
            cr.arc(tx + 5, ty + 6, 1 + 3 * k, 0, 7)
            cr.fill()
        for rx, ry, t in self.ripples:
            k = (now - t) / .5
            cr.set_source_rgba(*c, .9 * (1 - k))
            cr.set_line_width(2.5)
            cr.arc(rx, ry, 5 + 25 * k, 0, 7)
            cr.stroke()
        pulse = .5 + .5 * math.sin(now * 7) if self.thinking else .35
        g = cairo.RadialGradient(x + 7, y + 8, 1, x + 7, y + 8, 24)
        g.add_color_stop_rgba(0, *c, .30 + .35 * pulse)
        g.add_color_stop_rgba(1, *c, 0)
        cr.set_source(g)
        cr.arc(x + 7, y + 8, 24, 0, 7)
        cr.fill()
        cr.move_to(x, y)                                   # the cursor itself, tip at (x, y)
        cr.line_to(x + 18, y + 7)
        cr.line_to(x + 9.5, y + 10.5)
        cr.line_to(x + 6, y + 19)
        cr.close_path()
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_source_rgba(.02, .09, .13, .95)
        cr.set_line_width(4)
        cr.stroke_preserve()
        cr.set_source_rgb(*c)
        cr.set_line_width(1.6)
        cr.stroke_preserve()
        cr.fill()
        if self.bubble and not self.boxed:
            bx, by, w, h, lay = self.bubble_rect(o)
            r = 9
            cr.new_sub_path()
            for ax, ay, a in ((bx + w - r, by + r, -1), (bx + w - r, by + h - r, 0), (bx + r, by + h - r, 1), (bx + r, by + r, 2)):
                cr.arc(ax, ay, r, a * math.pi / 2, (a + 1) * math.pi / 2)
            cr.close_path()
            cr.set_source_rgba(.035, .07, .10, .94)
            cr.fill_preserve()
            cr.set_source_rgba(*c, .55)
            cr.set_line_width(1)
            cr.stroke()
            cr.set_source_rgb(.9, .95, .98)
            cr.move_to(bx + 11, by + 7)
            PangoCairo.show_layout(cr, lay)
        return False


if __name__ == "__main__":
    if not Layer.is_supported():
        sys.exit("The companion needs a Wayland desktop with floating layers, such as KDE Plasma 6 on Wayland")
    app = Companion()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, Gtk.main_quit)
    Gtk.main()
    app.unload_kwin()
