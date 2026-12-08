"""Meetings from your calendars, read from their private iCal (.ics) addresses.

Google Calendar, Outlook, iCloud and Fastmail all give each calendar a secret
address that serves it as an .ics file, so this needs no sign-in. Events are
fetched at most every few minutes and cached in the state folder, shared by the
window and the background watcher. The cache is keyed by a hash of each address,
so the address itself (which gives anyone who has it read access) isn't copied
there.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

from .logger import get_logger

logger = get_logger(__name__)

REFRESH_SECONDS = 10 * 60
DAYS_AHEAD = 2  # today and tomorrow
MAX_BYTES = 20 * 1024 * 1024
TIMEOUT = 20
SCHEMES = ("https", "http", "webcal")
MEETING_LINK = re.compile(
    r"https://(?:[\w-]+\.)?(?:zoom\.us/[jw]/|meet\.google\.com/|teams\.microsoft\.com/l/meetup-join/|"
    r"teams\.live\.com/meet/|[\w-]+\.webex\.com/|whereby\.com/|meet\.jit\.si/)[^\s<>\"']+"
)


@dataclass
class Event:
    id: str
    title: str
    start: str  # ISO 8601 with offset
    end: str
    link: str = ""

    @property
    def starts(self) -> datetime:
        return datetime.fromisoformat(self.start)

    @property
    def ends(self) -> datetime:
        return datetime.fromisoformat(self.end)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "omascribe"


def cache_path() -> Path:
    return state_dir() / "calendar.json"


def valid_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return parsed.scheme in SCHEMES and bool(parsed.netloc)


def describe_url(url: str) -> str:
    """Where a calendar lives, without the secret part of its address."""
    parsed = urlparse(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    if "google.com" in host:
        return "Google Calendar"
    if "outlook" in host or "office365" in host or "live.com" in host:
        return "Outlook"
    if "icloud.com" in host:
        return "iCloud"
    if "fastmail" in host:
        return "Fastmail"
    return host


def _key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:24]


def _fetch(url: str) -> bytes:
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    request = urllib.request.Request(url, headers={"User-Agent": "Omascribe", "Accept": "text/calendar"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 - checked scheme
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("The calendar is too large")
    if b"BEGIN:VCALENDAR" not in data[:4096]:
        raise ValueError("That address didn't return a calendar (.ics)")
    return data


def _meeting_link(component) -> str:
    for field in ("X-GOOGLE-CONFERENCE", "URL", "LOCATION", "DESCRIPTION"):
        value = component.get(field)
        if value:
            found = MEETING_LINK.search(str(value))
            if found:
                return found.group(0)
    return ""


def parse(data: bytes, start: datetime, end: datetime) -> list[Event]:
    """Timed events overlapping [start, end), recurrences expanded. All-day
    events (holidays, out of office) and cancelled ones are left out."""
    import icalendar
    import recurring_ical_events

    calendar = icalendar.Calendar.from_ical(data)
    events = []
    for component in recurring_ical_events.of(calendar).between(start, end):
        began = component.get("DTSTART")
        if began is None or not isinstance(began.dt, datetime):
            continue  # all day
        if str(component.get("STATUS", "")).upper() == "CANCELLED":
            continue
        first = _aware(began.dt)
        finished = component.get("DTEND")
        if finished is not None and isinstance(finished.dt, datetime):
            last = _aware(finished.dt)
        else:
            duration = component.get("DURATION")
            last = first + (duration.dt if duration is not None else timedelta(0))
        title = str(component.get("SUMMARY") or "").strip() or "Untitled event"
        uid = str(component.get("UID") or title)
        events.append(Event(
            id=f"{uid}@{first.astimezone(timezone.utc).isoformat()}",
            title=title, start=first.isoformat(), end=last.isoformat(), link=_meeting_link(component),
        ))
    events.sort(key=lambda e: (e.starts, e.title))
    return events


def check(url: str) -> int:
    """Read a calendar once, raising if it can't be. Returns how many events it has soon."""
    now = datetime.now().astimezone()
    return len(parse(_fetch(url), now - timedelta(hours=12), now + timedelta(days=DAYS_AHEAD + 1)))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.astimezone()  # floating: local time


def _read_cache() -> dict:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(data: dict) -> None:
    path = cache_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".calendar-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def upcoming(urls: Iterable[str], *, refresh: bool = False, now: Optional[datetime] = None,
             fetch=_fetch) -> dict:
    """``{"events": [...], "problems": [...]}``: events not over yet, from now
    to the end of tomorrow, soonest first. A calendar that can't be read keeps
    its last events and adds a problem."""
    now = now or datetime.now().astimezone()
    window_start = now - timedelta(hours=12)
    window_end = datetime.combine(now.date() + timedelta(days=DAYS_AHEAD), datetime.min.time()).astimezone()
    cache = _read_cache().get("calendars", {})
    fresh: dict = {}
    problems = []
    changed = False
    for url in dict.fromkeys(u.strip() for u in urls if u.strip()):
        key = _key(url)
        entry = cache.get(key) or {}
        stale = time.time() - entry.get("fetched_at", 0) >= REFRESH_SECONDS
        covers = entry.get("until", "") >= window_end.isoformat()
        if refresh or stale or not covers:
            try:
                events = parse(fetch(url), window_start, window_end + timedelta(days=1))
                entry = {"fetched_at": time.time(), "until": (window_end + timedelta(days=1)).isoformat(),
                         "events": [asdict(e) for e in events], "error": ""}
            except Exception as exc:  # noqa: BLE001 - a broken feed mustn't stop the others
                logger.warning(f"calendar: couldn't read {describe_url(url)}: {exc}")
                # Try again in a minute, not straight away.
                entry = {**entry, "fetched_at": time.time() - REFRESH_SECONDS + 60, "error": str(exc)}
            changed = True
        if entry.get("error"):
            problems.append(f"{describe_url(url)}: {entry['error']}")
        fresh[key] = entry
    if changed or set(fresh) != set(cache):
        try:
            _write_cache({"calendars": fresh})
        except OSError as exc:
            logger.warning(f"calendar: couldn't save the cache: {exc}")

    seen = set()
    events = []
    for entry in fresh.values():
        for raw in entry.get("events", []):
            event = Event(**raw)
            if event.id in seen or event.ends <= now or event.starts >= window_end:
                continue
            seen.add(event.id)
            events.append(event)
    events.sort(key=lambda e: (e.starts, e.title))
    return {"events": events, "problems": problems}


def happening(events: Iterable[Event], now: Optional[datetime] = None,
              early: timedelta = timedelta(minutes=5)) -> Optional[Event]:
    """The event going on now (or about to start), the most recent start first."""
    now = now or datetime.now().astimezone()
    current = [e for e in events if e.starts - early <= now < e.ends]
    return max(current, key=lambda e: e.starts) if current else None


def as_page(events: Iterable[Event]) -> list[dict]:
    return [asdict(e) for e in events]

