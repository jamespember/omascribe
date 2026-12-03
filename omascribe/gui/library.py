"""What the desktop window shows: saved meetings, transcripts and drafts.

Meetings are the Markdown notes the rest of Omascribe writes. They may be open
in Obsidian too, so an edit here rewrites only the part that changed, refuses
to overwrite a version it hasn't seen, and keeps a copy of the original.

A note that isn't a meeting yet is a draft, in its own folder. When its
recording has been processed, :meth:`Library.finish_draft` retires it.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import tempfile
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Callable, Optional

from ..logger import get_logger

logger = get_logger(__name__)

DRAFT_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
AUTO_TAGS = {"meeting", "auto-generated"}
SNIPPET_LENGTH = 140

# The lines NoteMaker puts between the title and the content; the window shows
# them in its own header instead.
_META_LINE = re.compile(r"^\*\*(Date|Duration|Words):\*\*.*$")
_FOOTER = re.compile(r"\n---\s*\n+\*View full transcript.*\Z", re.DOTALL)
_SUMMARY_HEADING = re.compile(r"^## (?:AI )?Summary[ \t]*$", re.MULTILINE)
_USER_HEADING = re.compile(r"\A\s*## User Notes[ \t]*$", re.MULTILINE)
_TRANSCRIPT_LINE = re.compile(r"^\*\*\[([\d:]+)\](?:\s*([^*\n]+?):)?\*\*\s*(.*)$")


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "omascribe"


def resolve_dir(value: str) -> Path:
    """A configured folder. Relative ones are relative to where Omascribe was
    started, which for a desktop app is the home folder."""
    path = Path(value).expanduser()
    if path.is_absolute() or path.exists():
        return path.absolute()
    return Path.home() / path


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """``(fields, body)``. Read line by line, not as YAML: NoteMaker doesn't
    escape quotes in titles, so a strict parser would reject real notes."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    fields = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key and not key[0].isspace():
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            fields[key.strip()] = value
    newline = text.find("\n", end + 1)
    return fields, "" if newline == -1 else text[newline + 1:]


@dataclass
class _Parts:
    """A meeting note cut into pieces that concatenate back to the exact file."""

    front: str  # frontmatter, with its --- lines
    header: str  # title heading and metadata lines
    mine: str  # with its "## User Notes" heading, if any
    heading: str  # the "## AI Summary" line, "" when there is none
    ai: str
    tail: str  # footer, or the transcript in notes from old versions

    def __str__(self) -> str:
        return self.front + self.header + self.mine + self.heading + self.ai + self.tail

    @property
    def my_text(self) -> str:
        return _USER_HEADING.sub("", self.mine).strip()

    @property
    def ai_text(self) -> str:
        return self.ai.strip()


def _cut(text: str) -> _Parts:
    _, body = split_frontmatter(text)
    front = text[: len(text) - len(body)]
    ends = [m.start() for m in (_FOOTER.search(body), re.search(r"\n## Full Transcript", body)) if m]
    end = min(ends, default=len(body))
    core, tail = body[:end], body[end:]

    header = 0
    titled = False
    for line in core.splitlines(keepends=True):
        is_title = not titled and line.startswith("# ")
        if line.strip() and not is_title and not _META_LINE.match(line.strip()):
            break
        titled = titled or is_title
        header += len(line)
    rest = core[header:]
    summary = _SUMMARY_HEADING.search(rest)
    start, stop = summary.span() if summary else (len(rest), len(rest))
    return _Parts(front, core[:header], rest[:start], rest[start:stop], rest[stop:], tail)


def split_note(body: str) -> tuple[str, str]:
    """``(your_notes, ai_notes)`` from a note body, without the title, the
    metadata lines and the footer."""
    parts = _cut(body)
    return parts.my_text, parts.ai_text


def edit_note(text: str, title: Optional[str] = None, mine: Optional[str] = None, ai: Optional[str] = None) -> str:
    """``text`` with the given parts replaced and every other byte kept."""
    parts = _cut(text)
    if title is not None:
        title = " ".join(title.split())
        if not title:
            raise ValueError("A meeting needs a title.")
        line = f'title: "{title}"'
        if not parts.front:
            parts = replace(parts, front=f"---\n{line}\n---\n")
        elif re.search(r"^title:", parts.front, re.MULTILINE):
            parts = replace(parts, front=re.sub(r"^title:.*$", lambda _: line, parts.front, count=1, flags=re.MULTILINE))
        else:
            parts = replace(parts, front=parts.front.replace("---\n", f"---\n{line}\n", 1))
        parts = replace(parts, header=re.sub(r"^# .*$", lambda _: f"# {title}", parts.header, count=1, flags=re.MULTILINE))
    if mine is not None:
        mine = mine.strip()
        labelled = bool(parts.heading or _USER_HEADING.match(parts.mine))
        block = f"## User Notes\n\n{mine}\n" if mine and labelled else f"{mine}\n" if mine else ""
        parts = replace(parts, mine=block + ("\n" if block and parts.heading else ""))
    if ai is not None:
        if not parts.heading:
            raise ValueError("This note has no AI notes to change.")
        parts = replace(parts, ai=f"\n\n{ai.strip()}\n" + ("\n" if parts.tail else ""))

    # Something typed could look like our own structure (a heading called
    # "AI Summary", say) and move the boundaries on the next read.
    result = str(parts)
    check = _cut(result)
    if (check.my_text, check.ai_text) != (parts.my_text, parts.ai_text):
        raise ValueError("Omascribe uses a heading or line like one in this text itself. Reword it to save.")
    return result


