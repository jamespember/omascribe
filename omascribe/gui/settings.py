"""The settings page: what it shows, and saving one change at a time.

The page draws whatever :func:`describe` returns and sends changes back as
``{config field: value}``. API keys go in but never come out. A change that
can't be saved yet because it needs a key comes back as ``pending``, and the
page sends it again together with the key.
"""

from __future__ import annotations

import os
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import Optional

import yaml

from ..ai_summarizer import (
    AnthropicSummarizer, AssemblyAISummarizer, ClaudeCodeSummarizer, CopilotSummarizer, DeepInfraSummarizer,
    OpenAISummarizer, OpenRouterSummarizer,
)
from .. import calendars, watcher
from ..config import AppConfig, get_config_path, load_config, save_config, validate_config
from ..live_transcriber import LOCAL_MODELS, model_installed
from ..ollama_utils import check_ollama_installed, get_installed_models
from ..recorder import list_input_devices, list_output_devices
from .library import resolve_dir

FOLDERS = ("notes_dir", "recordings_dir", "transcripts_dir")
KEYS = {
    "openai_api_key": ("OpenAI", "OPENAI_API_KEY"),
    "anthropic_api_key": ("Anthropic", "ANTHROPIC_API_KEY"),
    "openrouter_api_key": ("OpenRouter", "OPENROUTER_API_KEY"),
    "assemblyai_api_key": ("AssemblyAI", "ASSEMBLYAI_API_KEY"),
    "deepinfra_api_key": ("DeepInfra", "DEEPINFRA_API_KEY"),
}
EDITABLE = {
    "recording_mode", "mic_device", "system_device", "auto_stop_minutes", "live_transcription", "live_engine",
    "live_local_model", "transcriber", "whisper_model", "whisper_device", "ai_provider", "ai_model", *FOLDERS, *KEYS,
    "camera_prompt", "calendar_remind_minutes", "calendar_add", "calendar_remove",
}
WATCHED = {"camera_prompt", "calendar_urls", "calendar_remind_minutes"}

# provider: (label, summarizer, Python package it needs)
PROVIDERS = {
    "claude-code": ("Claude Code", ClaudeCodeSummarizer, None),
    "anthropic": ("Anthropic", AnthropicSummarizer, "anthropic"),
    "openai": ("OpenAI", OpenAISummarizer, "openai"),
    "openrouter": ("OpenRouter", OpenRouterSummarizer, "openrouter"),
    "assemblyai": ("AssemblyAI", AssemblyAISummarizer, "openai"),
    "deepinfra": ("DeepInfra", DeepInfraSummarizer, "openai"),
    "copilot": ("GitHub Copilot", CopilotSummarizer, "openai"),
    "local": ("Ollama on this computer", None, None),
    "none": ("No summaries", None, None),
}
WHISPER_MODELS = {
    "tiny": "Tiny (fastest, least accurate)", "base": "Base", "small": "Small", "medium": "Medium",
    "large": "Large (slowest, most accurate)",
}


def resolved(config: AppConfig) -> AppConfig:
    """The config with its folders made absolute. The default ones are created
    when missing; a folder someone chose must exist, or it may be a typo or an
    unmounted drive."""
    folders = {name: resolve_dir(getattr(config, name)) for name in FOLDERS}
    for name, path in folders.items():
        if getattr(config, name) == getattr(AppConfig, name):
            path.mkdir(parents=True, exist_ok=True)
    return replace(config, **{name: str(path) for name, path in folders.items()})


def load_for_editing() -> AppConfig:
    """Like load_config, but refuses a file it can't read: falling back to the
    defaults and then saving would wipe the real settings."""
    path = get_config_path()
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise ValueError(f"{path} has a mistake in it, so it can't be changed from here.") from exc
        if data is not None and not isinstance(data, dict):
            raise ValueError(f"{path} doesn't look like an Omascribe settings file.")
    return load_config()


def _has_key(config: AppConfig, name: str) -> bool:
    return bool(getattr(config, name) or os.getenv(KEYS[name][1]))


def _missing_keys(config: AppConfig) -> list[str]:
    needed = []
    if f"{config.ai_provider}_api_key" in KEYS:
        needed.append(f"{config.ai_provider}_api_key")
    if config.transcriber == "assemblyai" or (config.live_transcription and config.live_engine == "assemblyai"):
        needed.append("assemblyai_api_key")
    return [name for name in dict.fromkeys(needed) if not _has_key(config, name)]


def _ollama_models() -> list[str]:
    try:
        return [model.name for model in get_installed_models()] if check_ollama_installed() else []
    except Exception:  # noqa: BLE001 - Ollama not running
        return []


