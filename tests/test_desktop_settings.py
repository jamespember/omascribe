"""The desktop settings page: what it shows and what it's willing to save."""
import json
from types import SimpleNamespace

import pytest

from omascribe.config import AppConfig, get_config_path, load_config, save_config
from omascribe.gui import settings


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "list_input_devices", lambda: [SimpleNamespace(name="mic1", description="Desk mic")])
    monkeypatch.setattr(settings, "list_output_devices", lambda: [])
    monkeypatch.setattr(settings, "check_ollama_installed", lambda: False)
    save_config(AppConfig(ai_provider="none"))


def field(page, key):
    return next((f for s in page["sections"] for f in s["fields"] if f["key"] == key), None)


def test_a_change_is_saved_and_the_page_follows():
    assert field(settings.describe(), "live_engine") is None
    page = settings.change({"live_transcription": True, "auto_stop_minutes": 10, "mic_device": "mic1"})
    assert field(page, "live_engine")["value"] == "local"
    saved = load_config()
    assert (saved.live_transcription, saved.auto_stop_minutes, saved.mic_device) == (True, 10, "mic1")


def test_a_provider_without_a_key_waits_for_it_then_saves_both():
    page = settings.change({"ai_provider": "anthropic"})
    assert page["pending"] == {"ai_provider": "anthropic"} and load_config().ai_provider == "none"
    assert field(page, "anthropic_api_key")["required"]
    page = settings.change({**page["pending"], "anthropic_api_key": " sk-secret "})
    saved = load_config()
    assert "pending" not in page
    assert (saved.ai_provider, saved.ai_model, saved.anthropic_api_key) == ("anthropic", "haiku", "sk-secret")


def test_keys_never_reach_the_page():
    save_config(AppConfig(ai_provider="openai", ai_model="mini", openai_api_key="sk-secret"))
    page = settings.describe()
    assert field(page, "openai_api_key")["saved"] and "sk-secret" not in json.dumps(page)


def test_switching_provider_picks_a_model_it_has(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    settings.change({"ai_provider": "openai"})
    assert load_config().ai_model == "mini"
    settings.change({"ai_provider": "claude-code"})
    assert load_config().ai_model == "sonnet"


@pytest.mark.parametrize("bad", [{"whisper_model": "huge"}, {"notes_dir": "/nope/nope"}, {"auto_stop_minutes": -1},
                                 {"editor": "rm"}, {"ai_provider": "local"}])
def test_bad_changes_are_refused_and_nothing_is_written(bad):
    before = get_config_path().read_bytes()
    with pytest.raises(ValueError):
        settings.change(bad)
    assert get_config_path().read_bytes() == before


def test_an_older_problem_does_not_block_other_changes():
    save_config(AppConfig(ai_provider="none", notes_dir="/gone"))
    settings.change({"auto_stop_minutes": 15})
    assert load_config().auto_stop_minutes == 15


def test_a_broken_settings_file_is_not_overwritten():
    get_config_path().write_text("a: [unclosed")
    with pytest.raises(ValueError, match="mistake"):
        settings.change({"auto_stop_minutes": 5})
    assert get_config_path().read_text() == "a: [unclosed"


def test_a_value_or_device_we_do_not_list_stays_selected():
    save_config(AppConfig(ai_provider="none", auto_stop_minutes=7, mic_device="unplugged"))
    page = settings.describe()
    assert {"value": 7, "label": "7 (set in config.yaml)", "disabled": False} in field(page, "auto_stop_minutes")["options"]
    assert "not connected" in field(page, "mic_device")["options"][-1]["label"]


def test_a_brand_new_user_can_record_and_change_settings(tmp_path, monkeypatch):
    from omascribe.gui.controller import window_config

    get_config_path().unlink()
    monkeypatch.chdir(tmp_path)
    ready = window_config()
    assert ready.notes_dir == str(tmp_path / "notes") and (tmp_path / "recordings").is_dir()
    settings.change({"auto_stop_minutes": 10})
    assert load_config().notes_dir == "notes"  # still the default, not a fixed path
