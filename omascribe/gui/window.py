"""The desktop window: a WebKit view of ``web/`` with a small Python API.

The page calls ``api.<method>(args)`` through a WebKit message handler and gets
a promise back. It is served from a private ``omascribe://`` scheme, has no
network access (see the CSP in index.html), and links open in the browser.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2
except (ImportError, ValueError) as exc:
    sys.exit(
        f"The Omascribe window needs GTK 3 and WebKitGTK 4.1 ({exc}).\n"
        "Install webkit2gtk-4.1 with your package manager, then: pip install -e '.[desktop]'"
    )

from ..config import load_config
from ..logger import get_logger, setup_logging
from . import settings
from .controller import Controller
from .library import Conflict, Library, data_dir, resolve_dir

logger = get_logger(__name__)

APP_ID = "org.omascribe.Omascribe"
WEB_DIR = Path(__file__).parent / "web"
HOME_URI = "omascribe://app/index.html"
APPEARANCES = ("system", "light", "dark")
BACKGROUND = {"light": "#fcfcfa", "dark": "#1b1d1c"}  # --page in app.css


def system_is_dark() -> bool:
    from ..theme import load_omarchy_colors

    return load_omarchy_colors().get("mode", "dark") != "light"


class Preferences:
    """Window-only settings, separate from the recorder's config file."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.values = {}
        if not isinstance(self.values, dict):
            self.values = {}

    @property
    def appearance(self) -> str:
        value = self.values.get("appearance")
        return value if value in APPEARANCES else "system"

    def set(self, key: str, value) -> None:
        self.values[key] = value
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.values, indent=2), encoding="utf-8")


def slow(method):
    """Run off the window's thread: starting and stopping audio takes a while."""
    method.slow = True
    return method


class Api:
    """Methods the page can call. Every public method here is reachable."""

    def __init__(self, window: "Window", controller: Controller, preferences: Preferences):
        self._window = window
        self._controller = controller
        self._library = controller.library
        self._preferences = preferences

    def list(self, query: str = "") -> list:
        return self._controller.items(query)

    def get(self, kind: str, id: str) -> dict:
        return self._controller.note(kind, id)

    def save_draft(self, id: str | None, title: str, body: str) -> dict:
        return self._library.save_draft(id, title, body)

    def save_meeting(self, id: str, version: str, title: str | None = None,
                     mine: str | None = None, ai: str | None = None) -> dict:
        try:
            return self._library.save_meeting(id, version, title, mine, ai)
        except Conflict:
            return {"conflict": True}

    def delete(self, kind: str, id: str) -> None:
        if kind == "draft":
            self._controller.delete_draft(id)
        else:
            self._library.delete_meeting(id)

    def recording(self) -> dict | None:
        return self._controller.recording()

    @slow
    def calendar(self) -> dict:
        return self._controller.calendar()

    def live_lines(self) -> list:
        return self._controller.live_lines()

    @slow
    def start(self, id: str) -> None:
        self._controller.start(id)

    @slow
    def stop(self) -> None:
        self._controller.stop()

    @slow
    def discard(self) -> None:
        self._controller.discard()

    @slow
    def enable_live(self) -> None:
        self._controller.enable_live()

    def keep_recording(self) -> None:
        self._controller.keep_recording()

    def retry(self, kind: str, id: str) -> None:
        self._controller.retry(kind, id)

    def dismiss(self, id: str) -> None:
        self._controller.dismiss(id)

    def ready(self) -> dict | None:
        """The page is up. Returns where to go first, if somewhere special."""
        return self._window.page_ready()

    @slow
    def settings(self) -> dict:
        return settings.describe()

    @slow
    def change_settings(self, changes: dict) -> dict:
        return self._controller.change_settings(changes)

    def choose_folder(self, key: str, label: str) -> None:
        """Opens the system's folder dialog; a "settings" event follows a choice."""
        self._window.choose_folder(key, label)

    def set_appearance(self, value: str) -> str:
        if value not in APPEARANCES:
            raise ValueError("Unknown appearance")
        self._preferences.set("appearance", value)
        return self._window.apply_appearance(value)

    def open_link(self, url: str) -> None:
        open_external(url)

    def close_seen(self) -> None:
        """The page got the close request and will call close() if it's time."""
        self._window.close_seen()

    def close(self) -> None:
        self._window.leave()


def move_to_trash(path: Path) -> None:
    Gio.File.new_for_path(str(path)).trash(None)


