#!/bin/bash
# Put the Omascribe window in the app launcher, with its icon.
# Does nothing (and says so) when the window can't run here.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$HERE/../.." && pwd)"
VENV_DIR="$ROOT_DIR/venv"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
ID=org.omascribe.Omascribe

if ! "$VENV_DIR/bin/python" -c 'import omascribe.gui.window' >/dev/null 2>&1; then
    # PyGObject is separate from the other dependencies because it's built
    # from source, which fails where the GTK development files are missing.
    "$VENV_DIR/bin/python" -m pip install -e "$ROOT_DIR[desktop]" >/dev/null 2>&1 || true
fi
if [[ ! -x $VENV_DIR/bin/omascribe-watch ]] || ! "$VENV_DIR/bin/python" -c 'import icalendar, recurring_ical_events' >/dev/null 2>&1; then
    # The background watcher and calendar reminders came later than the first install.
    "$VENV_DIR/bin/python" -m pip install -e "$ROOT_DIR[calendar]" >/dev/null 2>&1 || true
fi
if ! problem="$("$VENV_DIR/bin/python" -c 'import omascribe.gui.window' 2>&1)"; then
    echo "Skipping the desktop window. The terminal app works without it."
    echo "$problem" | tail -n 2
    exit 0
fi

mkdir -p "$HOME/.local/bin"
ln -sfn "$VENV_DIR/bin/omascribe-desktop" "$HOME/.local/bin/omascribe-desktop"
install -Dm644 "$HERE/$ID.svg" "$DATA_DIR/icons/hicolor/scalable/apps/$ID.svg"
install -Dm644 "$HERE/$ID.desktop" "$DATA_DIR/applications/$ID.desktop"

# The background watcher, which offers to record when your camera turns on or a
# meeting in your calendars starts. It runs only once that's turned on in the settings.
if command -v systemctl >/dev/null 2>&1 && [[ -x $VENV_DIR/bin/omascribe-watch ]]; then
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/omascribe-watch.service" <<UNIT
[Unit]
Description=Omascribe: offer to record when a meeting starts
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart="$VENV_DIR/bin/omascribe-watch"
Restart=on-failure
RestartSec=10

[Install]
WantedBy=graphical-session.target
UNIT
    systemctl --user daemon-reload || true
    "$VENV_DIR/bin/python" -c 'from omascribe.config import load_config; from omascribe.watcher import sync_service; sync_service(load_config())' >/dev/null 2>&1 || true
fi

# The entry for the terminal app would be a second "Omascribe" in the launcher.
old="$DATA_DIR/applications/omascribe.desktop"
if [[ -f $old ]] && cmp -s "$old" "$ROOT_DIR/integrations/omarchy/omascribe.desktop"; then
    rm "$old"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA_DIR/applications"
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -f $DATA_DIR/icons/hicolor/index.theme ]]; then
    gtk-update-icon-cache -q "$DATA_DIR/icons/hicolor" || true
fi
echo "Desktop window installed: find Omascribe in your app launcher, or run omascribe-desktop."
