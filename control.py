#!/usr/bin/python3
"""Desktop control for freefall-gui: mouse, keyboard, windows and opening apps.

`wayland_cu/server.py` is the server of https://github.com/nareshconda/wayland-pc-agent (commit abbb96e), unchanged.
That project can also run commands, manage files and install packages. None of that belongs in this app, so only the
actions below are let through. freefall_gui.py starts this on 127.0.0.1 with a new random token every time.
"""
from flask import jsonify, request

from wayland_cu import server

NEEDED = {"screen_info", "screen_capture", "list_windows", "active_window", "focus_window", "ui_tree",
          "move_mouse", "click", "drag", "scroll", "key_combo", "type_text", "launch_app", "open_url"}

for name in set(server.ALLOWED_COMMANDS) - NEEDED:
    del server.ALLOWED_COMMANDS[name]


@server.app.before_request
def only_needed():          # runs after the server's own token check
    if request.path == "/health":
        return None
    body = request.get_json(silent=True)
    action = body.get("action") if isinstance(body, dict) else None
    if request.path != "/run" or not isinstance(action, str) or action not in NEEDED:
        return jsonify(ok=False, error="freefall-gui doesn't use this action"), 403
    return None


if __name__ == "__main__":
    server.main()
