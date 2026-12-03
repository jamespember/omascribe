"""What the desktop window shows: saved meetings, transcripts and drafts.

Meetings are the Markdown notes the rest of Omascribe writes, and this module
only ever reads them. Notes typed in the window are drafts, kept in their own
folder, so nothing here can damage a real meeting note.
"""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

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
        return path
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


def split_note(body: str) -> tuple[str, str]:
    """``(your_notes, ai_notes)`` from a note body, without the title, the
    metadata lines and the footer."""
    body = _FOOTER.sub("", body.strip() + "\n").strip()
    body = body.split("\n## Full Transcript")[0]  # notes from old versions
    lines = body.split("\n")
    if lines and lines[0].startswith("# "):
        lines.pop(0)
    while lines and (not lines[0].strip() or _META_LINE.match(lines[0].strip())):
        lines.pop(0)
    body = "\n".join(lines)

    summary = _SUMMARY_HEADING.search(body)
    if not summary:
        return _USER_HEADING.sub("", body).strip(), ""
    mine = _USER_HEADING.sub("", body[: summary.start()])
    return mine.strip(), body[summary.end():].strip()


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


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".draft-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Library:
    def __init__(self, notes_dir: Path, transcripts_dir: Path, drafts_dir: Optional[Path] = None):
        self.notes_dir = Path(notes_dir)
        self.transcripts_dir = Path(transcripts_dir)
        self.drafts_dir = Path(drafts_dir) if drafts_dir else data_dir() / "drafts"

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
        text = path.read_text(encoding="utf-8", errors="replace")
        note = self._summary(kind, path, text)
        fields, body = split_frontmatter(text)
        if kind == "draft":
            note.update(mine=body.strip("\n"), ai="", transcript=[])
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

    def _path(self, kind: str, note_id: str) -> Path:
        if kind == "draft":
            if not DRAFT_ID.match(note_id):
                raise ValueError("Unknown note")
            return self.drafts_dir / f"{note_id}.md"
        if kind != "meeting" or not note_id or Path(note_id).name != note_id:
            raise ValueError("Unknown note")
        return self.notes_dir / f"{note_id}.md"

    # -- drafts ----------------------------------------------------------

    def save_draft(self, note_id: Optional[str], title: str, body: str) -> dict:
        """Create (``note_id`` None) or overwrite a draft."""
        now = datetime.now()
        created = now.isoformat(timespec="seconds")
        if note_id:
            path = self._path("draft", note_id)
            if path.exists():
                fields, _ = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
                created = fields.get("created", created)
        else:
            note_id = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
            path = self._path("draft", note_id)
        title = " ".join(title.split())
        _write_atomic(path, f'---\ntitle: "{title}"\ncreated: {created}\n---\n{body.rstrip()}\n')
        return {"id": note_id, "when": created}

    def delete_draft(self, note_id: str) -> None:
        self._path("draft", note_id).unlink(missing_ok=True)
