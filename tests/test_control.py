"""The built-in desktop control: starts by itself, and does only what this app needs."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parent.parent


def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(check, seconds=25):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if r := check():
                return r
        except (httpx.HTTPError, KeyError):
            pass
        time.sleep(.1)
    raise AssertionError("timed out")


@pytest.fixture(scope="module")
def control(tmp_path_factory):
    tmp, port = tmp_path_factory.mktemp("control"), free()
    env = {**os.environ, "HOME": str(tmp), "WCU_TOKEN": "secret", "WCU_BIND": "127.0.0.1", "WCU_PORT": str(port), "WCU_SHOW_TERMINAL": "0", "WCU_STATE_DIR": str(tmp / "state")}
    p = subprocess.Popen([sys.executable, str(ROOT / "control.py")], env=env)
    c = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": "Bearer secret"}, trust_env=False, timeout=30)
    until(lambda: c.get("/health").status_code == 200)
    c.home = tmp
    yield c
    p.terminate(); p.wait(10)


def run(c, action, **args): return c.post("/run", json={"action": action, "args": args})


def test_refuses_what_the_app_does_not_need(control):
    keep = control.home / "keep.txt"; keep.write_text("x")
    for action, args in (("delete_file", {"path": str(keep)}), ("create_file", {"path": str(control.home / "new"), "content": "x"}), ("update_system", {}), ("install_package", {"packages": "x"}),
                         ("run_python_app", {"dir": "/tmp"}), ("read_file", {"path": "/etc/passwd"}), ("gui_resume", {}), ("whoami", {}), (["click"], {}), (None, {})):
        assert run(control, action, **args).status_code == 403, action
    assert keep.exists() and not (control.home / "new").exists()
    assert control.get("/tools").status_code == 403
    assert control.post("/run", content=b"nonsense").status_code == 403


def test_needs_the_token(control):
    assert httpx.post(f"{control.base_url}/run", json={"action": "screen_info", "args": {}}, trust_env=False).status_code in (401, 403)


def test_needed_actions_get_through(control):
    r = run(control, "launch_app", app="no such app")
    assert r.status_code != 403 and "apps" in r.json()


def test_the_app_starts_and_restarts_it(tmp_path):
    ports = free(), free()
    env = {k: v for k, v in os.environ.items() if not k.startswith("WCU_")}
    env.update(HOME=str(tmp_path), FREEFALL_GUI_TOKEN="t" * 24, FREEFALL_GUI_PORT=str(ports[0]), FREEFALL_GUI_BRAIN_PORT=str(ports[1]), OLLAMA_URL="http://127.0.0.1:9",
               FREEFALL_GUI_SYSTEM_PYTHON=sys.executable, AGENT_TOKEN="from-somewhere-else")
    p = subprocess.Popen([sys.executable, str(ROOT / "freefall_gui.py")], env=env)
    c = httpx.Client(base_url=f"http://127.0.0.1:{ports[0]}", headers={"X-Token": "t" * 24}, trust_env=False, timeout=30)

    def child():
        out = subprocess.run(["pgrep", "-P", str(p.pid), "-f", "control.py"], capture_output=True, text=True).stdout.split()
        return out and int(out[0])
    try:
        first = until(child); until(lambda: c.get("/api/status").status_code == 200)
        settings = {k: v for k, v in (e.split("=", 1) for e in Path(f"/proc/{first}/environ").read_text().split("\0") if "=" in e)}
        assert settings["WCU_BIND"] == "127.0.0.1" and len(settings["WCU_TOKEN"]) > 30 and "AGENT_TOKEN" not in settings
        assert settings["WCU_TOKEN"] not in json.dumps(c.get("/api/status").json())
        agent = httpx.Client(base_url=f"http://127.0.0.1:{settings['WCU_PORT']}", trust_env=False)
        until(lambda: agent.get("/health").status_code == 200)
        os.kill(first, 9)
        until(lambda: child() and child() != first)
        until(lambda: agent.get("/health").status_code == 200)
        last = child()
    finally:
        p.terminate(); p.wait(15)
    until(lambda: not Path(f"/proc/{last}").exists())