def parse_transcript(text: str) -> list[dict[str, str]]:
    """``{time, speaker, text}`` per segment; speaker is "" when unlabelled."""
    segments: list[dict[str, str]] = []
    for line in text.split("\n"):
        line = line.strip()
        match = _TRANSCRIPT_LINE.match(line)
        if match:
            segments.append({"time": match[1], "speaker": match[2] or "", "text": match[3]})
        elif line and segments:
            segments[-1]["text"] = f"{segments[-1]['text']} {line}".strip()
    return segments


def snippet(markdown: str) -> str:
    """The first real sentence or so, as plain text."""
    for line in markdown.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "---")):
            continue
        line = re.sub(r"^(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"[*_`]{1,3}", "", line).strip()
        if line:
            return line if len(line) <= SNIPPET_LENGTH else line[: SNIPPET_LENGTH - 1].rstrip() + "…"
    return ""


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".omascribe-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _exclusive(method):
    """Writes read the file first, and come from more than one thread."""

    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


class Conflict(Exception):
    """The file on disk isn't the version being edited."""


class Library:
    def __init__(self, notes_dir: Path, transcripts_dir: Path, drafts_dir: Optional[Path] = None,
                 trash: Callable[[Path], None] = Path.unlink):
        """``trash`` removes a file; the window passes one that can be undone."""
        self._trash = trash
        self.notes_dir = Path(notes_dir)
        self.transcripts_dir = Path(transcripts_dir)
        self.drafts_dir = Path(drafts_dir) if drafts_dir else data_dir() / "drafts"
        self.originals_dir = self.drafts_dir.parent / "originals"
        # Drafts that became meetings while the window was open: a save that
        # was already on its way must land in the meeting, not revive the draft.
        self.finished: dict[str, str] = {}
        self._lock = threading.RLock()

    # -- reading ---------------------------------------------------------

    def list(self, query: str = "") -> list[dict]:
        """Meetings and drafts, newest first. ``query`` matches every word
        against the title, tags and full text."""
        words = query.lower().split()
        items = []
        for kind, folder in (("meeting", self.notes_dir), ("draft", self.drafts_dir)):
            for path in folder.glob("*.md") if folder.is_dir() else ():
                if path.name.startswith("."):
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                    item = self._summary(kind, path, text)
                except OSError as exc:
                    logger.warning(f"desktop: could not read {path.name}: {exc}")
                    continue
                haystack = text.lower()
                if all(word in haystack for word in words):
                    items.append(item)
        items.sort(key=lambda item: item["when"], reverse=True)
        return items

    def get(self, kind: str, note_id: str) -> dict:
        path = self._path(kind, note_id)
        data = path.read_bytes()
        text = data.decode("utf-8", errors="replace")
        note = self._summary(kind, path, text)
        note["version"] = _version(data)
        fields, body = split_frontmatter(text)
        if kind == "draft":
            note.update(mine=body.strip("\n"), ai="", transcript=self._live_transcript(note["audio"]))
        else:
            mine, ai = split_note(body)
            note.update(mine=mine, ai=ai, transcript=self._transcript(fields.get("transcript_file", "")))
        return note

    def _summary(self, kind: str, path: Path, text: str) -> dict:
        fields, body = split_frontmatter(text)
        if kind == "draft":
            when = fields.get("created", "")
            preview = snippet(body)
        else:
            when = f"{fields.get('date', '')}T{fields.get('time', '') or '00:00'}"
            mine, ai = split_note(body)
            preview = snippet(ai) or snippet(mine)
        try:
            when = datetime.fromisoformat(when).isoformat(timespec="minutes" if kind == "meeting" else "seconds")
        except ValueError:
            when = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes")
        duration = fields.get("duration_seconds", "")
        tags = [t.strip() for t in fields.get("tags", "").strip("[]").split(",")]
        return {
            "id": path.stem,
            "kind": kind,
            "title": fields.get("title", "" if kind == "draft" else path.stem),
            "when": when,
            "duration": int(duration) if duration.isdigit() else 0,
            "tags": [t for t in tags if t and t not in AUTO_TAGS],
            "snippet": preview,
            "audio": fields.get("audio", "") if kind == "draft" else "",
        }

    def _transcript(self, filename: str) -> list[dict[str, str]]:
        # Only a bare file name: the note is a file anything could have edited.
        if not filename or Path(filename).name != filename:
            return []
        try:
            text = (self.transcripts_dir / filename).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return parse_transcript(text)

    @staticmethod
    def _live_transcript(audio_path: str) -> list[dict[str, str]]:
        """What the live transcript caught, until the real one is ready."""
        if not audio_path:
            return []
        try:
            return parse_transcript(Path(audio_path).with_suffix(".live.md").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _path(self, kind: str, note_id: str) -> Path:
        if kind == "draft":
            if not DRAFT_ID.match(note_id):
                raise ValueError("Unknown note")
            return self.drafts_dir / f"{note_id}.md"
        if kind != "meeting" or not note_id or Path(note_id).name != note_id:
            raise ValueError("Unknown note")
        return self.notes_dir / f"{note_id}.md"

    # -- editing meetings --------------------------------------------------

    @_exclusive
    def save_meeting(self, note_id: str, version: str, title: Optional[str] = None,
                     mine: Optional[str] = None, ai: Optional[str] = None) -> dict:
        """Change parts of a saved meeting; None leaves a part alone.

        ``version`` is the one last read or saved. If the file has changed
        since (in Obsidian, say), raises :class:`Conflict` and writes nothing.
        """
        path = self._path("meeting", note_id).resolve()
        data = path.read_bytes()
        if _version(data) != version:
            raise Conflict("This note was changed somewhere else.")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("This file isn't plain UTF-8 text, so it can't be edited here.") from None
        changed = edit_note(text, title, mine, ai).encode("utf-8")
        if changed != data:
            original = self.originals_dir / f"{note_id}.md"
            if not original.exists():
                _write_atomic(original, data)
            _write_atomic(path, changed)
        return {"id": note_id, "version": _version(changed)}

    # -- drafts ----------------------------------------------------------

    @_exclusive
    def save_draft(self, note_id: Optional[str], title: str, body: str) -> dict:
        """Create (``note_id`` None) or overwrite a draft."""
        if note_id in self.finished:
            meeting = self.get("meeting", self.finished[note_id])
            self.save_meeting(meeting["id"], meeting["version"], title=title.strip() or None, mine=body)
            return {"id": note_id, "when": meeting["when"]}
        created = datetime.now()
        fields = {"created": created.isoformat(timespec="seconds")}
        if note_id:
            path = self._path("draft", note_id)
            if path.exists():
                fields.update(split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))[0])
        else:
            note_id = f"{created:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        self._write_draft(note_id, {**fields, "title": " ".join(title.split())}, body)
        return {"id": note_id, "when": fields["created"]}

    @_exclusive
    def set_draft_audio(self, note_id: str, audio_path: str) -> None:
        """Remember which recording belongs to a draft."""
        fields, body = split_frontmatter(self._path("draft", note_id).read_text(encoding="utf-8"))
        self._write_draft(note_id, {**fields, "audio": audio_path}, body)

    def _write_draft(self, note_id: str, fields: dict[str, str], body: str) -> None:
        lines = [f'title: "{fields["title"]}"', f"created: {fields['created']}"]
        if fields.get("audio"):
            lines.append(f'audio: "{fields["audio"]}"')
        text = "---\n" + "\n".join(lines) + f"\n---\n{body.rstrip()}\n"
        _write_atomic(self._path("draft", note_id), text.encode("utf-8"))

    @_exclusive
    def finish_draft(self, note_id: str, meeting_id: str, title: Optional[str], body: str) -> None:
        """The draft's recording became ``meeting_id``, made from ``title`` and
        ``body``. Carry over anything typed since, then remove the draft."""
        draft = self.get("draft", note_id)
        new_title = draft["title"] if draft["title"] and draft["title"] != (title or "") else None
        new_body = draft["mine"] if draft["mine"].strip() != body.strip() else None
        if new_title is not None or new_body is not None:
            version = self.get("meeting", meeting_id)["version"]
            self.save_meeting(meeting_id, version, title=new_title, mine=new_body)
        self.finished[note_id] = meeting_id
        self._path("draft", note_id).unlink(missing_ok=True)

    # -- deleting ----------------------------------------------------------

    @_exclusive
    def delete_draft(self, note_id: str) -> None:
        self._trash(self._path("draft", note_id))

    @_exclusive
    def delete_meeting(self, note_id: str) -> None:
        """Remove a meeting, its transcript and our copy of its original. The
        recording isn't linked from the note, so it stays."""
        path = self._path("meeting", note_id)
        fields, _ = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        self._trash(path)  # if this fails, nothing has been deleted
        transcript = fields.get("transcript_file", "")
        extras = [self.originals_dir / f"{note_id}.md"]
        if transcript and Path(transcript).name == transcript:
            extras.append(self.transcripts_dir / transcript)
        for extra in extras:
            if extra.is_file():
                try:
                    self._trash(extra)
                except Exception as exc:  # noqa: BLE001 - the note itself is gone
                    logger.warning(f"desktop: could not delete {extra}: {exc}")