def open_external(url: str) -> None:
    if urlparse(url).scheme in ("http", "https", "mailto"):
        Gio.AppInfo.launch_default_for_uri(url, None)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="Omascribe")
        self.set_default_size(1080, 780)
        config = load_config()
        self.preferences = Preferences(data_dir() / "window.json")
        library = Library(resolve_dir(config.notes_dir), resolve_dir(config.transcripts_dir), trash=move_to_trash)
        self.controller = Controller(library, emit=lambda event: GLib.idle_add(self._send, event))
        self.api = Api(self, self.controller, self.preferences)

        context = WebKit2.WebContext.new_ephemeral()
        security = context.get_security_manager()
        security.register_uri_scheme_as_secure("omascribe")
        security.register_uri_scheme_as_cors_enabled("omascribe")
        context.register_uri_scheme("omascribe", self._serve)

        manager = WebKit2.UserContentManager()
        manager.connect("script-message-with-reply-received::api", self._on_call)
        manager.register_script_message_handler_with_reply("api", None)

        self.web = WebKit2.WebView(web_context=context, user_content_manager=manager)
        settings = self.web.get_settings()
        settings.set_enable_developer_extras("--dev" in sys.argv)
        settings.set_enable_write_console_messages_to_stdout("--dev" in sys.argv)
        theme = self.apply_appearance(self.preferences.appearance)
        boot = json.dumps({"appearance": self.preferences.appearance, "theme": theme})
        manager.add_script(WebKit2.UserScript(
            f"window.__BOOT__ = {boot}; document.documentElement.dataset.theme = {json.dumps(theme)};",
            WebKit2.UserContentInjectedFrames.TOP_FRAME,
            WebKit2.UserScriptInjectionTime.START, None, None,
        ))
        self.web.connect("decide-policy", self._on_policy)
        self.web.connect("context-menu", lambda *_: "--dev" not in sys.argv)
        self.connect("delete-event", self._on_close)
        self.web.connect("web-process-terminated", self._on_crash)
        self._close_timer = 0
        self._leaving = False
        self._page_ready = False
        self._first_place: dict | None = None
        self._dialog = None
        GLib.timeout_add(500, self._tick)
        self.add(self.web)
        self.web.load_uri(HOME_URI)

    def go(self, place: dict) -> None:
        """Show a place: now, or as soon as the page is up."""
        if self._page_ready:
            self._send({"type": "go", **place})
        else:
            self._first_place = place

    def page_ready(self) -> dict | None:
        self._page_ready = True
        place, self._first_place = self._first_place, None
        return place

    def choose_folder(self, key: str, label: str) -> None:
        if key not in settings.FOLDERS:
            raise ValueError("Not a folder setting")
        dialog = Gtk.FileChooserNative.new(f"{label} folder", self, Gtk.FileChooserAction.SELECT_FOLDER, "Choose", "Cancel")
        current = resolve_dir(getattr(load_config(), key))
        if current.is_dir():
            dialog.set_current_folder(str(current))

        def chosen(_dialog, response) -> None:
            self._dialog = None
            if response != Gtk.ResponseType.ACCEPT:
                return
            try:
                page = self.controller.change_settings({key: dialog.get_filename()})
                self._send({"type": "settings", "page": page})
            except Exception as exc:
                self._send({"type": "notice", "message": str(exc)})

        dialog.connect("response", chosen)
        self._dialog = dialog  # it vanishes if nothing holds it
        dialog.show()

    def apply_appearance(self, value: str) -> str:
        theme = value if value != "system" else ("dark" if system_is_dark() else "light")
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", theme == "dark")
        colour = Gdk.RGBA()
        colour.parse(BACKGROUND[theme])
        self.web.set_background_color(colour)  # no white flash while loading
        return theme

    def _serve(self, request: WebKit2.URISchemeRequest) -> None:
        path = (WEB_DIR / unquote(request.get_path()).lstrip("/")).resolve()
        if not path.is_relative_to(WEB_DIR.resolve()) or not path.is_file():
            request.finish_error(GLib.Error.new_literal(Gio.io_error_quark(), "Not found", Gio.IOErrorEnum.NOT_FOUND))
            return
        data = path.read_bytes()
        mime = "font/woff2" if path.suffix == ".woff2" else mimetypes.guess_type(path.name)[0]
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
        request.finish(stream, len(data), mime or "application/octet-stream")

    def _on_crash(self, web, _reason) -> None:
        """The page's process died. The recording isn't in it, so just reload."""
        self._page_ready = False
        web.load_uri(HOME_URI)

    def _tick(self) -> bool:
        try:
            self.controller.tick()
        except Exception:  # noqa: BLE001 - the timer has to survive
            logger.exception("desktop: tick failed")
        return True

    def _send(self, event: dict) -> bool:
        """Deliver an event from the controller to the page."""
        if event["type"] == "idle" and self._leaving:
            self.destroy()
            return False
        # json.dumps escapes non-ASCII, so this is always a valid JS literal.
        self._run_js(f"window.omascribeEvent && window.omascribeEvent({json.dumps(event)})")
        return False

    def _run_js(self, code: str) -> None:
        self.web.evaluate_javascript(code, -1, None, None, None, None)

    def _on_call(self, _manager, value, reply) -> bool:
        """Answer with JSON text: ``{"ok": …}`` or ``{"error": …}``."""
        context = value.get_context()

        def answer(result: dict) -> bool:
            reply.return_value(context.evaluate(f"({json.dumps(json.dumps(result))})", -1))
            return False

        def run() -> dict:
            try:
                return {"ok": getattr(self.api, name)(**args)}
            except FileNotFoundError:
                return {"error": "That note no longer exists."}
            except Exception as exc:
                logger.error(f"desktop: {name} failed: {exc}", exc_info=True)
                return {"error": str(exc)}

        call = json.loads(value.to_string())
        name, args = call["method"], call.get("args", {})
        method = None if name.startswith("_") else getattr(Api, name, None)
        if not callable(method):
            answer({"error": "Unknown method"})
        elif getattr(method, "slow", False):
            threading.Thread(target=lambda: GLib.idle_add(answer, run()), name=name).start()
        else:
            answer(run())
        return True

    def _on_policy(self, _web, decision, kind) -> bool:
        if kind == WebKit2.PolicyDecisionType.RESPONSE:
            return False
        uri = decision.get_navigation_action().get_request().get_uri()
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and uri.startswith("omascribe://app/"):
            return False
        decision.ignore()
        open_external(uri)
        return True

    # Closing. The page saves what was just typed and asks about a running
    # recording, then calls close(), which lands in leave().

    def _on_close(self, *_args) -> bool:
        if not self._close_timer:
            self._close_timer = GLib.timeout_add(1500, self._page_is_stuck)
            self._run_js("window.omascribeClose()")
        return True

    def close_seen(self) -> None:
        if self._close_timer:
            GLib.source_remove(self._close_timer)
            self._close_timer = 0

    def _page_is_stuck(self) -> bool:
        self._close_timer = 0
        logger.warning("desktop: the page didn't answer a close request")

        def finish() -> None:
            self.controller.stop()
            GLib.idle_add(self.leave)

        threading.Thread(target=finish).start()
        return False

    def leave(self) -> None:
        """Close, or if a note is still being made, finish it out of sight."""
        if self.controller.is_recording:
            return
        if self.controller.is_processing:
            self._leaving = True
            self.hide()
        else:
            self.destroy()

    def come_back(self) -> None:
        self._leaving = False
        self.show_all()
        self.present()
        # Hyprland doesn't let a window raise itself, so ask Omarchy to.
        focus = shutil.which("omarchy-launch-or-focus")
        if focus and self.get_mapped() and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            subprocess.Popen([focus, APP_ID, "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Application(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.window: Window | None = None
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, number, self._on_signal)

    def do_activate(self) -> None:
        if self.window is None:
            self.window = Window(self)
            self.window.connect("destroy", self._on_destroy)
        self.window.come_back()

    def do_command_line(self, command_line) -> int:
        """Runs in the first instance, also for commands given to later ones."""
        args = parse_args(command_line.get_arguments()[1:])
        self.activate()
        if args.record:
            self.window.go({"to": "record", "title": args.title or ""})
        elif args.settings:
            self.window.go({"to": "settings"})
        elif args.open:
            self.window.go({"to": "note", "id": Path(args.open).stem})
        return 0

    def _on_destroy(self, window: Window) -> None:
        self.window = None
        window.controller.shutdown()
        self.quit()

    def _on_signal(self) -> bool:
        if self.window is not None:
            self.window.destroy()
        self.quit()
        return False


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="omascribe-desktop", description="The Omascribe window. If it's already open, it comes to the front.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--record", action="store_true", help="start recording a meeting (or show the one being recorded)")
    where.add_argument("--settings", action="store_true", help="show the settings")
    where.add_argument("--open", metavar="NOTE", help="show a meeting, given its Markdown file")
    parser.add_argument("--title", help="with --record: the title for a new note, such as the meeting's name")
    parser.add_argument("--dev", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def run() -> None:
    parse_args(sys.argv[1:])  # complain about mistakes here, not in the running instance
    setup_logging(debug=False)
    GLib.set_prgname(APP_ID)  # the Wayland app id, for window rules and the launcher
    GLib.set_application_name("Omascribe")
    Gtk.Window.set_default_icon_name(APP_ID)
    sys.exit(Application().run(sys.argv))


if __name__ == "__main__":
    run()
