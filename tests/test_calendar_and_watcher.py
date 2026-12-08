"""Calendars, and the background watcher that offers to record meetings."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from omascribe import calendars, watcher
from omascribe.config import AppConfig, load_config, save_config
from omascribe.gui import settings

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 9, 58, tzinfo=UTC)

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:standup
DTSTART:20261201T100000Z
DTEND:20261201T101500Z
RRULE:FREQ=DAILY
SUMMARY:Standup
LOCATION:https://meet.google.com/abc-defg-hij
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261208
DTEND;VALUE=DATE:20261209
SUMMARY:Holiday
END:VEVENT
BEGIN:VEVENT
UID:cancelled
DTSTART:20261208T130000Z
DTEND:20261208T140000Z
STATUS:CANCELLED
SUMMARY:Cancelled thing
END:VEVENT
BEGIN:VEVENT
UID:review
DTSTART:20261208T150000Z
DTEND:20261208T160000Z
SUMMARY:Design review
DESCRIPTION:Join: https://acme.zoom.us/j/123456?pwd=x
END:VEVENT
END:VCALENDAR
"""


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def test_recurring_events_expand_and_all_day_and_cancelled_ones_are_left_out():
    events = calendars.parse(ICS, NOW - timedelta(hours=1), NOW + timedelta(days=1, hours=1))
    assert [(e.title, e.starts) for e in events] == [
        ("Standup", datetime(2026, 12, 8, 10, tzinfo=UTC)),
        ("Design review", datetime(2026, 12, 8, 15, tzinfo=UTC)),
        ("Standup", datetime(2026, 12, 9, 10, tzinfo=UTC)),
    ]
    assert events[0].link == "https://meet.google.com/abc-defg-hij"
    assert events[1].link == "https://acme.zoom.us/j/123456?pwd=x"
    assert events[0].id != events[2].id


def test_calendars_are_cached_and_a_broken_one_keeps_its_last_events():
    fetched = []

    def fetch(url):
        fetched.append(url)
        return ICS

    found = calendars.upcoming(["https://example.com/a.ics"], now=NOW, fetch=fetch)
    assert [e.title for e in found["events"]][:2] == ["Standup", "Design review"] and not found["problems"]
    calendars.upcoming(["https://example.com/a.ics"], now=NOW, fetch=fetch)
    assert len(fetched) == 1  # the second time came from the cache

    def broken(url):
        raise OSError("network down")

    found = calendars.upcoming(["https://example.com/a.ics"], now=NOW, fetch=broken, refresh=True)
    assert found["events"] and found["problems"] == ["example.com: network down"]
    assert "a.ics" not in calendars.cache_path().read_text()  # the secret address isn't stored
    assert oct(calendars.cache_path().stat().st_mode & 0o777) == "0o600"


def test_the_meeting_happening_now_is_found_a_little_early():
    events = calendars.parse(ICS, NOW - timedelta(hours=1), NOW + timedelta(days=1))
    assert calendars.happening(events, NOW).title == "Standup"  # starts in 2 minutes
    assert calendars.happening(events, NOW - timedelta(minutes=10)) is None


def test_describing_a_calendar_hides_its_secret_address():
    url = "https://calendar.google.com/calendar/ical/me%40gmail.com/private-abc123/basic.ics"
    assert calendars.describe_url(url) == "Google Calendar"
    assert calendars.valid_url("webcal://p01-caldav.icloud.com/x") and not calendars.valid_url("file:///etc/passwd")


# -- the camera ------------------------------------------------------------------


def test_the_camera_is_asked_about_once_per_time_it_comes_on():
    camera = watcher.CameraWatch()
    assert not camera.update({"chrome"}, 0)
    assert camera.update({"chrome"}, watcher.CAMERA_SETTLE)
    assert not camera.update({"chrome"}, 100)
    assert not camera.update(set(), 101)  # a blip off doesn't ask again
    assert not camera.update({"chrome"}, 110) and not camera.update({"chrome"}, 120)
    camera.update(set(), 130)
    camera.update(set(), 130 + watcher.CAMERA_REARM)
    camera.update({"chrome"}, 300)
    assert camera.update({"chrome"}, 300 + watcher.CAMERA_SETTLE)


def test_camera_users_are_found_in_proc_but_not_the_programs_that_keep_it_open(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "pipewire_camera_users", set)
    proc = tmp_path / "proc"
    for pid, name, target in [(10, "chrome", "/dev/video0"), (11, "pipewire", "/dev/video0"),
                              (12, "firefox", "/dev/null"), (13, "zoom", "/dev/video4")]:
        (proc / str(pid) / "fd").mkdir(parents=True)
        (proc / str(pid) / "comm").write_text(name + "\n")
        os.symlink(target, proc / str(pid) / "fd" / "3")
    (proc / "self").mkdir()
    assert watcher.camera_users(proc) == {"chrome", "zoom"}


class World:
    def __init__(self):
        self.asked = []
        self.users = set()
        self.recording = False
        self.time = 0.0
        self.watcher = watcher.Watcher(ask=lambda body, title: self.asked.append((body, title)),
                                       users=lambda: self.users, recording=lambda: self.recording,
                                       clock=lambda: self.time)


def test_the_camera_asks_to_record_and_names_the_meeting_from_the_calendar():
    world = World()
    world.watcher.events = calendars.parse(ICS, NOW - timedelta(hours=1), NOW + timedelta(days=1))
    world.watcher.last_calendar = float("inf")  # don't fetch
    config = AppConfig(camera_prompt=True)
    world.users = {"chrome"}
    world.watcher.check_camera(config)
    world.time = watcher.CAMERA_SETTLE
    original = calendars.happening
    calendars.happening = lambda events, now=None: original(events, NOW)
    try:
        world.watcher.check_camera(config)
    finally:
        calendars.happening = original
    assert world.asked == [("Your camera is on. Record “Standup”?", "Standup")]


