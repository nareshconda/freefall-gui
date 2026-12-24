#!/usr/bin/env python3
"""Freefall GUI for Linux (KDE Plasma on Wayland).

Freefall's own Linux client is command-line only and refuses "drive" mode, so it can plan and point but not
control the whole desktop. This is a graphical client for the same Freefall brain:

  browser window / Jarvis  <-- HTTP + live events -->  this program  <-- WebSocket -->  freefall serve  -->  Ollama
                                                           |
                                                           +--> control.py (wayland-pc-agent): pointer, keyboard, apps

It starts the brain itself with a one-time owner token, so no other program on the PC can drive through it.
Everything stays on this computer unless you choose to listen on the LAN (FREEFALL_GUI_BIND).
"""
import asyncio
import base64
import contextlib
import difflib
import fcntl
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from PIL import Image, ImageChops, ImageDraw, ImageFont
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from websockets.asyncio.client import connect

try:
    from freefall.commands import Command, parse_line, quote
except ImportError:
    Command = parse_line = quote = None

HERE = Path(__file__).resolve().parent
CONF = Path(os.environ.get("FREEFALL_GUI_CONFIG", "~/.config/freefall-gui")).expanduser()
STATE = Path(os.environ.get("FREEFALL_GUI_STATE", "~/.local/state/freefall-gui")).expanduser()
BIND = os.environ.get("FREEFALL_GUI_BIND", "127.0.0.1")
PORT = int(os.environ.get("FREEFALL_GUI_PORT", "8790"))
BRAIN_PORT = int(os.environ.get("FREEFALL_GUI_BRAIN_PORT", "8791"))   # not 8765: wayland-pc-agent uses that
TOKEN = os.environ.get("FREEFALL_GUI_TOKEN", "")
VERSION = "0.1.0"
# Desktop control is built in (control.py). The tests set WCU_URL to use a stand-in instead.
WCU_URL = os.environ.get("WCU_URL", "").rstrip("/")
WCU_TOKEN = os.environ.get("WCU_TOKEN", "") if WCU_URL else secrets.token_urlsafe(32)
SYSTEM_PYTHON = os.environ.get("FREEFALL_GUI_SYSTEM_PYTHON", "/usr/bin/python3")     # has evdev and the accessibility library
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
FREEFALL = os.environ.get("FREEFALL_BIN") or str(Path(sys.executable).parent / "freefall")
WINDOW_TITLE = "Freefall Desktop"
MODES = ("dry-run", "guide", "drive")
HEADER = struct.Struct(">BdI")          # kind, client time, sequence: the brain's media header
POINT_LIMIT = 3.0                       # average miss, in % of the screen, allowed for full control

DEFAULTS = {"model": "qwen4:35b-a3b", "mode": "dry-run", "max_width": 1280, "num_ctx": 16384, "screen": "auto",
            "hide_window": True, "pointing": {}, "style": "mouse", "ask": "risky", "version": 2}
MAX_SECONDS = 600                       # and its two minutes, too
MAX_TURNS = 30                          # Freefall's own limit of 10 is too short for smaller local models
SHOT = Path(os.environ.get("FREEFALL_GUI_SHOT") or HERE / "ffgui-shot")     # built from shot.c by install.sh


def log(text):
    print(time.strftime("%H:%M:%S"), text, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- settings
class Settings(dict):
    def __init__(self):
        super().__init__(DEFAULTS)
        self.path = CONF / "settings.json"
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads(self.path.read_text())
            if saved.get("version") != 2 and saved.get("screen") == "all":
                saved["screen"] = "auto"        # all monitors in one picture leaves too little detail to work with
            self.update({k: v for k, v in saved.items() if k in DEFAULTS}, version=2)
        self["mode"] = "dry-run"        # always start safe

    def save(self):
        CONF.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(self), indent=2))
        tmp.replace(self.path)


def guess_space(model):
    """Newer Qwen vision models point on a 0-1000 grid. Only a starting guess: the pointing test decides."""
    name = model.lower().rsplit("/", 1)[-1]
    return "norm1000" if re.match(r"(qwen3-vl|qwen3\.[5-9]|qwen[4-9]|holo-?3|gemini)", name) else "pixels"


