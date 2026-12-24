#!/bin/bash
# Installs Freefall GUI for the current user on CachyOS / Arch with KDE Plasma. Run it on the PC to control.
# Safe to run again: it keeps your token and settings.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/.local/share/freefall-gui"; CONF="$HOME/.config/freefall-gui"
FREEFALL_COMMIT=ac5e2a1
say() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
[ "$(id -u)" != 0 ] || { echo "Run this as your normal user, not with sudo."; exit 1; }

say "1/5 System packages (asks for your password if any are missing)"
sudo pacman -S --needed --noconfirm git uv spectacle libnotify wl-clipboard ydotool python-flask python-pillow python-evdev python-atspi libkscreen curl python-gobject python-cairo gtk-layer-shell gcc
command -v kdotool >/dev/null || sudo pacman -S --needed --noconfirm kdotool || paru -S --needed --noconfirm kdotool || yay -S --needed --noconfirm kdotool

say "2/5 Freefall's engine and this app"
mkdir -p "$APP" "$CONF"
[ -d "$APP/freefall/.git" ] || git clone -q https://github.com/walidboulanouar/freefall "$APP/freefall"
git -C "$APP/freefall" fetch -q origin
git -C "$APP/freefall" checkout -q "$FREEFALL_COMMIT"
[ -x "$APP/venv/bin/python" ] || uv venv -q --python 3.12 "$APP/venv"
uv pip install -q --python "$APP/venv/bin/python" "$APP/freefall"
install -m 644 "$HERE/freefall_gui.py" "$HERE/index.html" "$HERE/companion.py" "$HERE/engine.py" "$APP/"
install -m 644 "$HERE/control.py" "$APP/"
mkdir -p "$APP/wayland_cu" && install -m 644 "$HERE"/wayland_cu/*.py "$APP/wayland_cu/"
gcc -O2 -o "$APP/ffgui-shot" "$HERE/shot.c" -lsystemd
install -Dm 755 "$HERE/freefall-gui" "$HOME/.local/bin/freefall-gui"

say "3/5 Mouse and keyboard access"
systemctl --user enable --now ydotool 2>/dev/null || true
NEED_LOGIN=
# smooth pointer movement needs /dev/uinput, open to the input group
RULE=/etc/udev/rules.d/60-freefall-uinput.rules
[ -e "$RULE" ] || echo 'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' | sudo tee "$RULE" >/dev/null
echo uinput | sudo tee /etc/modules-load.d/freefall-uinput.conf >/dev/null
sudo modprobe uinput; sudo udevadm control --reload; sudo udevadm trigger --name-match=uinput || true
id -nG "$USER" | grep -qw input || { sudo usermod -aG input "$USER"; NEED_LOGIN=1; }

say "4/5 The Freefall GUI service"
TOKEN="$( [ -r "$CONF/gui.env" ] && sed -n 's/^FREEFALL_GUI_TOKEN=//p' "$CONF/gui.env" || true )"
[ -n "$TOKEN" ] || TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
BIND="$( [ -r "$CONF/gui.env" ] && sed -n 's/^FREEFALL_GUI_BIND=//p' "$CONF/gui.env" || true )"
(umask 077; cat > "$CONF/gui.env" <<EOF
FREEFALL_GUI_TOKEN=$TOKEN
FREEFALL_GUI_BIND=${BIND:-127.0.0.1}
FREEFALL_GUI_PORT=8790
OLLAMA_URL=${OLLAMA_URL:-http://127.0.0.1:11434}
EOF
)
mkdir -p "$HOME/.config/systemd/user" "$HOME/.local/share/applications"
cat > "$HOME/.config/systemd/user/freefall-gui.service" <<'EOF'
[Unit]
Description=Freefall GUI
After=graphical-session.target ydotool.service
PartOf=graphical-session.target

[Service]
EnvironmentFile=%h/.config/freefall-gui/gui.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin
ExecStart=%h/.local/share/freefall-gui/venv/bin/python %h/.local/share/freefall-gui/freefall_gui.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF
cat > "$HOME/.config/systemd/user/freefall-companion.service" <<'EOF'
[Unit]
Description=Freefall companion (floating cursor)
After=graphical-session.target freefall-gui.service
PartOf=graphical-session.target

[Service]
EnvironmentFile=%h/.config/freefall-gui/gui.env
Environment=GDK_BACKEND=wayland
ExecStart=/usr/bin/python3 %h/.local/share/freefall-gui/companion.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF
cat > "$HOME/.local/share/applications/freefall-gui.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Freefall
Comment=Tell your PC what to do
Exec=$HOME/.local/bin/freefall-gui ask
Icon=input-mouse
Categories=Utility;
Actions=window;stop;

[Desktop Action window]
Name=Settings and pointing test
Exec=$HOME/.local/bin/freefall-gui window

[Desktop Action stop]
Name=Stop what Freefall is doing
Exec=$HOME/.local/bin/freefall-gui stop
EOF
# KWin only gives screenshots to programs whose menu entry asks for it
cat > "$HOME/.local/share/applications/freefall-gui-shot.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Freefall screenshots
Exec=$APP/ffgui-shot
NoDisplay=true
X-KDE-DBUS-Restricted-Interfaces=org.kde.KWin.ScreenShot2
EOF
kbuildsycoca6 >/dev/null 2>&1 || true
systemctl --user daemon-reload
systemctl --user enable -q freefall-gui freefall-companion
systemctl --user restart freefall-gui freefall-companion

say "5/5 Checks"
curl -s -m 5 "${OLLAMA_URL:-http://127.0.0.1:11434}/api/version" >/dev/null && ollama list || echo "Ollama isn't answering. Start it: sudo systemctl enable --now ollama"
if "$APP/ffgui-shot" 0 0 64 64 2>/tmp/ffgui-shot.log | wc -c | grep -qx 0; then echo "Direct screenshots don't work yet: $(cat /tmp/ffgui-shot.log). Log out and in once, then check: freefall-gui logs"; else echo "Direct screenshots work"; fi
sleep 4; "$HOME/.local/bin/freefall-gui" status || true
echo
if [ -n "$NEED_LOGIN" ]; then echo "Log out and back in once (you were added to the 'input' group), then:"; fi
echo "First time: run 'freefall-gui window' and do the pointing test. After that, press Meta+Space anywhere."
