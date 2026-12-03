"""The desktop window: a WebKit view of ``web/`` with a small Python API.

The page calls ``api.<method>(args)`` through a WebKit message handler and gets
a promise back. It is served from a private ``omascribe://`` scheme, has no
network access (see the CSP in index.html), and links open in the browser.
"""

from __future__ import annotations

import json
import mimetypes
import sys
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
from ..logger import get_logger
from .library import Library, data_dir, resolve_dir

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


class Api:
    """Methods the page can call. Every public method here is reachable."""

    def __init__(self, window: "Window", library: Library, preferences: Preferences):
        self._window = window
        self._library = library
        self._preferences = preferences

    def list(self, query: str = "") -> list:
        return self._library.list(query)

    def get(self, kind: str, id: str) -> dict:
        return self._library.get(kind, id)

    def save_draft(self, id: str | None, title: str, body: str) -> dict:
        return self._library.save_draft(id, title, body)

    def delete_draft(self, id: str) -> None:
        self._library.delete_draft(id)

    def set_appearance(self, value: str) -> str:
        if value not in APPEARANCES:
            raise ValueError("Unknown appearance")
        self._preferences.set("appearance", value)
        return self._window.apply_appearance(value)

    def open_link(self, url: str) -> None:
        open_external(url)

    def close(self) -> None:
        self._window.destroy()


def open_external(url: str) -> None:
    if urlparse(url).scheme in ("http", "https", "mailto"):
        Gio.AppInfo.launch_default_for_uri(url, None)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="Omascribe")
        self.set_default_size(1080, 780)
        config = load_config()
        self.preferences = Preferences(data_dir() / "window.json")
        self.api = Api(
            self,
            Library(resolve_dir(config.notes_dir), resolve_dir(config.transcripts_dir)),
            self.preferences,
        )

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
        self._closing = False
        self.add(self.web)
        self.web.load_uri(HOME_URI)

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

    def _on_call(self, _manager, value, reply) -> bool:
        """Answer with JSON text: ``{"ok": …}`` or ``{"error": …}``."""
        method = "?"
        try:
            call = json.loads(value.to_string())
            method = call["method"]
            if method.startswith("_") or not callable(getattr(Api, method, None)):
                raise ValueError("Unknown method")
            answer = {"ok": getattr(self.api, method)(**call.get("args", {}))}
        except FileNotFoundError:
            answer = {"error": "That note no longer exists."}
        except Exception as exc:
            logger.error(f"desktop: {method} failed: {exc}", exc_info=True)
            answer = {"error": str(exc)}
        reply.return_value(value.get_context().evaluate(f"({json.dumps(json.dumps(answer))})", -1))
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

    def _on_close(self, *_args) -> bool:
        """Let the page save what was just typed, then close. The timer covers
        a page that can't answer; a second close request doesn't wait."""
        if self._closing:
            return False
        self._closing = True
        self.web.evaluate_javascript("window.omascribeClose && window.omascribeClose()", -1, None, None, None, None)
        GLib.timeout_add(1500, lambda: (self.destroy(), False)[1])
        return True


class Application(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self) -> None:
        window = self.get_active_window() or Window(self)
        window.show_all()
        window.present()


def run() -> None:
    GLib.set_prgname(APP_ID)  # the Wayland app id, for window rules and the launcher
    GLib.set_application_name("Omascribe")
    sys.exit(Application().run([sys.argv[0]]))


if __name__ == "__main__":
    run()