def variant_name(model, num_ctx):
    return "freefall-" + re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-") + f":{num_ctx // 1024}k"


# ---------------------------------------------------------------- the desktop (through wayland-pc-agent)
KEYS = {"return": "enter", "delete": "backspace", "forwarddelete": "delete", "option": "alt", "control": "ctrl",
        "cmd": "super", "escape": "esc", "rightshift": "shift", "rightcontrol": "rightctrl", "rightoption": "altgr",
        "rightcmd": "super", "=": "=", "+": "="}


# accessibility role on Linux -> the name Freefall's safety check knows
ROLES = {"entry": "textfield", "text": "textfield", "password text": "securetextfield", "push button": "button",
         "combo box": "combobox"}
BROWSERS = ("firefox", "vivaldi", "chrome", "google chrome", "chromium", "brave", "zen", "librewolf")
ROUTINE = ("risk ", "the focused element is")        # reasons that only mean: can't tell what this lands on


class Desktop:
    def __init__(self):
        self.http = httpx.AsyncClient(timeout=60, trust_env=False)
        self.geometry = None
        self.auto = None                # with "auto": the monitor being worked on
        self.shot_error = None

    async def run(self, action, **args):
        try:
            r = await self.http.post(f"{WCU_URL}/run", json={"action": action, "args": args},
                                     headers={"Authorization": f"Bearer {WCU_TOKEN}"})
            if r.status_code in (401, 403):
                return {"ok": False, "stderr": "Desktop control refused the request"}
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            return {"ok": False, "stderr": f"Desktop control isn't answering ({type(e).__name__}). See {STATE / 'control.log'}"}

    async def refresh(self):
        r = await self.run("screen_info")
        if r.get("ok") and r.get("geometry", {}).get("w"):
            self.geometry = r["geometry"]
        return r

    def region(self, screen):
        """[x, y, w, h] in desktop points of the chosen monitor, or of the whole desktop."""
        g = self.geometry or {"x": 0, "y": 0, "w": 1920, "h": 1080, "outputs": []}
        screen = self.auto if screen == "auto" else screen
        for o in g.get("outputs", []):
            if o["name"] == screen:
                return [o["x"], o["y"], o["w"], o["h"]]
        return [g["x"], g["y"], g["w"], g["h"]]

    def look_at(self, point):
        """With "auto", work on the monitor that holds this point. True when that is another one than before."""
        for o in (self.geometry or {}).get("outputs", []):
            if point and o["x"] <= point[0] < o["x"] + o["w"] and o["y"] <= point[1] < o["y"] + o["h"]:
                changed, self.auto = o["name"] != self.auto, o["name"]
                return changed
        return False

    @staticmethod
    async def kdotool(*args):
        if not shutil.which("kdotool"):
            return ""
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            p = await asyncio.create_subprocess_exec("kdotool", *args, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL)
            return (await asyncio.wait_for(p.communicate(), 2))[0].decode()
        return ""

    async def pointer(self):
        m = re.search(r"x:\s*(-?\d+(?:\.\d+)?)\D+?y:\s*(-?\d+(?:\.\d+)?)", await self.kdotool("getmouselocation"))
        return (float(m[1]), float(m[2])) if m else None

    async def active_centre(self):
        """The middle of the window you, or Freefall, are working in."""
        out = await self.kdotool("getactivewindow", "getwindowgeometry")
        p = re.search(r"Position:\s*(-?[\d.]+),\s*(-?[\d.]+)", out)
        z = re.search(r"Geometry:\s*([\d.]+)x([\d.]+)", out)
        return (float(p[1]) + float(z[1]) / 2, float(p[2]) + float(z[2]) / 2) if p and z else None

    async def kwin_shot(self, area):
        """Just this area, straight from KWin, or None if it refuses."""
        def work():
            with subprocess.Popen([str(SHOT), *(str(round(v)) for v in area)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as p:
                words = p.stderr.read().decode(errors="replace").split()        # size first, then the pixels
                if len(words) != 4 or not all(v.isdigit() for v in words):
                    raise RuntimeError(" ".join(words)[:200] or "no answer")
                pixels = p.stdout.read(int(words[1]) * int(words[2]))
            w, h, stride, form = map(int, words)
            order = {4: "BGRX", 5: "BGRX", 6: "BGRX", 16: "RGBX", 17: "RGBX", 18: "RGBX"}.get(form)     # QImage formats
            if order is None or len(pixels) < stride * h:
                raise RuntimeError(f"unexpected picture (format {form}, {len(pixels)} bytes)")
            return Image.frombuffer("RGB", (w, h), pixels, "raw", order, stride, 1)
        try:
            shot = await asyncio.to_thread(work)
            self.shot_error = None
            return shot
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
            if str(e) != self.shot_error:
                self.shot_error = str(e)
                log(f"KWin's direct screenshot failed, using Spectacle (it can block your own screenshots): {e}")
            return None

    async def screenshot(self, area):
        """(picture, the desktop area it shows). Without wcu's red click marker: it would look like a screen change."""
        if SHOT.exists() and (shot := await self.kwin_shot(area)):
            return shot, area
        whole = self.region("all")
        if shutil.which("spectacle") and os.environ.get("FREEFALL_GUI_CAPTURE") != "wcu":
            await asyncio.sleep(1)              # Spectacle runs one copy at a time: leave room for yours
            fd, path = tempfile.mkstemp(prefix="ffgui-", suffix=".png")
            os.close(fd)
            try:
                p = await asyncio.create_subprocess_exec("spectacle", "-b", "-n", "-f", "-o", path,
                                                         stdout=asyncio.subprocess.DEVNULL,
                                                         stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(p.wait(), 15)
                except asyncio.TimeoutError:
                    p.kill()
                if os.path.getsize(path) > 1000:
                    return await asyncio.to_thread(lambda: Image.open(path).convert("RGB")), whole
            finally:
                with contextlib.suppress(OSError):
                    os.remove(path)
        r = await self.run("screen_capture", max_side=3840)
        if not r.get("image_b64"):
            raise RuntimeError(r.get("stderr") or r.get("error") or "the screen capture failed")
        return Image.open(io.BytesIO(base64.b64decode(r["image_b64"]))).convert("RGB"), whole


class Glider:
    """Moves the real pointer along a smooth curve, like a hand, through a virtual absolute pointer (/dev/uinput).
    Desktop control still makes the click and checks the exact spot; without uinput the pointer simply jumps."""

    def __init__(self):
        self.fd = None
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            log(f"no smooth pointer movement: {e}")
            return
        try:
            for request, codes in ((0x40045564, (1, 2, 3)), (0x40045565, (0x110, 0x111, 0x112)), (0x40045566, (6, 8)),
                                   (0x40045567, (0, 1))):                       # event types, buttons, wheels, X and Y
                for code in codes:
                    fcntl.ioctl(fd, request, code)
            for axis in (0, 1):
                fcntl.ioctl(fd, 0x401C5504, struct.pack("H2x6i", axis, 0, 0, 32767, 0, 0, 0))
            fcntl.ioctl(fd, 0x405C5503, struct.pack("4H80sI", 3, 0x1234, 0x5679, 1, b"wcu-freefall-glide", 0))
            fcntl.ioctl(fd, 0x5501)
            self.fd = fd
        except OSError as e:
            os.close(fd)
            log(f"no smooth pointer movement: {e}")

    @staticmethod
    def path(a, b):
        """Points from a to b: a gentle arc, eased at both ends, 120 a second."""
        d = math.hypot(b[0] - a[0], b[1] - a[1])
        if d < 3:
            return []
        nx, ny = -(b[1] - a[1]) / d, (b[0] - a[0]) / d
        if ny > 0:
            nx, ny = -nx, -ny
        lift = min(90, d * .12)
        c = ((a[0] + b[0]) / 2 + nx * lift, (a[1] + b[1]) / 2 + ny * lift)
        n = max(12, round(120 * min(.8, .22 + d / 2600)))
        out = []
        for i in range(1, n + 1):
            u = i / n
            e = 4 * u ** 3 if u < .5 else 1 - (-2 * u + 2) ** 3 / 2
            out.append(tuple((1 - e) ** 2 * a[k] + 2 * (1 - e) * e * c[k] + e * e * b[k] for k in (0, 1)))
        return out

    async def glide(self, start, target, g, go_on):
        if self.fd is None or not g or not start:
            return
        began, w, h = time.monotonic(), max(1, g["w"] - 1), max(1, g["h"] - 1)
        for i, (x, y) in enumerate(self.path(start, target), 1):
            if not go_on():
                return
            vx = round(max(0, min(w, x - g["x"])) / w * 32767)
            vy = round(max(0, min(h, y - g["y"])) / h * 32767)
            os.write(self.fd, b"".join(struct.pack("llHHi", 0, 0, *ev) for ev in ((3, 0, vx), (3, 1, vy), (0, 0, 0))))
            await asyncio.sleep(max(0, began + i / 120 - time.monotonic()))


def split_args(line):
    verb, _, rest = line.strip().partition(" ")
    return verb.lower(), rest.strip()


def unquote(s):
    s = s.strip()
    if len(s) < 2 or s[0] != '"' or s[-1] != '"':
        raise ValueError("expected quoted text")
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), s[1:-1], flags=re.S)


def tidy(line):
    """The line in one fixed spelling. Freefall accepts loose ones (`open firefox`, `rightclick 5 5`, `write "x"`) and
    passes them on as the model wrote them, so its own parser reads them here too."""
    c = parse_line(line) if parse_line else None
    if not isinstance(c, Command):
        return line
    a = c.args
    if c.verb in ("type", "open", "say", "note", "done", "point"):
        return f"{c.verb} {quote(a['text'])}"
    if c.verb == "click":
        return f"click {a['x']} {a['y']} {a['button']}" + (f" x{a['count']}" if a["count"] > 1 else "")
    if c.verb in ("move", "double", "drag", "scroll", "wait"):
        return " ".join([c.verb, *(str(v) for v in a.values())])
    if c.verb == "press":
        return "press " + "+".join(a["keys"])
    return line


ALIASES = {"vscode": "visual studio code", "vs code": "visual studio code", "files": "dolphin", "file manager": "dolphin",
           "terminal": "konsole", "settings": "system settings", "calculator": "kcalc", "text editor": "kate"}


def find_app(name, apps):
    """The installed app the model most likely meant, or None: `Firefox Browser` -> `firefox`, `vscode` -> ..."""
    name = name.strip().lower()
    for want in (name, ALIASES.get(name)):
        if want in apps:
            return want
        if want and len(want) > 2:
            words = set(want.split())
            near = [a for a in apps if words <= set(re.split(r"[\s\-_.()]+", a)) or set(a.split()) <= words]
            if near:
                return min(near, key=lambda a: abs(len(a) - len(want)))
    return next(iter(difflib.get_close_matches(name, apps, 1, .85)), None)


def plan(line, region, frame):
    """One Freefall command line -> (wcu action, args), or None for lines that send no input."""
    verb, rest = split_args(line)

    def pt(x, y):
        x, y = float(x), float(y)
        if not (0 <= x < frame[0] and 0 <= y < frame[1]):
            raise ValueError("point outside the frame")
        return round(region[0] + (x + .5) * region[2] / frame[0], 1), round(region[1] + (y + .5) * region[3] / frame[1], 1)

    a = [t for t in re.split(r"[\s,]+", rest) if t] if verb not in ("type", "open", "say", "note", "done") else []
    if verb == "move":
        x, y = pt(*a[:2])
        return "move_mouse", {"x": x, "y": y, "coords": "px"}
    if verb in ("click", "double"):
        if a and a[0].startswith("#"):
            raise ValueError("element lines aren't available here; use coordinates")
        x, y = pt(*a[:2])
        button = next((t for t in a[2:] if t in ("left", "right", "middle")), "left")
        count = 2 if verb == "double" else next((int(t[1:]) for t in a[2:] if re.fullmatch(r"x[1-3]", t)), 1)
        return "click", {"x": x, "y": y, "coords": "px", "button": button, "count": count}
    if verb == "drag":
        (x1, y1), (x2, y2) = pt(*a[:2]), pt(*a[2:4])
        return "drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "coords": "px"}
    if verb == "scroll":
        x, y = pt(*a[:2])
        dx, dy = float(a[2]), float(a[3])
        d, amount = (("down" if dy > 0 else "up"), abs(dy)) if abs(dy) >= abs(dx) else (("right" if dx > 0 else "left"), abs(dx))
        return "scroll", {"x": x, "y": y, "coords": "px", "direction": d, "amount": max(1, min(30, round(amount / 120)))}
    if verb == "press":
        if rest.startswith("#"):
            raise ValueError("element lines aren't available here; use coordinates")
        keys = re.sub(r"\s+", "", rest.lower())
        parts = keys[:-2].split("+") + ["+"] if keys.endswith("++") else keys.split("+")
        out = [KEYS.get(k, k) for k in parts]
        if "+" in parts and "shift" not in out:
            out.insert(0, "shift")
        return "key_combo", {"keys": "+".join(out)}
    if verb == "type":
        return "type_text", {"text": unquote(rest)}
    if verb == "open":
        target = unquote(rest)
        if re.match(r"https?://", target, re.I):
            return "open_url", {"url": target}
        return "launch_app", {"app": target}
    if verb == "wait":
        return "wait_ms", {"ms": max(0, min(10000, int(float(a[0]))))}
    if verb in ("say", "done", "note", "task", "inspect", "point"):
        return None
    raise ValueError(f"'{verb}' isn't supported on this desktop yet")


# ---------------------------------------------------------------- Ollama
class Ollama:
    def __init__(self):
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=5), trust_env=False)

    async def sizes(self):
        r = await self.http.get(f"{OLLAMA}/api/tags")
        return {m["name"]: m.get("size", 0) for m in r.json().get("models", [])}

    async def models(self):
        return list(await self.sizes())

    async def ensure(self, model, num_ctx):
        """A copy of `model` with room for Freefall's instructions and a screenshot. It shares the weights on
        disk. Without it Ollama gives cards under 24 GB a 4K context, and the prompt is silently cut."""
        name = variant_name(model, num_ctx)
        have = await self.models()
        if name in have:
            return name
        if model not in have and f"{model}:latest" not in have:
            raise RuntimeError(f"{model} isn't installed in Ollama. Run: ollama pull {model}")
        r = await self.http.post(f"{OLLAMA}/api/create",
                                 json={"model": name, "from": model, "parameters": {"num_ctx": num_ctx}, "stream": False})
        if r.status_code != 200 or r.json().get("error"):
            raise RuntimeError(f"Ollama couldn't prepare {model}: {r.text[:200]}")
        return name

    async def ask(self, model, prompt, image):
        r = await self.http.post(f"{OLLAMA}/v1/chat/completions", json={
            "model": model, "temperature": 0, "max_tokens": 60, "reasoning_effort": "none", "think": False,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}},
                {"type": "text", "text": prompt}]}]})
        if r.status_code != 200:
            raise RuntimeError(f"Ollama: {r.text[:200]}")
        return r.json()["choices"][0]["message"].get("content") or ""

    async def unload(self):
        """Give the GPU memory back. Only Freefall's own copies: another program may be using the rest."""
        with contextlib.suppress(httpx.HTTPError, ValueError, KeyError):
            for m in await self.loaded():
                if m["name"].startswith("freefall-"):
                    await self.http.post(f"{OLLAMA}/api/generate", json={"model": m["name"], "keep_alive": 0}, timeout=5)

    async def loaded(self):
        r = await self.http.get(f"{OLLAMA}/api/ps", timeout=5)
        return [{"name": m["name"], "gb": round(m.get("size", 0) / 1e9, 1),
                 "gpu": round(100 * m.get("size_vram", 0) / max(1, m.get("size", 1)))} for m in r.json().get("models", [])]


