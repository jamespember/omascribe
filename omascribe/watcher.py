"""The background watcher: offers to record when a meeting seems to begin.

``omascribe-watch`` runs as a systemd user service (see
integrations/desktop/install.sh). It does two things, each turned on in the
settings:

- When your camera turns on, it asks whether to record. Video calls turn the
  camera on, so this catches the meetings that aren't in a calendar.
- A minute (or however long you chose) before a meeting in your calendars, it
  asks whether to record it, and names the note after the meeting.

Asking is a notification with a Record button, which opens the window and
starts recording. It never records by itself, and stays quiet while Omascribe
is already recording. With nothing turned on, it exits; changing the settings
starts it again.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from . import calendars
from .config import AppConfig, get_config_path, load_config
from .desktop import read_status
from .logger import get_logger, setup_logging

logger = get_logger(__name__)

SERVICE = "omascribe-watch.service"
TICK = 2.0
CAMERA_SETTLE = 4.0  # seconds on before asking: not for a quick camera check
CAMERA_REARM = 90.0  # seconds off before it can ask again
CALENDAR_CHECK = 30.0
LATE_GRACE = timedelta(minutes=10)  # still worth asking this long after the start
# Processes that hold a camera open without anyone being on a call: PipeWire
# itself (its own clients are seen through its nodes instead), and the tools
# that feed a virtual camera such as a DSLR through v4l2loopback.
CAMERA_KEEPERS = {"pipewire", "wireplumber", "gphoto2", "ffmpeg", "v4l2-ctl", "obs", "droidcam", "omascribe-watch"}


# -- is the camera on? ---------------------------------------------------------


def camera_users(proc: Path = Path("/proc")) -> set[str]:
    """Names of the programs using a camera right now."""
    users = set()
    me = os.getpid()
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            holding = any(os.readlink(fd).startswith("/dev/video") for fd in (entry / "fd").iterdir())
        except OSError:  # gone, or not ours
            continue
        if not holding:
            continue
        try:
            name = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if name not in CAMERA_KEEPERS:
            users.add(name)
    return users | pipewire_camera_users()


def pipewire_camera_users() -> set[str]:
    """Apps reading a camera through PipeWire (browsers can, through the portal)."""
    if not shutil.which("pw-dump"):
        return set()
    try:
        result = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5)
        objects = json.loads(result.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    running = {
        o["id"] for o in objects
        if o.get("type") == "PipeWire:Interface:Node"
        and (o.get("info") or {}).get("props", {}).get("media.class") == "Video/Source"
        and (o.get("info") or {}).get("state") == "running"
    }
    if not running:
        return set()
    names = set()
    nodes = {o["id"]: o for o in objects if o.get("type") == "PipeWire:Interface:Node"}
    for link in objects:
        props = (link.get("info") or {}) if link.get("type") == "PipeWire:Interface:Link" else None
        if props and props.get("output-node-id") in running:
            node = nodes.get(props.get("input-node-id"), {})
            node_props = (node.get("info") or {}).get("props", {})
            names.add(node_props.get("application.name") or node_props.get("node.name") or "an app")
    return names or {"an app"}


class CameraWatch:
    """Turns readings into one question per time the camera comes on."""

    def __init__(self):
        self.on_since: Optional[float] = None
        self.off_since: Optional[float] = None
        self.asked = False

    def update(self, users: set[str], now: float) -> bool:
        """True when it's time to ask."""
        if users:
            self.off_since = None
            if self.on_since is None:
                self.on_since = now
            if not self.asked and now - self.on_since >= CAMERA_SETTLE:
                self.asked = True
                return True
            return False
        self.on_since = None
        if self.off_since is None:
            self.off_since = now
        if self.asked and now - self.off_since >= CAMERA_REARM:
            self.asked = False
        return False


# -- asking ----------------------------------------------------------------------


def desktop_command() -> list[str]:
    """How to open the window. Through uwsm on Omarchy, like the launcher does,
    so the window doesn't belong to (and die with) this service."""
    beside = Path(sys.argv[0]).absolute().with_name("omascribe-desktop")
    program = str(beside) if beside.exists() else shutil.which("omascribe-desktop") or "omascribe-desktop"
    if shutil.which("uwsm-app"):
        return ["uwsm-app", "--", program]
    if shutil.which("systemd-run"):
        return ["systemd-run", "--user", "--collect", "--quiet", "--", program]
    return [program]