def test_the_camera_stays_quiet_while_recording_or_when_turned_off():
    world = World()
    world.users = {"chrome"}
    world.watcher.check_camera(AppConfig(camera_prompt=False))
    world.recording = True
    for world.time in (0, 10):
        world.watcher.check_camera(AppConfig(camera_prompt=True))
    assert world.asked == []


def test_a_calendar_meeting_is_offered_once_at_the_chosen_time(monkeypatch):
    monkeypatch.setattr(calendars, "upcoming", lambda urls: {
        "events": calendars.parse(ICS, NOW - timedelta(hours=1), NOW + timedelta(days=1)), "problems": []})
    world = World()
    config = AppConfig(calendar_urls=["https://example.com/a.ics"], calendar_remind_minutes=1)
    world.watcher.check_calendar(config, now=NOW)  # 2 minutes before: too early
    assert world.asked == []
    world.watcher.check_calendar(config, now=NOW + timedelta(minutes=1))
    world.watcher.check_calendar(config, now=NOW + timedelta(minutes=2))
    assert world.asked == [("“Standup” starts in a minute. Record it?", "Standup")]
    # Then the camera comes on for the same meeting: it doesn't ask again straight away.
    world.users = {"chrome"}
    config.camera_prompt = True
    world.watcher.check_camera(config)
    world.time += watcher.CAMERA_SETTLE
    world.watcher.check_camera(config)
    assert len(world.asked) == 1


def test_a_calendar_meeting_is_not_offered_while_recording_or_long_after_it_started(monkeypatch):
    monkeypatch.setattr(calendars, "upcoming", lambda urls: {
        "events": calendars.parse(ICS, NOW - timedelta(hours=1), NOW + timedelta(days=1)), "problems": []})
    world = World()
    config = AppConfig(calendar_urls=["https://example.com/a.ics"], calendar_remind_minutes=0)
    world.watcher.check_calendar(config, now=NOW + timedelta(minutes=14))  # standup is ending; review is later
    world.recording = True
    world.watcher.check_calendar(config, now=datetime(2026, 12, 8, 15, tzinfo=UTC))
    assert world.asked == []


def test_the_watcher_runs_only_when_something_is_turned_on():
    assert not watcher.wanted(AppConfig())
    assert watcher.wanted(AppConfig(camera_prompt=True))
    assert watcher.wanted(AppConfig(calendar_urls=["https://x/a.ics"]))
    assert not watcher.wanted(AppConfig(calendar_urls=["https://x/a.ics"], calendar_remind_minutes=-1))


def test_the_record_button_keeps_a_calendar_title_one_argument(monkeypatch):
    ran = []
    monkeypatch.setattr(watcher.shutil, "which", lambda name: f"/bin/{name}" if name == "omarchy-notification-send" else None)
    watcher.ask_to_record("Record it?", "Board; rm -rf ~", run=lambda command, **kw: ran.append(command))
    command = ran[0]
    assert command[command.index("--with"):] == ["--with", "--title", "Board; rm -rf ~"]
    assert command[command.index("--action"):command.index("--with")][-1] == "--record"


# -- settings --------------------------------------------------------------------


@pytest.fixture
def page(monkeypatch):
    monkeypatch.setattr(settings, "list_input_devices", lambda: [])
    monkeypatch.setattr(settings, "list_output_devices", lambda: [])
    monkeypatch.setattr(settings, "check_ollama_installed", lambda: False)
    synced = []
    monkeypatch.setattr(watcher, "sync_service", lambda config: synced.append(config) or None)
    monkeypatch.setattr(watcher, "service_installed", lambda: True)
    save_config(AppConfig(ai_provider="none"))
    return synced


def field(page, key):
    return next((f for s in page["sections"] for f in s["fields"] if f["key"] == key), None)


def test_calendars_are_added_and_removed_from_the_settings(page, monkeypatch):
    checked = []
    monkeypatch.setattr(calendars, "check", lambda url: checked.append(url) or 3)
    url = "https://calendar.google.com/calendar/ical/x/private-secret/basic.ics"
    shown = settings.change({"calendar_add": url})
    assert load_config().calendar_urls == [url] and checked == [url]
    assert field(shown, "calendar_add")["calendars"] == [{"index": 0, "label": "Google Calendar"}]
    assert "private-secret" not in str(shown)
    assert field(shown, "calendar_remind_minutes")["value"] == 1
    assert len(page) == 1  # the watcher was started
    settings.change({"calendar_remove": 0})
    assert load_config().calendar_urls == []


@pytest.mark.parametrize("url", ["not a url", "file:///etc/passwd"])
def test_a_wrong_calendar_address_is_refused(page, url):
    with pytest.raises(ValueError):
        settings.change({"calendar_add": url})
    assert load_config().calendar_urls == []


def test_an_unreadable_calendar_is_refused(page, monkeypatch):
    def broken(url):
        raise ValueError("That address didn't return a calendar (.ics)")

    monkeypatch.setattr(calendars, "check", broken)
    with pytest.raises(ValueError, match="couldn't be read"):
        settings.change({"calendar_add": "https://example.com/page.html"})


def test_turning_on_the_camera_prompt_starts_the_watcher(page):
    settings.change({"camera_prompt": True})
    assert load_config().camera_prompt and page[-1].camera_prompt