TARGETS = [("Save", 1130, 640), ("Search", 180, 110), ("Upload", 1010, 170), ("Archive", 330, 590)]


def pointing_image():
    """A plain fake screen with labelled buttons at known places."""
    im = Image.new("RGB", (1280, 720), "#e9edf2")
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.load_default(20)
    except TypeError:
        font = ImageFont.load_default()
    for (name, x, y), colour in zip(TARGETS, ("#1f6feb", "#2da44e", "#8250df", "#bf3989")):
        d.rounded_rectangle((x - 60, y - 22, x + 60, y + 22), 8, fill=colour)
        d.text((x, y), name, fill="white", font=font, anchor="mm")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode()


async def pointing_test(ollama, model, progress):
    """Ask the model to click known buttons, writing coordinates both ways. Returns the better way and its miss."""
    img, results = pointing_image(), {}
    for space, how in (("norm1000", "a 0-1000 grid over the image: 0 0 is top-left, 1000 1000 is bottom-right"),
                       ("pixels", "image pixels: the image is 1280 wide and 720 high, 0 0 is top-left")):
        misses = []
        for name, x, y in TARGETS:
            progress(f"Pointing test ({space}): {name}")
            text = await ollama.ask(model, f"Coordinates are on {how}. Reply with exactly one line, `click X Y`, for "
                                           f"the centre of the \"{name}\" button. Nothing else.", img)
            m = re.search(r"(-?\d+(?:\.\d+)?)[\s,]+(-?\d+(?:\.\d+)?)", text)
            if not m:
                misses.append(100.0)
                continue
            px, py = float(m[1]), float(m[2])
            if space == "norm1000":
                px, py = px * 1.28, py * .72
            misses.append(min(100.0, 100 * math.hypot(px - x, py - y) / math.hypot(1280, 720)))
        results[space] = round(sum(misses) / len(misses), 2)
    best = min(results, key=results.get)
    return {"space": best, "miss": results[best], "ok": results[best] <= POINT_LIMIT, "all": results}