def ask_to_record(body: str, title: str = "", *, run=subprocess.Popen) -> None:
    """A notification with a Record button that opens the window and records."""
    command = [*desktop_command(), "--record"]
    title_args = ["--title", title] if title else []
    sender = shutil.which("omarchy-notification-send")
    try:
        if sender:
            # The title comes from a calendar, so it goes after --with, which
            # keeps it a single argument.
            run([sender, "--app-name", "omascribe", "-u", "normal", "-g", "󰦕", "-t", "120000", "--transient",
                 "Omascribe", body, "--action", "Record", *command, *(["--with", *title_args] if title else [])],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            return
        sender = shutil.which("notify-send")
        if not sender:
            logger.warning("watch: no notify-send, so can't ask to record")
            return
        threading.Thread(target=_ask_with_notify_send, args=(sender, body, command + title_args), daemon=True).start()
    except OSError as exc:
        logger.warning(f"watch: couldn't show the notification: {exc}")


def _ask_with_notify_send(sender: str, body: str, command: list[str]) -> None:
    try:
        answer = subprocess.run(
            [sender, "--app-name", "omascribe", "-t", "120000", "-A", "default=Record", "-A", "record=Record",
             "Omascribe", body], capture_output=True, text=True, timeout=180,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return
    if answer in ("default", "record"):
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def recording_now() -> bool:
    status = read_status()
    return bool(status and status.get("state") == "recording")


# -- the loop --------------------------------------------------------------------


def wanted(config: AppConfig) -> bool:
    return config.camera_prompt or bool(config.calendar_urls and config.calendar_remind_minutes >= 0)


def when_label(event: calendars.Event, now: datetime) -> str:
    minutes = round((event.starts - now).total_seconds() / 60)
    if minutes >= 2:
        return f"starts in {minutes} minutes"
    if minutes == 1:
        return "starts in a minute"
    return "is starting" if minutes >= -1 else "has started"


class Watcher:
    def __init__(self, *, ask: Callable[[str, str], None] = ask_to_record, users: Callable[[], set[str]] = camera_users,
                 recording: Callable[[], bool] = recording_now, clock: Callable[[], float] = time.monotonic):
        self.ask = ask
        self.users = users
        self.recording = recording
        self.clock = clock
        self.camera = CameraWatch()
        self.events: list[calendars.Event] = []
        self.asked_events: set[str] = set()
        self.last_calendar = float("-inf")
        self.last_asked = float("-inf")

    def check_camera(self, config: AppConfig) -> None:
        if not config.camera_prompt:
            return
        users = self.users()
        now = self.clock()
        if not self.camera.update(users, now) or self.recording():
            return
        if now - self.last_asked < 5 * 60:
            return  # a calendar reminder just asked
        event = calendars.happening(self.events)
        if event is not None:
            self.asked_events.add(event.id)
        apps = ", ".join(sorted(users))
        logger.info(f"watch: camera on ({apps}); asking to record")
        self.last_asked = now
        what = f"“{event.title}”" if event else "this meeting"
        self.ask(f"Your camera is on. Record {what}?", event.title if event else "")

    def check_calendar(self, config: AppConfig, now: Optional[datetime] = None) -> None:
        if not config.calendar_urls:
            self.events = []
            return
        if self.clock() - self.last_calendar >= CALENDAR_CHECK:
            self.last_calendar = self.clock()
            self.events = calendars.upcoming(config.calendar_urls)["events"]
        if config.calendar_remind_minutes < 0:
            return
        now = now or datetime.now().astimezone()
        lead = timedelta(minutes=config.calendar_remind_minutes)
        for event in self.events:
            if event.id in self.asked_events or not (event.starts - lead <= now < min(event.starts + LATE_GRACE, event.ends)):
                continue
            self.asked_events.add(event.id)
            if self.recording():
                continue
            logger.info("watch: a calendar meeting is starting; asking to record")
            self.last_asked = self.clock()
            self.ask(f"“{event.title}” {when_label(event, now)}. Record it?", event.title)

    def tick(self, config: AppConfig) -> None:
        for check in (self.check_calendar, self.check_camera):
            try:
                check(config)
            except Exception:  # noqa: BLE001 - keep watching
                logger.exception(f"watch: {check.__name__} failed")


class ConfigFile:
    """The settings, read again only when the file changes."""

    def __init__(self):
        self.path = get_config_path()
        self.stamp: Optional[float] = None
        self.config = AppConfig()

    def current(self) -> AppConfig:
        try:
            stamp = self.path.stat().st_mtime
        except OSError:
            stamp = None
        if stamp != self.stamp:
            self.stamp = stamp
            self.config = load_config()
        return self.config


def main() -> int:
    setup_logging(debug=False)
    settings = ConfigFile()
    watcher = Watcher()
    logger.info("watch: started")
    while True:
        config = settings.current()
        if not wanted(config):
            logger.info("watch: nothing to watch for; exiting")
            return 0
        watcher.tick(config)
        time.sleep(TICK)


# -- the service -----------------------------------------------------------------


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10)


def service_installed() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        return "not-found" not in _systemctl("show", "-p", "LoadState", "--value", SERVICE).stdout
    except (OSError, subprocess.SubprocessError):
        return False


def sync_service(config: AppConfig) -> Optional[str]:
    """Start or stop the service to match the settings. Returns a problem to show."""
    if not wanted(config):
        if service_installed():
            try:
                _systemctl("disable", "--now", SERVICE)
            except (OSError, subprocess.SubprocessError):
                pass
        return None
    if not service_installed():
        return ("The background watcher isn't installed, so this only works after you run "
                "integrations/desktop/install.sh.")
    try:
        result = _systemctl("enable", "--now", SERVICE)
        if result.returncode == 0:
            # Already running: it picks up the change itself. Stopped: start it.
            _systemctl("start", SERVICE)
            return None
        return f"The background watcher couldn't start: {result.stderr.strip()}"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"The background watcher couldn't start: {exc}"


def run() -> None:
    sys.exit(main())


if __name__ == "__main__":
    run()
