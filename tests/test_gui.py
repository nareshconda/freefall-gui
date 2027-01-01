"""End to end: the real Freefall engine, with stand-ins for Ollama and for wayland-pc-agent."""
import base64, io, json, os, re, socket, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import httpx, pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import freefall_gui as fg  # noqa: E402

TOKEN, WTOKEN = "t" * 24, "wcu-token"


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class World:
    focus = None
    unloaded, fail, windows, real = [], False, [], False
    actions, prompts, created, replies, grid, slow = [], [], [], [], True, 0
    checks, verdicts = [], []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, o, code=200):
        b = json.dumps(o).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self): return json.loads(self.rfile.read(int(self.headers["Content-Length"])))


class Wcu(H):
    def do_POST(self):
        b = self.body(); a, args = b["action"], b["args"]
        if self.headers["Authorization"] != f"Bearer {WTOKEN}": return self.out({}, 401)
        g = {"x": 0, "y": 0, "w": 3840, "h": 1080, "outputs": [{"name": "DP-1", "x": 0, "y": 0, "w": 1920, "h": 1080}, {"name": "HDMI-1", "x": 1920, "y": 0, "w": 1920, "h": 1080}]}
        if a == "screen_info": return self.out({"ok": True, "geometry": g})
        if a == "screen_capture":
            im = Image.new("RGB", (3840, 1080), "#233"); d = ImageDraw.Draw(im)
            d.rectangle((100, 100, 900, 700), fill=("#48c", "#c84", "#4c8")[len(World.actions) % 3])
            buf = io.BytesIO(); im.save(buf, "JPEG"); return self.out({"ok": True, "image_b64": base64.b64encode(buf.getvalue()).decode()})
        if a == "ui_tree": return self.out({"ok": True, "elements": [World.focus] if World.focus else []})
        if World.fail: return self.out({"ok": False, "stderr": "ydotool failed"})
        if a == "launch_app" and args["app"].lower() not in (apps := ["dolphin", "vivaldi", "firefox", "visual studio code"]):
            return self.out({"ok": False, "error": "not in APP_MAP", "apps": apps}, 400)
        if a == "list_windows": return self.out({"ok": True, "windows": World.windows})
        if a == "active_window": return self.out({"ok": True, "window": World.windows[-1] if World.windows else {}})
        if a == "focus_window": World.windows.sort(key=lambda w: w["name"] == args["name"])
        if a == "launch_app" and World.real: World.windows.append({"id": str(len(World.windows)), "name": args["app"].title()})
        if a == "open_url" and World.real: World.windows[-1]["name"] = "Google Search - " + World.windows[-1]["name"].split(" - ")[-1]
        World.actions.append((a, args)); self.out({"ok": True})


class Oll(H):
    def do_GET(self):
        self.out({"models": [{"name": n} for n in ["qwen4:35b-a3b", *World.created]]} if "tags" in self.path else {"models": [{"name": n} for n in ("freefall-qwen4-35b-a3b:16k", "someone-elses:7b")]})
    def do_POST(self):
        b = self.body()
        if self.path == "/api/generate":
            World.unloaded.append(b); return self.out({})
        if self.path == "/api/create":
            World.created.append(b["model"]); World.create = b; return self.out({"status": "success"})
        if not b.get("stream"):
            t = b["messages"][0]["content"][1]["text"]; name = re.search('"(.+?)" button', t)[1]
            x, y = next((x, y) for n, x, y in fg.TARGETS if n == name)
            if World.grid: x, y = round(x / 1.28), round(y / .72)       # a model that always uses the grid
            return self.out({"choices": [{"message": {"content": f"click {x} {y}"}}]})
        if "MISSING: the first part" in json.dumps(b["messages"]):            # the finish check, not a step
            World.checks.append(b); text = World.verdicts.pop(0) if World.verdicts else "DONE"
        else:
            World.prompts.append(b); time.sleep(World.slow)
            text = World.replies.pop(0) if World.replies else 'done "Finished."\n'
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        try:
            for l in text.splitlines(True):
                self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": l}}]}).encode() + b"\n\n"); self.wfile.flush(); time.sleep(.05)
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError: pass