def change(changes: dict) -> dict:
    """Validate and save. Returns the page to show next."""
    unknown = set(changes) - EDITABLE
    if unknown:
        raise ValueError(f"Not a setting: {', '.join(sorted(unknown))}")
    before = load_for_editing()
    changes = {k: v.strip() if isinstance(v, str) else v for k, v in changes.items()}
    changes = _calendar_changes(before, changes)
    after = replace(before, **changes)

    if "ai_provider" in changes and after.ai_provider != before.ai_provider and "ai_model" not in changes:
        summarizer = PROVIDERS.get(after.ai_provider, (None, None, None))[1]
        if summarizer is not None and after.ai_model not in summarizer.MODELS:
            models = list(summarizer.MODELS)
            after.ai_model = "sonnet" if "sonnet" in models else models[0]
        elif after.ai_provider == "local":
            installed = _ollama_models()
            if not installed:
                raise ValueError("Ollama has no models yet. Install one first, for example: ollama pull llama3.2:3b")
            after.ai_model = after.ollama_model if after.ollama_model in installed else installed[0]

    missing = [name for name in _missing_keys(after) if name not in _missing_keys(before)]
    if missing:
        return {**describe(after, required=missing), "pending": changes}

    valid, error = validate_config(resolved(after))
    if not valid and validate_config(resolved(before)) != (False, error):  # don't block on an older problem
        raise ValueError((error or "That can't be saved.").splitlines()[0])
    if after != before:
        save_config(after)
    problem = None
    if any(getattr(after, key) != getattr(before, key) for key in WATCHED):
        problem = watcher.sync_service(after)
    return describe(after, watcher_problem=problem)


def _calendar_changes(config: AppConfig, changes: dict) -> dict:
    """Adding and removing a calendar become a new list of addresses. A new one
    is read straight away, so a wrong address is caught here."""
    changes = dict(changes)
    urls = list(config.calendar_urls)
    if "calendar_remove" in changes:
        index = changes.pop("calendar_remove")
        if not isinstance(index, int) or not 0 <= index < len(urls):
            raise ValueError("That calendar was already removed.")
        del urls[index]
        changes["calendar_urls"] = urls
    if "calendar_add" in changes:
        url = str(changes.pop("calendar_add")).strip()
        if not calendars.valid_url(url):
            raise ValueError("That isn't a calendar address. It starts with https:// or webcal:// and usually ends in .ics.")
        if url in urls:
            raise ValueError("That calendar is already added.")
        try:
            calendars.check(url)
        except ImportError as exc:
            raise ValueError("Calendars need the Python packages icalendar and recurring-ical-events. "
                             "Run integrations/desktop/install.sh to add them.") from exc
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"That calendar couldn't be read. {exc}") from exc
        changes["calendar_urls"] = [*urls, url]
    return changes


# -- what the page shows ----------------------------------------------------


def _select(key: str, label: str, value, options: list[tuple], hint: str = "") -> dict:
    if value not in [option[0] for option in options]:
        options = [*options, (value, f"{value} (set in config.yaml)")]
    return {
        "type": "select", "key": key, "label": label, "value": value, "hint": hint,
        "options": [{"value": o[0], "label": o[1], "disabled": len(o) > 2 and o[2]} for o in options],
    }


def _device(key: str, label: str, value: str, default: str, devices: list, hint: str = "") -> dict:
    options = [("", default), *((device.name, device.description) for device in devices)]
    if value and value not in [option[0] for option in options]:
        options.append((value, f"{value} (not connected)"))
    return _select(key, label, value, options, hint)


def _secret(config: AppConfig, name: str, required: list[str]) -> dict:
    label, variable = KEYS[name]
    saved = bool(getattr(config, name)) and name not in required
    hint = "" if saved or not os.getenv(variable) else f"Using {variable} from your environment."
    return {"type": "secret", "key": name, "label": f"{label} API key", "saved": saved,
            "required": name in required, "hint": hint}


def _provider_options(config: AppConfig) -> list[tuple]:
    options = []
    for key, (label, _summarizer, package) in PROVIDERS.items():
        problem = ""
        if key == "copilot" and not (config.github_copilot_token or os.getenv("GITHUB_COPILOT_TOKEN")):
            problem = "sign in from the terminal app"
        elif key == "claude-code" and not ClaudeCodeSummarizer.find_binary():
            problem = "not installed"
        elif key == "local" and not check_ollama_installed():
            problem = "not installed"
        elif package and find_spec(package) is None:
            problem = f"needs the Python package {package}"
        options.append((key, f"{label} ({problem})" if problem else label, bool(problem) and key != config.ai_provider))
    return options


def _watcher_hint(config: AppConfig) -> str:
    if not watcher.wanted(config):
        return ""
    if not watcher.service_installed():
        return "The background watcher isn't installed. Run integrations/desktop/install.sh to add it."
    return ""