# ---------------------------------------------------------------- the client itself
class App:
    def __init__(self):
        self.settings, self.desktop, self.ollama = Settings(), Desktop(), Ollama()
        self.glider = Glider()
        self.browser = self.follow_job = None
        self.redos = 0
        self.opened, self.trail = set(), []             # this task's links, and its steps in order
        self.companions = 0                   # floating companions connected: they ask and show, so no notifications
        self.listeners, self.history = set(), []
        self.ws = self.proc = self.session = None
        self.owner = ""
        self.t0 = time.monotonic()
        self.seq = 0
        self.frames = {}                      # seq -> (region, size): where a frame's pixels are on the desktop
        self.last_jpeg, self.last_small = b"", None
        self.busy, self.task, self.label = False, None, "Starting"
        self.confirm, self.confirm_proc = None, None
        self.notes = {"brain": "starting", "desktop": "unknown", "ollama": "unknown", "escape": "off"}
        self.model_name, self.setup = "", None
        self.stopped_at, self.focus_job, self.routine_ok = -1.0, None, False
        self.reason = ""
        self.wake, self.fresh = asyncio.Event(), asyncio.Event()
        self.send_lock, self.act_lock = asyncio.Lock(), asyncio.Lock()
        self.restart = asyncio.Event()

    # ---- events to every open window and to Jarvis
    def emit(self, kind, **data):
        ev = {"type": kind, "t": round(time.time(), 2), **data}
        if kind not in ("frame", "status", "aim"):
            self.history = (self.history + [ev])[-200:]
        for q in list(self.listeners):
            if q.full():
                self.listeners.discard(q)
            else:
                q.put_nowait(ev)

    def status(self):
        point = self.settings["pointing"].get(self.settings["model"])
        return {"label": self.label, "busy": self.busy, "task": self.task, "mode": self.settings["mode"],
                "model": self.settings["model"], "pointing": point, "confirm": self.confirm, "notes": self.notes,
                "setup": self.setup, "screen": self.settings["screen"], "max_width": self.settings["max_width"],
                "hide_window": self.settings["hide_window"], "style": self.settings["style"], "ask": self.settings["ask"],
                "version": VERSION, "outputs": [{k: o[k] for k in ("name", "x", "y", "w", "h")} for o in (self.desktop.geometry or {}).get("outputs", [])],
                "screens": ["auto", "all"] + [o["name"] for o in (self.desktop.geometry or {}).get("outputs", [])]}

    def push_status(self):
        self.emit("status", status=self.status())

    def clock(self):
        return time.monotonic() - self.t0

    def reconnect(self):
        """New mode or model: start a fresh session. Not ready again until the brain answers."""
        self.ws, self.notes["brain"] = None, "starting"
        self.restart.set()

    # ---- talking to the brain
    async def send(self, kind, **data):
        if self.ws is None:
            raise RuntimeError("Freefall's engine isn't connected yet")
        async with self.send_lock:
            await self.ws.send(json.dumps({"type": kind, "id": secrets.token_hex(6), "session": self.session,
                                           "ts": self.clock(), "data": data}))

    async def capture(self):
        """Take a screenshot, send it to the brain, keep it for the preview."""
        captured = self.clock()
        region = self.desktop.region(self.settings["screen"])
        shot, g = await self.desktop.screenshot(region)

        def work():
            sx, sy = shot.width / g[2], shot.height / g[3]
            im = shot
            if region != g:
                im = shot.crop((round((region[0] - g[0]) * sx), round((region[1] - g[1]) * sy),
                                round((region[0] - g[0] + region[2]) * sx), round((region[1] - g[1] + region[3]) * sy)))
            w = min(im.width, self.settings["max_width"])
            im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)
            old, rect = self.last_small, None
            if old is not None and old.size == im.size:
                box = ImageChops.difference(old, im).convert("L").point(lambda v: 255 if v > 12 else 0).getbbox()
                rect = [] if box is None else [box[0], box[1], box[2] - box[0], box[3] - box[1]]
            if rect == [] and self.last_jpeg:
                return old, self.last_jpeg, rect
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            return im, buf.getvalue(), rect if rect is not None else [0, 0, im.width, im.height]

        im, jpeg, rect = await asyncio.to_thread(work)
        self.last_small, self.last_jpeg = im, jpeg
        if self.ws is not None:
            self.seq += 1
            seq = self.seq
            self.frames[seq] = (region, im.size)
            for old in [s for s in self.frames if s < seq - 400]:
                del self.frames[old]
            async with self.send_lock:
                await self.ws.send(HEADER.pack(1, self.clock(), seq) + jpeg)
            await self.send("media.frame.meta", seq=seq, width=im.width, height=im.height, display=1,
                            scale=im.width / region[2], changed_rect=rect, region=region, captured=captured)
        self.fresh.set()
        self.emit("frame", n=self.seq)

    async def capture_loop(self):
        """Frames flow while a task runs; otherwise only when someone asks for a preview."""
        while True:
            if not self.busy:
                self.wake.clear()
                await self.wake.wait()
                self.wake.clear()
            try:
                await self.capture()
            except Exception as e:
                self.emit("error", text=f"Screen capture: {e}")
                await asyncio.sleep(2)
            await asyncio.sleep(.3)

    def circling(self, line):
        """Small models can go A, B, A, B... The engine only notices A, A, A."""
        self.trail.append(line)
        for n in (2, 3):
            last = self.trail[-3 * n:]
            if len(last) == 3 * n and last == last[:n] * 3 and any(split_args(l)[0] in ("click", "double", "open", "type") for l in last):
                self.trail.pop()
                return "going_in_circles"
        return None

    async def redone(self):
        """A step that was already done came up again. The model is told once; the next time the task ends here."""
        self.redos += 1
        if self.redos < 2:
            return False
        await self.stop("Stopped here: these steps were already done")
        return True

    async def switch_to(self, app):
        """If the app already has a window, bring it to the front instead of opening another. None: it has none."""
        want = app.strip().lower()
        r = await self.desktop.run("list_windows")
        windows = r.get("windows") or []
        want = find_app(want, sorted({w["name"].lower().split(" \u2014 ")[-1].split(" - ")[-1].strip() for w in windows})) if windows else None
        mine = [w for w in windows if want and w["name"].lower().endswith(want)]
        if not mine:
            return None
        front = ((await self.desktop.run("active_window")).get("window") or {}).get("id")
        if any(w["id"] == front for w in mine):
            again = f"open {want}" in self.opened
            self.opened.add(f"open {want}")
            self.note_browser(want)
            return {"ok": not again, "note": "Already open and in front"}
        r = await self.desktop.run("focus_window", name=mine[0]["name"])
        if not r.get("ok"):
            return None
        self.opened.add(f"open {want}")
        self.note_browser(want)
        if self.settings["screen"] == "auto":
            self.follow_job = asyncio.create_task(self.follow())
        return {"ok": True, "note": "Already open: switched to it"}

    def note_browser(self, app):
        self.browser = next((b for b in BROWSERS if b in app.lower()), self.browser)

    async def follow(self):
        """After a step: if the window now in front is on another monitor, work there."""
        await asyncio.sleep(.8)
        if self.busy and self.desktop.look_at(await self.desktop.active_centre()):
            self.last_small = None

    async def results(self, cmd, ok, error=None, observed=None):
        r = {"cmd_id": cmd["cmd_id"], "ok": ok, "at": self.clock(), "observed": observed or {"via": "noop"}}
        if error:
            r["error"] = str(error)[:200]
        await self.send("computer.command.results", results=[r])

    async def act(self, cmd):
        line, mode = tidy(cmd["line"]), cmd.get("mode") or self.settings["mode"]
        region, size = self.frames.get(cmd.get("frame_seq"), (None, None))
        if region is None and self.frames:
            region, size = self.frames[max(self.frames)]
        shown = 'type "…"' if line.startswith("type ") else line
        verb = split_args(line)[0]
        spot = None
        m = re.match(r"\w+\s+(\d+)[\s,]+(\d+)", line)
        if m and size and verb != "wait":
            spot = [round(int(m[1]) / size[0], 4), round(int(m[2]) / size[1], 4)]
        at = [round(region[i] + spot[i] * region[i + 2]) for i in (0, 1)] if spot else None
        try:
            step = plan(line, region or [0, 0, 1, 1], size or (1, 1))
        except (ValueError, IndexError, TypeError) as e:
            self.emit("step", line=shown, ok=False, note=str(e))
            return await self.results(cmd, False, f"bad_command: {e}")
        label = re.search(r'"(.*)"', line) if verb == "point" else None
        if step is not None or verb == "point":
            self.emit("aim", verb=verb, at=at, mode=mode, label=label[1][:120] if label else None)
        if step is None or mode != "drive":
            if at and self.companions:
                await asyncio.sleep(.7)         # let the companion get there before the next step
            self.emit("step", line=shown, ok=True, spot=spot, at=at, mode=mode, note="" if step is None else "planned only")
            return await self.results(cmd, True, observed={"via": "noop" if step is None else "dry-run",
                                                           "planned": [] if step is None else [shown]})
        async with self.act_lock:
            began = self.clock()
            # checked at the last moment: Stop, or a switch away from full control, wins over a queued line
            if self.settings["mode"] != "drive" or not self.busy or cmd.get("_got", 0) < self.stopped_at:
                return await self.results(cmd, False, "stopped by the user")
            action, args = step
            if why := self.circling(line):
                self.emit("step", line=shown, ok=False, at=at, mode=mode, note="It was going round in circles, so this step was skipped")
                if await self.redone():
                    return
                return await self.results(cmd, False, why)
            if action == "launch_app" and (r := await self.switch_to(args["app"])):
                self.emit("step", line=shown, ok=True, mode=mode, note=r["note"])
                if not r["ok"] and await self.redone():
                    return
                await self.results(cmd, r["ok"], None if r["ok"] else f"already_open: {args['app']}", {"via": "hid-events"})
                if r["ok"]:
                    self.focus_job = asyncio.create_task(self.report_focus(cmd["cmd_id"]))
                return
            if action == "open_url" and args["url"] in self.opened:
                self.emit("step", line=shown, ok=True, mode=mode, note="Already open, so not opened again")
                if await self.redone():
                    return
                return await self.results(cmd, False, "already_open: this page")
            if action == "open_url" and self.browser:
                args["browser"] = self.browser          # the one the task opened, not the default one
            to = (args.get("x", args.get("x1")), args.get("y", args.get("y1")))
            if to[0] is not None:
                if self.glider.fd is not None:
                    await self.glider.glide(await self.desktop.pointer(), to, self.desktop.geometry, lambda: self.busy)
                if not self.busy:
                    return await self.results(cmd, False, "stopped by the user")
            if action == "wait_ms":
                await asyncio.sleep(args["ms"] / 1000)
                r = {"ok": True}
            else:
                r = await self.desktop.run(action, **args)
                if action == "launch_app" and not r.get("ok") and r.get("apps"):
                    if app := find_app(args["app"], r["apps"]):
                        args["app"] = app
                        r = await self.desktop.run(action, **args)
                    else:
                        r = {"error": f"open_not_found: no app called {args['app']!r} is installed"}
        ok = bool(r.get("ok"))
        note = "" if ok else (r.get("stderr") or r.get("error") or "failed")
        self.emit("step", line=shown, ok=ok, spot=spot, at=at, mode=mode, note=note[:200], ms=round((self.clock() - began) * 1000))
        await self.results(cmd, ok, note or None, {"via": "hid-events"})
        if ok and action != "wait_ms":
            self.redos = 0                              # something new happened
        if ok and action == "launch_app":
            self.opened.add(f"open {args['app'].strip().lower()}")
        if ok and action == "open_url":
            self.opened.add(args["url"])
        if ok and action == "launch_app" and any(b in args["app"].lower() for b in BROWSERS):
            self.note_browser(args["app"])
        if ok and self.settings["screen"] == "auto" and action in ("click", "key_combo", "launch_app", "open_url"):
            if self.follow_job:
                self.follow_job.cancel()
            self.follow_job = asyncio.create_task(self.follow())
        if action in ("click", "key_combo", "type_text", "launch_app", "open_url") and self.busy:
            if self.focus_job:
                self.focus_job.cancel()
            self.focus_job = asyncio.create_task(self.report_focus(cmd["cmd_id"]))

    async def report_focus(self, after=None):
        """Tell the safety check which field has the keyboard, so it needn't ask before typing into a normal one."""
        await asyncio.sleep(1.3)                # the brain ignores a report sooner than 1.2 s after the input
        r = await self.desktop.run("ui_tree")
        el = next((e for e in reversed(r.get("elements") or []) if e.get("focused")), None) if r.get("ok") else None
        if el and self.busy and self.ws is not None:
            focus = {"role": ROLES.get(el["role"], el["role"].replace(" ", "")), "title": el.get("name", "")}
            if after:
                focus["after_cmd"] = after
            await self.send("client.state", held=[], frontmost_app=None, pointer={"x": 0, "y": 0}, drive_consent=True,
                            ax_focus=focus)

    async def commands(self, queue):
        while True:
            cmd = await queue.get()
            try:
                await self.act(cmd)
            except Exception as e:
                log(f"command failed: {type(e).__name__}: {e}")
                with contextlib.suppress(Exception):
                    await self.results(cmd, False, "client error")

    async def handle(self, ev, queue):
        kind, d = ev["type"], ev.get("data") or {}
        if kind == "computer.commands":
            for c in d["cmds"]:
                queue.put_nowait({**c, "frame_seq": c.get("frame_seq", d.get("frame_seq")), "_got": self.clock()})
        elif kind == "computer.label.updated":
            self.label = d["label"]
            self.push_status()
        elif kind == "say":
            self.emit("say", text=d["text"])
        elif kind == "error":
            self.emit("error", text=d["message"], code=d.get("code"))
            if self.busy and self.task and self.task["id"] is None:      # refused before it became a task
                self.busy, self.task = False, None
                await self.window("restore")
                self.push_status()
        elif kind == "confirm.request":
            # "Don't ask again in this task" covers only questions asked because the engine can't see what a step lands
            # on. Passwords, payments, signatures, closing things and a button named Send or Delete still ask.
            why, self.reason = self.reason, ""
            routine = why.startswith(ROUTINE) and "always asks" not in d["summary"]
            if routine and self.routine_ok:
                return await self.send("confirm.reply", confirm_id=d["confirm_id"], approved=True)
            self.confirm = {"id": d["confirm_id"], "summary": d["summary"], "rest": routine,
                            "until": round(time.time() + d["countdown_s"], 1)}
            self.emit("confirm", **self.confirm)
            self.push_status()
            asyncio.create_task(self.ask_desktop(dict(self.confirm), d["countdown_s"]))
        elif kind == "computer.safety.finished" and d.get("outcome") == "confirm":
            self.reason = d.get("reason") or ""         # the question itself comes right after this
        elif kind == "computer.safety.finished" and d.get("outcome") == "block":
            self.emit("step", line="blocked by the safety check", ok=False, note=d.get("reason") or "")
        elif kind == "task.updated":
            state = d["state"]
            if state in ("active", "queued"):
                if state == "active":
                    self.task = {"id": d["task_id"], "title": d["title"], "state": state}
                    self.busy = True
                    self.wake.set()
            elif self.task and self.task["id"] == d["task_id"] and self.busy:
                self.task["state"] = state
                self.busy = False
                self.clear_confirm()
                self.emit("finished", state=state, title=d["title"])
                asyncio.create_task(self.window("restore"))
            self.push_status()

    # ---- confirmations: in the window, in Jarvis, and as a desktop notification (which steals no focus)
    async def ask_desktop(self, c, seconds):
        if self.companions or not shutil.which("notify-send"):
            await asyncio.sleep(seconds)
            if self.confirm and self.confirm["id"] == c["id"]:
                self.clear_confirm()
                self.push_status()
            return
        try:
            p = self.confirm_proc = await asyncio.create_subprocess_exec(
                "notify-send", "--app-name=Freefall", "--urgency=critical", "--wait", "--action=yes=Allow",
                "--action=no=Refuse", "Freefall wants to continue", c["summary"][:300],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), seconds + 1)
            answer = out.decode().strip()
            if answer in ("yes", "no"):
                await self.reply(c["id"], answer == "yes")
        except (asyncio.TimeoutError, OSError):
            pass
        if self.confirm and self.confirm["id"] == c["id"] and time.time() >= c["until"]:
            self.clear_confirm()
            self.push_status()

    def clear_confirm(self):
        self.confirm = None
        p, self.confirm_proc = self.confirm_proc, None
        if p is not None and p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.terminate()

    async def reply(self, cid, approved, rest=False):
        if not self.confirm or self.confirm["id"] != cid:
            return False
        if approved and rest and self.confirm["rest"]:
            self.routine_ok = True
        self.clear_confirm()
        await self.send("confirm.reply", confirm_id=cid, approved=bool(approved))
        self.emit("answered", approved=bool(approved))
        self.push_status()
        return True

    # ---- what the user can do
    async def start(self, text):
        text = text.strip()
        if not text:
            raise RuntimeError("Type what you want done first")
        if len(text) > 4000:
            raise RuntimeError("That request is too long (4,000 characters at most)")
        if self.setup:
            raise RuntimeError(f"Still getting ready: {self.setup}")
        if self.busy:
            raise RuntimeError("Freefall is already working. Stop it first")
        if self.ws is None:
            raise RuntimeError("Freefall's engine isn't connected yet")
        mode = self.settings["mode"]
        if mode == "drive":
            r = await self.desktop.refresh()
            if not r.get("ok"):
                raise RuntimeError(r.get("stderr") or r.get("error") or "Desktop control isn't ready")
            if not (self.settings["pointing"].get(self.settings["model"]) or {}).get("ok"):
                raise RuntimeError("Run the pointing test for this model before giving it full control")
        if self.settings["screen"] == "auto":
            self.desktop.look_at(await self.desktop.pointer() or await self.desktop.active_centre())
            self.last_small = None
        self.routine_ok, self.browser = False, None
        self.opened, self.trail, self.redos = set(), [], 0
        self.busy, self.task = True, {"id": None, "title": text, "state": "starting"}
        self.emit("task", text=text, mode=mode)
        self.push_status()
        try:
            if mode != "guide":
                await self.window("hide")
                await asyncio.sleep(.6 if self.settings["hide_window"] else 0)
            self.fresh.clear()
            self.wake.set()
            await asyncio.wait_for(self.fresh.wait(), 20)       # the brain needs a frame that shows the screen now
            await self.send("client.state", held=[], frontmost_app=None, pointer={"x": 0, "y": 0},
                            drive_consent=mode == "drive")
            await self.send("input.text.append", text=text)
            if mode == "drive":
                self.focus_job = asyncio.create_task(self.report_focus())
        except Exception as e:
            self.busy, self.task = False, None
            await self.window("restore")
            self.push_status()
            raise RuntimeError("The screen capture didn't work, so nothing was started" if isinstance(e, asyncio.TimeoutError)
                               else str(e)) from e

    async def stop(self, why="Stopped"):
        self.stopped_at = self.clock()
        was, self.busy = self.busy, False
        self.clear_confirm()
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.send("computer.input.nack", scope="escape", cmd_ids=[], released=[])
        if was:
            if self.task:
                self.task["state"] = "stopped"
            self.emit("finished", state="stopped", title=why)
            await self.window("restore")
        self.push_status()

    async def change(self, **new):
        if self.busy:
            raise RuntimeError("Stop the current task before changing settings")
        if new.get("mode") not in (None, *MODES):
            raise RuntimeError("Unknown mode")
        if "max_width" in new:
            new["max_width"] = max(640, min(2560, int(new["max_width"])))
        if "screen" in new and new["screen"] not in self.status()["screens"]:
            raise RuntimeError("That monitor isn't connected")
        if new.get("style") not in (None, "mouse", "links"):
            raise RuntimeError("Unknown way of working")
        if new.get("ask") not in (None, "risky", "sensitive"):
            raise RuntimeError("Unknown choice")
        before = dict(self.settings)
        self.settings.update({k: v for k, v in new.items() if k in ("mode", "model", "max_width", "screen", "hide_window", "style", "ask")})
        self.settings.save()
        if any(before[k] != self.settings[k] for k in ("mode", "model", "style", "ask")):
            self.reconnect()
        self.last_small = None
        self.wake.set()
        self.push_status()

    async def test_pointing(self):
        if self.busy or self.setup:
            raise RuntimeError("Wait for the current work to finish first")
        model = self.settings["model"]

        def progress(text):
            self.setup = text
            self.push_status()
        try:
            progress("Loading the model (the first time can take a few minutes)")
            name = await self.ollama.ensure(model, self.settings["num_ctx"])
            result = await pointing_test(self.ollama, name, progress)
            self.settings["pointing"][model] = result
            self.settings.save()
            self.emit("pointing", **result)
        finally:
            self.setup = None
            self.reconnect()
            self.push_status()
        return result

    async def window(self, what):
        """Get our own window out of the way while Freefall works, and bring it back afterwards."""
        if not self.settings["hide_window"] or not shutil.which("kdotool"):
            return
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            p = await asyncio.create_subprocess_exec(
                "kdotool", "search", "--name", WINDOW_TITLE, "windowminimize" if what == "hide" else "windowactivate",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(p.wait(), 4)

    # ---- Esc twice, read from the real keyboards only (never from the agent's virtual one)
    def watch_escape(self):
        loop, last, opened = asyncio.get_running_loop(), [0.0], 0
        size = struct.calcsize("llHHi")
        try:
            blocks = Path("/proc/bus/input/devices").read_text().split("\n\n")
        except OSError:
            blocks = []
        for b in blocks:
            name = (re.search(r'N: Name="(.*)"', b) or [None, ""])[1]
            ev = re.search(r"H: Handlers=.*\bkbd\b.*?(event\d+)|H: Handlers=.*?(event\d+).*\bkbd\b", b)
            if not ev or re.search(r"ydotool|wcu|virtual", name, re.I):
                continue
            try:
                fd = os.open(f"/dev/input/{ev[1] or ev[2]}", os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue

            def ready(fd=fd):
                try:
                    data = os.read(fd, size * 64)
                except BlockingIOError:
                    return
                except OSError:
                    loop.remove_reader(fd)
                    os.close(fd)
                    return
                for i in range(0, len(data) - size + 1, size):
                    _, _, etype, code, value = struct.unpack_from("llHHi", data, i)
                    if etype == 1 and value == 1:                     # a key went down
                        if code != 1:
                            last[0] = 0.0
                        elif time.monotonic() - last[0] < 1.0:
                            last[0] = 0.0
                            if self.busy:
                                asyncio.ensure_future(self.stop("Stopped with Esc twice"))
                        else:
                            last[0] = time.monotonic()
            loop.add_reader(fd, ready)
            opened += 1
        self.notes["escape"] = "on" if opened else "off"

    # ---- the brain process
    def write_brain_config(self, model):
        point = self.settings["pointing"].get(self.settings["model"]) or {}
        STATE.mkdir(parents=True, exist_ok=True)
        path = STATE / "freefall.toml"
        q = json.dumps
        path.write_text(f"provider = {q('ollama:' + model)}\ndecider = \"local\"\nmax_turns = {MAX_TURNS}\nmax_seconds = {MAX_SECONDS}\nstt = \"off\"\n"
                        f"coordinate_space = {q(point.get('space') or guess_space(self.settings['model']))}\n"
                        f"data_dir = {q(str(STATE / 'data'))}\n\n[base_urls]\nollama = {q(OLLAMA + '/v1')}\n")
        return path

    async def kill_brain(self):
        p, self.proc = self.proc, None
        if p is not None and p.returncode is None:
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 5)
            except asyncio.TimeoutError:
                p.kill()

    async def supervise(self):
        while True:
            self.restart.clear()
            try:
                self.setup = None
                self.notes["ollama"] = "ok"
                try:
                    self.model_name = await self.ollama.ensure(self.settings["model"], self.settings["num_ctx"])
                except httpx.HTTPError:
                    raise RuntimeError(f"Ollama isn't answering at {OLLAMA}. Start it with: sudo systemctl start ollama")
                await self.run_session(self.model_name)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                text = str(e) or type(e).__name__
                if "Ollama" in text:
                    self.notes["ollama"] = text
                self.notes["brain"] = text
                self.label = "Not ready"
                log(text)
                self.push_status()
            finally:
                self.ws = None
                if self.busy:
                    self.busy = False
                    self.emit("finished", state="stopped", title="Freefall's engine restarted")
                await self.kill_brain()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.restart.wait(), 5)

    async def run_session(self, model):
        self.owner = secrets.token_hex(32)
        STATE.mkdir(parents=True, exist_ok=True)
        with open(STATE / "brain.log", "ab") as out:
            self.proc = await asyncio.create_subprocess_exec(
                str(Path(FREEFALL).parent / "python"), str(HERE / "engine.py"), "serve", "--host", "127.0.0.1", "--port", str(BRAIN_PORT), "--config",
                str(self.write_brain_config(model)), "--only-named-hosted", stdout=out, stderr=out,
                env={**{k: v for k, v in os.environ.items() if k not in ("WCU_TOKEN", "FREEFALL_GUI_TOKEN")},
                     "FREEFALL_OWNER_TOKEN": self.owner, "FREEFALL_GUI_STYLE": self.settings["style"]})
        url = f"ws://127.0.0.1:{BRAIN_PORT}/v1/session"
        for _ in range(150):
            if self.proc.returncode is not None:
                raise RuntimeError(f"Freefall's engine stopped at start-up. See {STATE / 'brain.log'}")
            try:
                ws = await connect(url, max_size=16 << 20, proxy=None, ping_interval=None)
                break
            except OSError:
                await asyncio.sleep(.2)
        else:
            raise RuntimeError("Freefall's engine didn't start listening")
        async with ws:
            nonce, mode = secrets.token_hex(16), self.settings["mode"]
            await self.desktop.refresh()
            r = self.desktop.region(self.settings["screen"])

            def proof(role):
                return hmac.new(self.owner.encode(), f"freefall owner {role}\n{nonce}".encode(), hashlib.sha256).hexdigest()
            self.t0, self.seq, self.frames, self.last_small = time.monotonic(), 0, {}, None
            self.stopped_at = -1.0
            await ws.send(json.dumps({"type": "session.create", "id": "create", "session": None, "ts": 0.0, "data": {
                "client": f"freefall-gui/{VERSION}", "modes": list(MODES), "mode": mode, "input_backend": "wcu",
                "platform": "linux", "capture": "screen", "capabilities": [], "drive_consent": mode == "drive",
                "confirmations": self.settings["ask"] == "risky",
                "displays": [{"id": 1, "width_pt": r[2], "height_pt": r[3], "scale": 1, "origin": r[:2]}],
                "owner_nonce": nonce, "owner_proof": proof("app")}}))
            queue, worker, recv, waiter = asyncio.Queue(), None, None, asyncio.create_task(self.restart.wait())
            try:
                worker = asyncio.create_task(self.commands(queue))
                while True:
                    recv = asyncio.create_task(ws.recv())
                    done, _ = await asyncio.wait({recv, waiter}, return_when=asyncio.FIRST_COMPLETED)
                    if waiter in done:
                        return
                    msg = recv.result()
                    if isinstance(msg, bytes):
                        continue
                    ev = json.loads(msg)
                    if ev["type"] == "session.created":
                        if not hmac.compare_digest(ev["data"].get("owner_proof") or "", proof("brain")):
                            raise RuntimeError(f"Another program answered on port {BRAIN_PORT}; nothing was sent to it")
                        self.session, self.ws = ev["data"]["session"], ws
                        self.notes["brain"] = "ok"
                        self.wake.set()
                        self.push_status()
                    elif self.ws is not None:
                        await self.handle(ev, queue)
                    elif ev["type"] == "error":
                        raise RuntimeError(f"Freefall's engine refused the session: {ev['data'].get('message')}")
            finally:
                self.ws = None
                for t in filter(None, (waiter, worker, recv, self.focus_job)):
                    t.cancel()

    async def run_control(self):
        """Keeps the built-in desktop control running, on a free local port and with this run's own token."""
        global WCU_URL
        if WCU_URL:
            return
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        WCU_URL = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WCU_", "AGENT_", "JARVIS_", "FREEFALL_"))}
        env.update(WCU_TOKEN=WCU_TOKEN, WCU_BIND="127.0.0.1", WCU_PORT=str(port), WCU_SHOW_TERMINAL="0",
                   WCU_STATE_DIR=str(STATE / "control"), PYTHONUNBUFFERED="1")
        STATE.mkdir(parents=True, exist_ok=True)
        while True:
            with open(STATE / "control.log", "wb") as out:
                p = await asyncio.create_subprocess_exec(SYSTEM_PYTHON, str(HERE / "control.py"), env=env, stdout=out, stderr=out)
            try:
                await p.wait()
            finally:
                if p.returncode is None:
                    p.terminate()
            log(f"desktop control stopped (code {p.returncode}), starting it again")
            await asyncio.sleep(3)

    async def watch_desktop(self):
        began = time.monotonic()
        while True:
            r = await self.desktop.refresh() if WCU_URL and not self.busy else {"ok": bool(WCU_URL)}
            note = "ok" if r.get("ok") else (r.get("stderr") or r.get("error") or "not ready")
            if note != "ok" and time.monotonic() - began < 15:
                note = "starting"
            if note != self.notes["desktop"]:
                self.notes["desktop"] = note
                self.push_status()
            await asyncio.sleep(15 if note == "ok" else 1 if note == "starting" else 4)


