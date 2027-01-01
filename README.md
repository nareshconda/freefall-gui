# freefall-gui

[![CI](https://github.com/nareshconda/freefall-gui/actions/workflows/ci.yml/badge.svg)](https://github.com/nareshconda/freefall-gui/actions/workflows/ci.yml)

A small cursor that lives next to yours on a KDE Plasma desktop. Press **Meta+Space**, type what you want, and it moves
the mouse, clicks and types to do it. The model runs on your own PC with [Ollama](https://ollama.com), so your screenshots
stay there.

It gives [Freefall](https://github.com/walidboulanouar/freefall) a desktop app on Linux (Wayland). This is an unofficial
project, not made or endorsed by Freefall's authors.

Everything it needs is set up by one installer. Mouse and keyboard control is built in, based on my
[wayland-pc-agent](https://github.com/nareshconda/wayland-pc-agent), which you don't need to install.

<p align="center"><img src="docs/img/companion.png" alt="The typing box, an approval question and the Stop button, each next to the companion cursor" width="70%"></p>

## What it does

- **Floating companion:** follows your pointer, flies to what it is talking about, and shows what it is doing. It is left out of the screenshots the model sees.
- **Smooth, real pointer movement** through a virtual input device, on a curve instead of jumping.
- **Three modes:** *Plan only* touches nothing, *Explain* looks and answers, *Full control* uses the mouse and keyboard. It always starts in Plan only.
- **A pointing test for each model.** Full control stays locked until the model lands within 3% of what it aims at.
- **Guards for small local models,** which tend to start a finished task again: open apps are brought to the front instead of opened twice, steps that go round in circles are refused, and when the model says it is done, the app asks it to check the screenshot against each part of your request.
- **A local HTTP API** with live events, for using it from another assistant.

<p align="center"><img src="docs/img/settings.png" alt="Settings: the list of Ollama models with a landing target that shows how accurately the chosen one points" width="70%"></p>
<p align="center"><sub>Pictures made with the test suite's stand-in desktop and sample results.</sub></p>

## Install

You need CachyOS or Arch with KDE Plasma 6 on Wayland, and Ollama.

    git clone https://github.com/nareshconda/freefall-gui
    cd freefall-gui
    ollama pull qwen4:35b-a3b
    ./install.sh                 # as your normal user; asks for sudo when it needs it
    freefall-gui window          # once: Settings > Run pointing test

Then press **Meta+Space** anywhere.

`install.sh` installs system packages with pacman, downloads Freefall's engine from its own repository, adds a udev rule for `/dev/uinput`, adds you to the
`input` group and creates two user services. Running it again updates the app and keeps your token and settings.

## Which model

What I saw on an RTX 4070 Ti (12 GB) with 32 GB of RAM. These are impressions from everyday requests, not a benchmark.

| Model | Download | How it went |
|---|---|---|
| `qwen4:35b-a3b` | 36 GB | The most reliable. Slower, because part of it runs from RAM |
| `bonsai-2:27b` | 8.3 GB | Very fast. Okay, but sometimes repeats itself |
| `qwen3.5:9b` | 6.6 GB | Mostly loops |

`freefall-gui model` lists your models and `freefall-gui model NAME` switches. Any Ollama model that accepts pictures can be tried.

## Safety

**In Full control this uses your real mouse and keyboard.** Local models make mistakes, and text on a web page can mislead them. Watch it, and don't leave it alone with accounts that matter.

- **Stopping it:** Meta+Space then Stop, Esc twice, or `freefall-gui stop`. `touch ~/.wcu_stop` blocks all mouse and keyboard control until you delete that file.
- **Approvals:** by default it asks before steps that might send, delete or pay. You can reduce that to passwords, payments and signatures. "Don't ask again in this task" also covers clicks whose target it can't identify, and such a click could be a Send button.
- **Passwords:** typing into a field marked as a password is refused.
- **What it can do to your PC:** use the mouse and keyboard, switch windows, and open apps and web pages. wayland-pc-agent's other abilities (running commands, managing files, installing packages) are switched off here.
- **Network:** the API listens on this PC only and needs a token, kept in `~/.config/freefall-gui/gui.env`. Anyone with that token can control the PC. If you open it to your network, use a trusted one, because the connection is not encrypted.
- **The `input` group** lets every program you run read your keyboard and mouse devices. It is needed for Esc twice and for smooth movement.

## Good to know

- Leaving the companion out of screenshots needs Plasma 6.6. On older versions it hides while working.
- It works on the monitor you're using and follows when a window opens on another. A task may take 30 turns or 10 minutes.
- Settings > *On web pages* chooses between working by mouse and opening pages directly, which is faster.
- The shortcut can be changed in System Settings > Keyboard > Shortcuts (search for Freefall).
- **Quit** in the Meta+Space box closes everything and frees the GPU memory. Start it again from the app menu.
- If something is off: `freefall-gui status` and `freefall-gui logs`.

## How it fits together

| Part | Job |
|---|---|
| [Freefall](https://github.com/walidboulanouar/freefall) engine | Sends the screenshot to the model, reads its commands, checks each for risk |
| `engine.py` | Starts that engine with a Linux prompt that knows about opening apps, and reminders for small models |
| `freefall_gui.py` | Runs the session: screenshots, approvals, loop guards, pointing test, API |
| `companion.py` | The floating cursor and its boxes (GTK layer shell, plus a small KWin script) |
| `shot.c` | Takes screenshots straight from KWin, so your own screenshot tool keeps working |
| `control.py`, `wayland_cu/` | Clicks, types and opens apps. The server from [wayland-pc-agent](https://github.com/nareshconda/wayland-pc-agent), limited to what this app needs |

## API

Send `X-Token` with the token from `gui.env`. The default address is `http://127.0.0.1:8790`.

| Call | Body |
|---|---|
| `POST /api/task` | `{"text": "...", "mode": "dry-run" / "guide" / "drive"}` |
| `POST /api/stop` | `{}` |
| `POST /api/confirm` | `{"id": "...", "approved": true}` |
| `GET /api/status` | state, open question and recent steps |
| `GET /api/events?token=` | live events (Server-Sent Events) |
| `GET /api/frame.jpg?token=` | the last screenshot |

## Tests

They run the real Freefall engine against a stand-in desktop and model, so they need no KDE and no GPU:

    git clone https://github.com/walidboulanouar/freefall /tmp/freefall
    git -C /tmp/freefall checkout ac5e2a1
    python3.12 -m venv .venv && .venv/bin/pip install /tmp/freefall pytest flask pillow
    FREEFALL_BIN=.venv/bin/freefall .venv/bin/python -m pytest tests

They don't cover the companion's drawing, KWin or a real model.

## Remove it

    systemctl --user disable --now freefall-gui freefall-companion
    rm -r ~/.local/share/freefall-gui ~/.local/state/freefall-gui ~/.config/freefall-gui ~/.local/bin/freefall-gui
    rm ~/.config/systemd/user/freefall-{gui,companion}.service ~/.local/share/applications/freefall-gui*.desktop
    sudo rm /etc/udev/rules.d/60-freefall-uinput.rules /etc/modules-load.d/freefall-uinput.conf

The system packages stay installed, and so does your place in the `input` group.

## Credits

- **This app:** [Naresh Conda](https://github.com/nareshconda). The companion cursor, the window, the Linux integration and the built-in desktop control, which comes from my [wayland-pc-agent](https://github.com/nareshconda/wayland-pc-agent).
- **The original project:** [Freefall](https://github.com/walidboulanouar/freefall) by [Walid Boulanouar](https://github.com/walidboulanouar) and contributors. This app runs its engine, and began as a graphical version of its Linux command-line client. The floating companion follows the idea of Freefall's Mac app.
- **Also used:** [Ollama](https://ollama.com), [kdotool](https://github.com/jinliu/kdotool), [ydotool](https://github.com/ReimuNotMoe/ydotool) and [gtk-layer-shell](https://github.com/wmww/gtk-layer-shell).

## Licence

MIT, see [LICENSE](LICENSE). Freefall is also MIT licensed and is downloaded during installation, not included here.