def _meetings(config: AppConfig, problem: Optional[str]) -> list[dict]:
    fields = [{
        "type": "toggle", "key": "camera_prompt", "label": "Ask to record when your camera turns on",
        "value": config.camera_prompt,
        "hint": "A notification with a Record button. Omascribe never records by itself.",
    }]
    fields.append({
        "type": "calendars", "key": "calendar_add", "label": "Calendars",
        "calendars": [{"index": i, "label": calendars.describe_url(url)} for i, url in enumerate(config.calendar_urls)],
        "hint": "Paste a calendar's secret address in iCal format. In Google Calendar it's under Settings, "
                "your calendar, Integrate calendar. In Outlook, under Settings, Calendar, Shared calendars, "
                "Publish a calendar. Your meetings then show on the home page.",
    })
    if config.calendar_urls:
        fields.append(_select("calendar_remind_minutes", "Ask to record a calendar meeting", config.calendar_remind_minutes, [
            (-1, "Never"), (0, "When it starts"), (1, "A minute before"), (2, "2 minutes before"),
            (5, "5 minutes before")]))
    hint = problem or _watcher_hint(config)
    if hint:
        fields[0]["hint"] = hint
    return fields


def describe(config: Optional[AppConfig] = None, required: Optional[list[str]] = None,
             watcher_problem: Optional[str] = None) -> dict:
    config = config or load_for_editing()
    required = required or []
    shown_keys: set[str] = set()

    def secret(name: str) -> list[dict]:
        if name in shown_keys:
            return []
        shown_keys.add(name)
        return [_secret(config, name, required)]

    recording = [_select("recording_mode", "What to record", config.recording_mode, [
        ("combined", "Microphone and computer sound"), ("mic", "Microphone only"), ("system", "Computer sound only")])]
    if config.recording_mode != "system":
        recording.append(_device("mic_device", "Microphone", config.mic_device, "System default", list_input_devices()))
    if config.recording_mode != "mic":
        recording.append(_device("system_device", "Computer sound from", config.system_device,
                                 "Whichever output is playing", list_output_devices()))
    recording.append(_select("auto_stop_minutes", "Stop after silence", config.auto_stop_minutes, [
        (0, "Never"), *((m, f"After {m} minutes") for m in (5, 10, 15, 30))],
        "It warns you a minute before. Meetings can have quiet breaks, so 10 minutes or more is safest."))

    live = [{"type": "toggle", "key": "live_transcription", "label": "Show a live transcript", "value": config.live_transcription,
             "hint": "Only for following along. The note is made from a more accurate transcript after you stop."}]
    if config.live_transcription:
        live.append(_select("live_engine", "Made by", config.live_engine, [
            ("local", "This computer (free, private)"), ("assemblyai", "AssemblyAI (paid, sends audio to them)")]))
        if config.live_engine == "local":
            model = LOCAL_MODELS.get(config.live_local_model)
            hint = "" if model is None or model_installed(model) else f"Downloading about {model.size_mb} MB, once."
            live.append(_select("live_local_model", "Speech model", config.live_local_model,
                                [(m.key, m.label) for m in LOCAL_MODELS.values()], hint))
        else:
            live += secret("assemblyai_api_key")

    no_whisper = find_spec("whisper") is None
    transcription = [_select("transcriber", "Made by", config.transcriber, [
        ("whisper", "Whisper on this computer" + (" (not installed)" if no_whisper else " (free, private)"),
         no_whisper and config.transcriber != "whisper"),
        ("assemblyai", "AssemblyAI (paid, labels speakers, sends audio to them)")])]
    if config.transcriber == "whisper":
        transcription += [
            _select("whisper_model", "Whisper model", config.whisper_model, list(WHISPER_MODELS.items()),
                    "A model you haven't used before is downloaded the first time."),
            _select("whisper_device", "Run it on", config.whisper_device, [
                ("cpu", "Processor"), ("cuda", "NVIDIA graphics card"), ("auto", "Whichever works best")]),
        ]
    else:
        transcription += secret("assemblyai_api_key")

    summaries = [_select("ai_provider", "Written by", config.ai_provider, _provider_options(config))]
    summarizer = PROVIDERS.get(config.ai_provider, (None, None, None))[1]
    if summarizer is not None:
        summaries.append(_select("ai_model", "Model", config.ai_model,
                                 [(key, model["name"]) for key, model in summarizer.MODELS.items()]))
    elif config.ai_provider == "local":
        summaries.append(_select("ai_model", "Model", config.ai_model, [(name, name) for name in _ollama_models()]))
    if f"{config.ai_provider}_api_key" in KEYS:
        summaries += secret(f"{config.ai_provider}_api_key")

    home = str(Path.home())
    folders = [
        {"type": "folder", "key": key, "label": label, "hint": "",
         "value": str(resolve_dir(getattr(config, key))).replace(home, "~", 1)}
        for key, label in (("notes_dir", "Notes"), ("recordings_dir", "Recordings"), ("transcripts_dir", "Transcripts"))
    ]
    return {"sections": [
        {"title": "Recording", "fields": recording},
        {"title": "Meetings", "fields": _meetings(config, watcher_problem)},
        {"title": "Live transcript", "fields": live},
        {"title": "Transcript", "fields": transcription},
        {"title": "Summary", "fields": summaries},
        {"title": "Folders", "fields": folders},
    ]}