@pytest.fixture(scope="module")
def gui(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("gui"); ports = [port() for _ in range(4)]
    for p, h in zip(ports, (Wcu, Oll)):
        threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", p), h).serve_forever, daemon=True).start()
    env = {**os.environ, "HOME": str(tmp), "WCU_URL": f"http://127.0.0.1:{ports[0]}", "WCU_TOKEN": WTOKEN, "OLLAMA_URL": f"http://127.0.0.1:{ports[1]}",
           "FREEFALL_GUI_PORT": str(ports[2]), "FREEFALL_GUI_BRAIN_PORT": str(ports[3]), "FREEFALL_GUI_TOKEN": TOKEN, "FREEFALL_GUI_CAPTURE": "wcu", "NO_PROXY": "127.0.0.1"}
    err = open(tmp / "gui.log", "w")
    p = subprocess.Popen([sys.executable, str(ROOT / "freefall_gui.py")], env=env, stderr=err)
    c = httpx.Client(base_url=f"http://127.0.0.1:{ports[2]}", headers={"X-Token": TOKEN}, timeout=60, trust_env=False); c.tmp = tmp
    until(lambda: ready(c), 40)
    yield c
    p.terminate(); p.wait(10)
    assert World.unloaded == [{"model": "freefall-qwen4-35b-a3b:16k", "keep_alive": 0}]     # quitting frees the GPU
    print((tmp / "gui.log").read_text()[-3000:]); print((tmp / ".local/state/freefall-gui/brain.log").read_text()[-3000:])


def until(f, t=30):
    end = time.time() + t
    while time.time() < end:
        try:
            if v := f(): return v
        except httpx.HTTPError: pass
        time.sleep(.1)
    raise AssertionError("timed out")
def ready(c):
    s = c.get("/api/status").json()["status"]; return s["notes"]["brain"] == "ok" and not s["busy"] and not s["setup"]
def finished(c, n=0):          # n: how many had finished before, counting only what the history still holds
    return until(lambda: not c.get("/api/status").json()["status"]["busy"] and [e for e in c.get("/api/status").json()["history"] if e["type"] == "finished"][-1:], 60)
def count(c): return len([e for e in c.get("/api/status").json()["history"] if e["type"] == "finished"])
def reset(): World.actions.clear(); World.replies.clear(); World.prompts.clear(); World.checks.clear(); World.verdicts.clear(); World.focus = None; World.slow = 0; World.windows.clear(); World.real = False
def mode(c, **s):
    assert c.post("/api/settings", json=s).json()["ok"]; time.sleep(.3); until(lambda: ready(c))


def test_token_needed(gui):
    for path in ("/api/status", "/api/events", "/api/frame.jpg"):
        assert httpx.get(str(gui.base_url) + path, trust_env=False).status_code == 401
    assert httpx.post(str(gui.base_url) + f"/api/stop?token={TOKEN}", trust_env=False).status_code == 401   # no cross-site posts


def test_model_copy_has_room_for_the_prompt(gui):
    assert World.create["from"] == "qwen4:35b-a3b" and World.create["parameters"]["num_ctx"] == 16384


def test_plan_only_touches_nothing(gui):
    reset(); World.replies[:] = ['click 500 500\n', 'done "Planned."\n']; n = count(gui)
    assert gui.post("/api/task", json={"text": "click the blue box"}).json()["ok"]
    finished(gui, n); assert World.actions == []
    assert World.prompts[0]["think"] is False


def test_full_control_waits_for_the_pointing_test(gui):
    mode(gui, mode="drive"); reset()
    r = gui.post("/api/task", json={"text": "click it"})
    assert r.status_code == 409 and "pointing test" in r.json()["error"]
    r = gui.post("/api/pointing", json={}).json()["result"]
    assert r["space"] == "norm1000" and r["ok"] and r["miss"] < .2
    until(lambda: ready(gui))


def test_full_control_lands_where_the_model_pointed(gui):
    mode(gui, screen="HDMI-1"); reset(); n = count(gui)
    World.slow = 2; World.focus = {"role": "entry", "name": "Message", "focused": True}
    World.replies[:] = ['click 500 500\n', 'type "hello \\"world\\""\n', 'press ctrl+l\n', 'done "Typed it."\n']
    assert gui.post("/api/task", json={"text": "type hello in the box"}).json()["ok"]
    finished(gui, n); acts = {a: v for a, v in World.actions}
    assert abs(acts["click"]["x"] - 2880) < 3 and abs(acts["click"]["y"] - 540) < 3 and acts["click"]["coords"] == "px"   # centre of the second monitor
    assert acts["type_text"]["text"] == 'hello "world"' and acts["key_combo"]["keys"] == "ctrl+l"


def test_typing_into_an_unknown_field_can_be_allowed_for_the_task(gui):
    reset(); n = count(gui); World.replies[:] = ['click 500 500\ntype "two words"\n', 'type "more words here"\n', 'done "ok"\n']
    gui.post("/api/task", json={"text": "write two words in the box"})
    c = until(lambda: gui.get("/api/status").json()["status"]["confirm"]); assert c["rest"]
    gui.post("/api/confirm", json={"id": c["id"], "approved": True, "rest": True}); finished(gui, n)
    assert [v["text"] for a, v in World.actions if a == "type_text"] == ["two words", "more words here"]


def test_password_field_always_asks(gui):
    reset(); n = count(gui); World.slow = 2; World.focus = {"role": "password text", "name": "Password", "focused": True}
    World.replies[:] = ['click 500 500\n', 'type "secret words"\n', 'done "ok"\n']
    gui.post("/api/task", json={"text": "write in the box"})
    c = until(lambda: gui.get("/api/status").json()["status"]["confirm"]); assert not c["rest"]
    gui.post("/api/stop", json={}); finished(gui, n); until(lambda: ready(gui))
    assert not [a for a, _ in World.actions if a == "type_text"]


def test_risky_step_waits_for_yes_and_no_means_no(gui):
    for yes in (False, True):
        reset(); World.replies[:] = ['press return\n', 'done "ok"\n']; n = count(gui)
        gui.post("/api/task", json={"text": "send the email to my boss now"})
        c = until(lambda: gui.get("/api/status").json()["status"]["confirm"]); assert World.actions == []
        assert gui.post("/api/confirm", json={"id": "wrong", "approved": True}).status_code == 409
        assert gui.post("/api/confirm", json={"id": c["id"], "approved": yes}).json()["ok"]
        if yes: until(lambda: World.actions); assert World.actions[0] == ("key_combo", {"keys": "enter"})
        else: time.sleep(1); assert World.actions == []
        gui.post("/api/stop", json={}); finished(gui, n); until(lambda: ready(gui))


def test_stop_stops(gui):
    reset(); World.slow = 2; World.replies[:] = ['click 100 100\nclick 200 200\n'] * 5; n = count(gui)
    gui.post("/api/task", json={"text": "keep clicking"}); time.sleep(.8)
    gui.post("/api/stop", json={}); before = len(World.actions); time.sleep(3)
    assert len(World.actions) == before == 0 and finished(gui, n)[0]["state"] == "stopped"


def test_works_again_after_a_stop(gui):
    reset(); World.replies[:] = ['scroll 500 500 0 360\n', 'done "ok"\n']; n = count(gui)
    assert gui.post("/api/task", json={"text": "look further down the page for the prices"}).json()["ok"]
    finished(gui, n); assert World.actions[0][0] == "scroll" and World.actions[0][1]["direction"] == "down"


@pytest.mark.parametrize("line,want", [
    ("double 10 10", ("click", 2)), ("press delete", "backspace"), ("press forwarddelete", "delete"), ("press option+f4", "alt+f4"),
    ("press ctrl++", "shift+ctrl+="), ('open "https://a.com"', "open_url"), ('open "Firefox"', "launch_app")])
def test_lines(line, want):
    a, args = fg.plan(line, [0, 0, 100, 100], (100, 100))
    assert want in (a, args.get("keys"), (a, args.get("count")))


@pytest.mark.parametrize("line", ["click 200 5", "click #3", "hold shift", "rm -rf", 'type "open'])
def test_bad_lines_are_refused(line):
    with pytest.raises(ValueError): fg.plan(line, [0, 0, 100, 100], (100, 100))


def test_glide_is_smooth_and_lands_exactly():
    import asyncio, math, struct
    from freefall_gui import Glider
    p = Glider.path((100, 900), (1500, 200))
    steps = [math.dist(a, b) for a, b in zip([(100, 900)] + p, p)]
    assert p[-1] == (1500, 200) and .5 < len(p) / 120 <= .8
    assert steps[0] < 2 and steps[-1] < 2 and max(b - a for a, b in zip(steps, steps[1:])) < 4     # no jumps
    assert Glider.path((5, 5), (6, 6)) == []

    r, w = os.pipe()
    g = Glider.__new__(Glider)
    g.fd = w

    began = time.monotonic()
    asyncio.run(g.glide((0.0, 0.0), (2880, 540), {"x": -1920, "y": 0, "w": 5760, "h": 1080}, lambda: True))
    took = time.monotonic() - began
    data = os.read(r, 1 << 16)
    ev = [struct.unpack_from("llHHi", data, i)[2:] for i in range(0, len(data), struct.calcsize("llHHi"))]
    x, y = ev[-3], ev[-2]
    assert ev[-1] == (0, 0, 0) and x[:2] == (3, 0) and y[:2] == (3, 1)
    assert abs(x[2] / 32767 * 5759 - 1920 - 2880) < .2 and abs(y[2] / 32767 * 1079 - 540) < .2
    assert .7 < took < 1.1
    # pressing Stop halts it mid-way
    left = iter([True] * 10)
    asyncio.run(g.glide((0.0, 0.0), (2880, 540), {"x": -1920, "y": 0, "w": 5760, "h": 1080}, lambda: next(left, False)))
    assert len(os.read(r, 1 << 16)) == 10 * 3 * struct.calcsize("llHHi")
    os.close(r), os.close(w)


def test_opens_apps_and_pages_and_has_30_turns(gui):
    mode(gui, mode="drive", screen="auto", style="links"); reset(); n = count(gui)
    link = "https://www.google.com/search?udm=2&q=mercedes+amg+one"
    World.replies[:] = ['open "firefox"\n', f'open "{link}"\n'] + [f"click {100 + 40 * i} 500\n" for i in range(12)] + ['done "Showing the pictures."\n']
    assert gui.post("/api/task", json={"text": "open firefox and search for mercedes amg one in google images"}).json()["ok"]
    assert finished(gui, n)[0]["state"] == "done"
    assert World.actions[0] == ("launch_app", {"app": "firefox"})
    assert World.actions[1] == ("open_url", {"url": link, "browser": "firefox"})
    assert len(World.actions) == 14
    system = json.dumps(World.prompts[0]["messages"])
    assert "udm=2" in system and "To open an app, or switch to it" in system and "open the app search" not in system


def test_auto_follows_the_monitor_in_use():
    d = fg.Desktop.__new__(fg.Desktop); d.auto = None
    d.geometry = {"x": 0, "y": 0, "w": 3840, "h": 1080, "outputs": [{"name": "A", "x": 0, "y": 0, "w": 1920, "h": 1080}, {"name": "B", "x": 1920, "y": 0, "w": 1920, "h": 1080}]}
    assert d.region("auto") == [0, 0, 3840, 1080]
    assert d.look_at((2500, 50)) and d.region("auto") == [1920, 0, 1920, 1080]
    assert not d.look_at((2600, 60)) and not d.look_at(None) and d.auto == "B"
    assert d.look_at((5, 5)) and d.region("all") == [0, 0, 3840, 1080]


def test_loose_spelling_and_wrong_names_dont_end_the_task(gui):
    mode(gui, mode="drive", screen="auto"); reset(); n = count(gui)
    World.replies[:] = ["open firefox\n", "open Firefox Browser\n", 'open "photoshop"\n', "rightclick 500 500\n", "copy 10 10 200 200\n",
                        "open https://www.google.com/search?udm=2&q=mercedes+amg+one\n", 'done "ok"\n']
    gui.post("/api/task", json={"text": "open firefox and then search for mercedes amg one images"})
    assert finished(gui, n)[0]["state"] == "done"
    assert [a for a, _ in World.actions] == ["launch_app", "launch_app", "click", "open_url"], World.actions
    assert World.actions[0][1] == World.actions[1][1] == {"app": "firefox"} and World.actions[2][1]["button"] == "right"
    assert World.actions[3][1] == {"url": "https://www.google.com/search?udm=2&q=mercedes+amg+one", "browser": "firefox"}
    assert "no app has that name" in json.dumps(World.prompts[3]["messages"])


def test_real_failures_still_stop(gui):
    reset(); World.fail = True
    World.replies[:] = ["click 500 500\n", "click 600 600\n", 'done "ok"\n']
    gui.post("/api/task", json={"text": "click it and stop"})
    last = lambda: [e for e in gui.get("/api/status").json()["history"] if e["type"] == "finished"][-1]
    try: assert until(lambda: last()["title"] == "click it and stop" and last())["state"] != "done"
    finally: World.fail = False


def test_tidy_and_names():
    for given, want in {"open firefox": 'open "firefox"', "open 'firefox'": 'open "firefox"', "rightclick 5 6": "click 5 6 right", "click 5, 6 x2": "click 5 6 left x2",
                        'write "a b"': 'type "a b"', "scroll 5 6 0 300": "scroll 5 6 0 300", "sleep 500": "wait 500", 'type "say \\"hi\\""': 'type "say \\"hi\\""', "hold shift": "hold shift"}.items():
        assert fg.tidy(given) == want
    f = ((0, 0, 1000, 1000), (1000, 1000))
    same = {"win": "super", "del": "delete"}         # one key, two names in wayland-pc-agent
    for key in ("ctrl + l", "enter", "win", "alt+tab", "ctrl+shift+t", "escape", "backspace", "delete", "del", "ctrl++", "pagedown", "f5"):
        a, b = ([same.get(k, k) for k in fg.plan(l, *f)[1]["keys"].split("+")] for l in ("press " + key, fg.tidy("press " + key)))
        assert a == b, key
    apps = ["firefox", "visual studio code", "dolphin", "gnu image manipulation program", "vivaldi"]
    assert [fg.find_app(n, apps) for n in ("Firefox Web Browser", "vscode", "files", "firefx", "photoshop")] == ["firefox", "visual studio code", "dolphin", "firefox", None]


def test_the_firefox_loop_opens_one_window(gui):
    """What happened on the real PC: open firefox, open the page, open firefox, open the page..."""
    mode(gui, mode="drive", style="links"); reset(); World.real = True
    link = 'open "https://www.google.com/search?udm=2&q=amg+one+mercedes"\n'
    World.replies[:] = ['open "firefox"\n', link] * 10
    gui.post("/api/task", json={"text": "open firefox and search for amg one mercedes in google images"}); time.sleep(.5)
    finished(gui)
    assert [a for a, _ in World.actions if a != "focus_window"] == ["launch_app", "open_url"]
    assert len(World.prompts) <= 5 and finished(gui)[0]["title"].startswith("Stopped here")
    assert "already open and in front" in json.dumps(World.prompts[3:]).lower()
    assert "reply with only: done" in json.dumps(World.prompts[1]) and "reply with only: done" not in json.dumps(World.prompts[0])
    # and with a model that listens
    reset(); World.real = True; World.replies[:] = ['open "firefox"\n', link, 'open "firefox"\n', 'done "Here they are."\n']
    gui.post("/api/task", json={"text": "again"}); time.sleep(.5)
    assert finished(gui)[0]["state"] == "done" and len(World.actions) == 2


def test_uses_the_mouse_by_default_and_an_open_window(gui):
    assert fg.DEFAULTS["style"] == "mouse"
    mode(gui, style="mouse"); reset()
    World.windows[:] = [{"id": "7", "name": "BBC \u2014 Mozilla Firefox"}, {"id": "8", "name": "Firefox tips - Vivaldi"}]
    World.focus = {"role": "entry", "name": "Search", "focused": True}; World.slow = 2
    World.replies[:] = ['open "firefox"\n', "click 500 80\n", 'type "amg one mercedes"\n', "press return\n", "click 300 200\n", 'done "ok"\n']
    gui.post("/api/task", json={"text": "open firefox and search for amg one mercedes in google images"}); time.sleep(.5)
    assert finished(gui)[0]["state"] == "done"
    assert [a for a, _ in World.actions] == ["focus_window", "click", "type_text", "key_combo", "click"]
    assert World.actions[0][1]["name"].startswith("BBC")
    system = json.dumps(World.prompts[0]["messages"])
    assert "click the address bar" in system and "udm=2" not in system and "prove you are human" in system


def test_circles(gui):
    a = fg.App.__new__(fg.App); a.trail = []
    assert [a.circling(l) for l in ["click 1 1 left", "press return"] * 3] == [None] * 5 + ["going_in_circles"]
    a.trail = []; assert not any(a.circling(l) for l in ["press tab", "press space"] * 5 + ["scroll 5 5 0 300"] * 9)


MAIL = "compose a new email in the gmail tab that is open to mail@example.com and call it test by freefall agent and send it"
DRAFT = 'open "https://mail.google.com/mail/?view=cm&fs=1&to=mail%40example.com&su=test%20by%20freefall%20agent"\n'


def run(gui, text, replies, rest):
    """Runs a task, answers every question with yes, returns the questions."""
    reset(); World.replies[:] = replies; asked = []
    gui.post("/api/task", json={"text": text}); end = time.time() + 50
    while time.time() < end:
        s = gui.get("/api/status").json()["status"]; c = s["confirm"]
        if c and c["id"] not in [a["id"] for a in asked]:
            asked.append(c); gui.post("/api/confirm", json={"id": c["id"], "approved": True, "rest": rest})
        if not s["busy"]: return asked
        time.sleep(.05)
    raise AssertionError("still busy")


def test_two_questions_for_a_whole_email(gui):
    mode(gui, mode="drive", style="links", ask="risky")
    steps = [DRAFT, "click 300 300\n", 'type "hello"\n', "press ctrl+return\n", 'done "Sent."\n']
    assert len(run(gui, MAIL, steps, False)) == 4                  # what happened before
    asked = run(gui, MAIL, steps, True)
    assert [(c["summary"], c["rest"]) for c in asked][1:] == [("press ctrl+return", False)] and asked[0]["rest"]      # the send itself asks
    assert [a for a, _ in World.actions] == ["open_url", "click", "type_text", "key_combo"] and World.actions[-1][1]["keys"] == "ctrl+enter"
    assert "view=cm" in json.dumps(World.prompts[0]["messages"])
    assert len(run(gui, MAIL, steps, False)) == 4                  # the yes lasted for that task only


def test_passwords_and_closing_still_ask(gui):
    mode(gui, ask="risky")
    asked = run(gui, MAIL, ["click 300 300\n", "press alt+f4\n", 'done "ok"\n'], True)
    assert [c["rest"] for c in asked] == [True, False], asked
    mode(gui, ask="sensitive")
    asked = run(gui, MAIL, [DRAFT, "click 300 300\n", "press ctrl+return\n", "press alt+f4\n", 'done "ok"\n'], False)
    assert ["f4" in c["summary"] for c in asked] == [True], asked
    mode(gui, ask="risky")


ASK = "open gmail in vivaldi and click compose and put ann@example.com in to address and body as test by jarvis"
DRAFT = 'open "https://mail.google.com/mail/?view=cm&fs=1&to=ann%40example.com&body=test%20by%20jarvis"\n'
def words(c): return [e["text"] for e in c.get("/api/status").json()["history"] if e["type"] == "say"]


def test_opening_the_app_is_not_the_whole_job(gui):
    """What happened from Jarvis: it opened Vivaldi, wrote done, and was believed."""
    mode(gui, mode="drive", style="mouse"); reset(); n = count(gui)
    World.replies[:] = ['open "vivaldi"\n', 'done "Vivaldi is open."\n', DRAFT, 'done "The draft is ready."\n']
    assert gui.post("/api/task", json={"text": ASK}).json()["ok"]; time.sleep(.5)
    assert finished(gui, n)[0]["state"] == "done"
    assert [a for a, _ in World.actions] == ["launch_app", "open_url"], World.actions
    told = json.dumps(World.prompts[2]["messages"])
    assert "Still to do: everything after opening the app" in told and "to=ann%40example.com" in told
    assert len(World.checks) == 1 and "test by jarvis" in json.dumps(World.checks[0]) and World.checks[0]["model"] == World.prompts[0]["model"]
    assert words(gui)[-1] == "The draft is ready."


def test_the_model_checks_the_rest_and_never_goes_in_circles(gui):
    reset(); n = count(gui); World.verdicts[:] = ["MISSING: the subject line", "**MISSING:** the subject line.", "MISSING: the subject line"]
    World.replies[:] = [DRAFT, 'done "ok"\n', "click 400 300\n", 'done "ok"\n', "click 420 320\n", 'done "ok"\n', "click 1 1\n"]
    gui.post("/api/task", json={"text": ASK}); time.sleep(.5)
    assert finished(gui, n)[0]["state"] == "done" and len(World.checks) == 3 and len(World.prompts) == 6
    assert "Still to do: the subject line" in json.dumps(World.prompts[2]["messages"])
    assert words(gui)[-1] == "I stopped here, but I don't think this part got done: the subject line"


def test_a_plain_open_stays_quick(gui):
    reset(); n = count(gui); World.replies[:] = ['open "vivaldi"\n', 'done "Vivaldi is open."\n']
    gui.post("/api/task", json={"text": "could you get the vivaldi browser up for me"}); time.sleep(.5)
    assert finished(gui, n)[0]["state"] == "done" and len(World.prompts) == 2 and len(World.checks) == 1