APP: App


# ---------------------------------------------------------------- HTTP
def authorised(req):
    given = req.headers.get("x-token") or req.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not given and req.method == "GET":
        given = req.query_params.get("token", "")       # images and event streams can't send headers
    return bool(TOKEN) and hmac.compare_digest(given.encode(), TOKEN.encode())


def api(fn):
    async def wrapped(req):
        if not authorised(req):
            return JSONResponse({"ok": False, "error": "bad token"}, 401)
        try:
            body = {}
            if req.method == "POST" and (raw := await req.body()):
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError
            out = await fn(req, body)
            return out if isinstance(out, Response) else JSONResponse({"ok": True, **(out or {})})
        except ValueError:
            return JSONResponse({"ok": False, "error": "That request wasn't understood"}, 400)
        except (RuntimeError, httpx.HTTPError) as e:
            return JSONResponse({"ok": False, "error": str(e) or type(e).__name__}, 409)
    return wrapped


async def page(req):
    return HTMLResponse((HERE / "index.html").read_text("utf-8"),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def health(req):
    return JSONResponse({"ok": True, "app": "freefall-gui"})


@api
async def status(req, body):
    return {"status": APP.status(), "history": APP.history[-80:]}


@api
async def models(req, body):
    sizes = await APP.ollama.sizes()
    names = [m for m in sizes if not m.startswith("freefall-") and "embed" not in m]
    tested = APP.settings["pointing"]
    plain = [m.removesuffix(":latest") for m in names]
    return {"models": plain, "loaded": await APP.ollama.loaded(),
            "details": [{"name": p, "gb": round(sizes[n] / 1e9, 1), "test": tested.get(p) or tested.get(n)} for p, n in zip(plain, names)]}


@api
async def task(req, body):
    if body.get("mode") and body["mode"] != APP.settings["mode"]:
        await APP.change(mode=body["mode"])
        for _ in range(100):                             # the engine reconnects in the new mode
            await asyncio.sleep(.1)
            if APP.ws is not None and not APP.restart.is_set():
                break
    await APP.start(str(body.get("text", "")))
    return {"status": APP.status()}


@api
async def stop(req, body):
    await APP.stop()
    return {}


@api
async def confirm(req, body):
    if not isinstance(body.get("approved"), bool):
        raise ValueError
    if not await APP.reply(str(body.get("id", "")), body["approved"], body.get("rest") is True):
        raise RuntimeError("That question is no longer open")
    return {}


@api
async def settings(req, body):
    await APP.change(**{k: v for k, v in body.items() if k in ("mode", "model", "max_width", "screen", "hide_window", "style", "ask")})
    return {"status": APP.status()}


@api
async def pointing(req, body):
    return {"result": await APP.test_pointing()}


@api
async def look(req, body):
    APP.wake.set()
    return {}


@api
async def frame(req, body):
    if not APP.last_jpeg:
        return Response(status_code=204)
    return Response(APP.last_jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@api
async def events(req, body):
    q = asyncio.Queue(maxsize=500)
    APP.listeners.add(q)
    companion = int(req.query_params.get("companion") == "1")
    APP.companions += companion

    async def stream():
        try:
            yield "retry: 2000\n\ndata: " + json.dumps({"type": "status", "status": APP.status()}) + "\n\n"
            while q in APP.listeners or not q.empty():
                try:
                    yield "data: " + json.dumps(await asyncio.wait_for(q.get(), 15), ensure_ascii=False) + "\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            APP.listeners.discard(q)
            APP.companions -= companion
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@contextlib.asynccontextmanager
async def lifespan(_):
    global APP
    APP = App()
    APP.watch_escape()
    jobs = [asyncio.create_task(c) for c in (APP.run_control(), APP.supervise(), APP.capture_loop(), APP.watch_desktop())]
    try:
        yield
    finally:
        for q in list(APP.listeners):
            APP.listeners.discard(q)
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await APP.kill_brain()
        await APP.ollama.unload()


app = Starlette(lifespan=lifespan, routes=[
    Route("/", page), Route("/health", health), Route("/api/status", status), Route("/api/models", models),
    Route("/api/task", task, methods=["POST"]), Route("/api/stop", stop, methods=["POST"]),
    Route("/api/confirm", confirm, methods=["POST"]), Route("/api/settings", settings, methods=["POST"]),
    Route("/api/pointing", pointing, methods=["POST"]), Route("/api/look", look, methods=["POST"]),
    Route("/api/frame.jpg", frame), Route("/api/events", events)])


if __name__ == "__main__":
    if len(TOKEN) < 16:
        sys.exit("Set FREEFALL_GUI_TOKEN (16 characters or more). install.sh does this for you.")
    uvicorn.run(app, host=BIND, port=PORT, log_level="warning", timeout_graceful_shutdown=2)
