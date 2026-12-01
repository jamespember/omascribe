#!/usr/bin/env python3
"""Omascribe - Lazygit-inspired TUI redesign."""

import math
import sys
import time
import subprocess
import os
import multiprocessing.resource_tracker
from pathlib import Path
from datetime import datetime
from typing import Optional

from textual.app import App, ComposeResult
from textual.containers import Container, Vertical, Horizontal, ScrollableContainer
from textual.widgets import Static, Label, ListView, ListItem, Footer, Input, Button, TextArea, Markdown
from textual.binding import Binding
from textual.reactive import reactive
from textual.screen import Screen, ModalScreen
from textual import work
from rich.markup import escape

from omascribe.recorder import AudioRecorder, list_active_sink_inputs
from omascribe.transcriber import build_transcriber, format_segments, format_timestamp
from omascribe.note_maker import NoteMaker
from omascribe.config import load_config, save_config, AppConfig, validate_config
from omascribe.settings import SettingsScreen
from omascribe.logger import setup_logging, get_logger
from omascribe.level_meter import MicLevelMeter
from omascribe.auto_stop import TRIM_PADDING, SilenceDetector, trim_wav, warning_lead
from omascribe.live_transcriber import (
    LOCAL_MODELS, LiveLeg, LiveTranscriber, assemblyai_backend, ensure_model_async, local_backend,
)
from omascribe.audio_test_screen import AudioTestScreen
from omascribe.desktop import clear_status, notify_desktop, write_status
from omascribe import jobs
from omascribe.theme import omarchy_theme

# Initialize logging
setup_logging(debug=False)
logger = get_logger(__name__)


class RecordingView(Container):
    """Full-screen view shown during active recording."""
    
    elapsed_time = reactive(0)  # seconds

    def __init__(self, live: bool = False, auto_stop: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.live = live
        self.auto_stop = auto_stop

    def compose(self) -> ComposeResult:
        """Build the recording view UI."""
        with Vertical(id="recording-container"):
            # Two-column layout: status on left, inputs on right
            with ScrollableContainer(id="recording-columns"):
                # Left column: Recording status and monitoring info
                with Vertical(id="recording-left-column"):
                    # Status header
                    yield Static("󰦕  RECORDING", id="recording-status")

                    # Timer display
                    yield Static("00:00", id="recording-timer")

                    # Countdown shown when auto-stop is about to end the
                    # recording because nothing has been heard for a while.
                    yield Static("", id="auto-stop-warning")

                    # Audio device info — populated at start_recording with
                    # mic + resolved system sink (so the user can see
                    # whether auto-pick chose the right sink).
                    yield Static("", id="audio-device-info")

                    # "Audio source" panel: what apps are currently routing
                    # audio to our captured sink. If this stays empty for
                    # long while the meeting is in progress, it's the
                    # strongest signal that the system leg won't capture
                    # the other participants.
                    yield Static("Audio sources:", id="audio-sources-label")
                    yield Static(
                        "[dim]probing…[/dim]",
                        id="audio-sources-list",
                    )

                    # Live mic level meter (real-time visual confirmation
                    # that audio is actually reaching the system).
                    yield Static("Mic level:", id="level-meter-label")
                    yield Static("[dim]waiting…[/dim]", id="level-meter-bar")

                    # Live system-audio level meter. This is what would
                    # have saved James' first real meeting: if this bar
                    # stays flat while the meeting is in progress, the
                    # other participants are NOT being captured.
                    yield Static("System audio level:", id="system-level-meter-label")
                    yield Static("[dim]waiting…[/dim]", id="system-level-meter-bar")
                
                # Right column: User input fields
                with Vertical(id="recording-right-column"):
                    # Optional title input
                    yield Static("Meeting Title (optional):", id="title-label")
                    yield Input(placeholder="Enter meeting title...", id="meeting-title-input")
                    
                    # User notes area
                    yield Static("Your Notes:", id="notes-label")
                    yield TextArea(id="user-notes-input", language="markdown")

                    if self.live:
                        yield Static("Live transcript:", id="live-transcript-label")
                        with ScrollableContainer(id="live-transcript-scroll"):
                            yield Static("[dim]Listening…[/dim]", id="live-transcript")
            
            hints = "S  Stop and process    X  Discard    ESC  Leave editor"
            if self.auto_stop:
                hints += "    K  Keep recording"
            yield Static(hints, id="recording-hints")
    
    def watch_elapsed_time(self, time: int) -> None:
        """Update timer display when elapsed_time changes."""
        minutes = time // 60
        seconds = time % 60
        timer = self.query_one("#recording-timer", Static)
        timer.update(f"{minutes:02d}:{seconds:02d}")

    def on_mount(self) -> None:
        """Move focus AWAY from input fields when the recording view mounts.

        Textual auto-focuses the first focusable widget on mount, which is
        the meeting-title Input. That means 's' (stop) and 'x' (cancel)
        keypresses go into the title field instead of triggering the
        bindings — extremely surprising behavior the first time you try
        to stop a recording. We explicitly unfocus so the screen-level
        bindings handle keys until the user deliberately clicks/tabs
        into the title or notes area.
        """
        try:
            self.screen.set_focus(None)
        except Exception:
            pass

    def on_key(self, event) -> None:
        """Handle key events for the recording view."""
        if event.key == "escape":
            # Unfocus the title input or notes textarea so global key
            # bindings (like 's' to stop) work again without tabbing away.
            try:
                if self._has_focused_input():
                    self.screen.set_focus(None)
                    event.prevent_default()
            except Exception:
                pass  # Inputs not found or not mounted
        elif event.key == "s" and not self._has_focused_input():
            # Allow 's' to stop the recording even when the recording view
            # is focused but no input widget within it is. Without this,
            # the user has to manually tab away from inputs first.
            event.prevent_default()
            self.app.action_stop_recording()
        elif event.key == "x" and not self._has_focused_input():
            event.prevent_default()
            self.app.action_cancel_recording()
        elif event.key == "k" and not self._has_focused_input():
            event.prevent_default()
            self.app.action_keep_recording()

    def _has_focused_input(self) -> bool:
        """Check if any text input widget within this view has focus."""
        try:
            title_input = self.query_one("#meeting-title-input", Input)
            notes_input = self.query_one("#user-notes-input", TextArea)
            return title_input.has_focus or notes_input.has_focus
        except Exception:
            return False


class MeetingListItem(ListItem):
    """A single meeting in the list."""
    
    def __init__(self, note_path: Path):
        self.note_path = note_path
        
        # Parse note metadata
        try:
            with open(note_path, 'r') as f:
                content = f.read()
                
            date_line = [l for l in content.split('\n') if l.startswith('date:')]
            time_line = [l for l in content.split('\n') if l.startswith('time:')]
            title_line = [l for l in content.split('\n') if l.startswith('title:')]
            word_count_line = [l for l in content.split('\n') if l.startswith('word_count:')]
            tags_line = [l for l in content.split('\n') if l.startswith('tags:')]
            
            self.date = date_line[0].split(':', 1)[1].strip() if date_line else 'Unknown'
            self.time = time_line[0].split(':', 1)[1].strip().strip('"') if time_line else 'Unknown'
            title = title_line[0].split(':', 1)[1].strip().strip('"') if title_line else note_path.stem
            self.word_count = word_count_line[0].split(':', 1)[1].strip() if word_count_line else '0'
            
            # Parse tags from frontmatter (format: tags: [tag1, tag2])
            if tags_line:
                tags_str = tags_line[0].split(':', 1)[1].strip()
                tags_str = tags_str.strip('[]')
                self.tags = [t.strip() for t in tags_str.split(',') if t.strip() and t.strip() != 'meeting' and t.strip() != 'auto-generated']
            else:
                self.tags = []
            
            self.title = title[:40] + '...' if len(title) > 40 else title
            self.full_title = title  # Store full title for searching
            
        except Exception:
            self.date = 'Unknown'
            self.time = 'Unknown'
            self.title = note_path.stem
            self.full_title = note_path.stem
            self.word_count = '0'
            self.tags = []
        
        # Build label with tags if present
        tags_display = f" [{', '.join(self.tags)}]" if self.tags else ""
        label_text = f"{self.title}{tags_display}\n[dim]{self.date} {self.time} · {self.word_count} words[/dim]"
        super().__init__(Label(label_text))
    
    def matches_search(self, query: str) -> bool:
        """Check if this meeting matches the search query."""
        if not query:
            return True
        
        query = query.lower()
        
        # Search in title, date, and tags
        return (
            query in self.full_title.lower() or
            query in self.date.lower() or
            query in self.time.lower() or
            any(query in tag.lower() for tag in self.tags)
        )


class JobListItem(ListItem):
    """A recording that is being transcribed, or whose transcription didn't finish."""

    def __init__(self, job: dict):
        self.job = job
        self.job_id = job["id"]
        self.full_title = jobs.display_title(job)
        self._label = Label(self.render_text(job))
        super().__init__(self._label, classes=f"job job-{job['state']}")

    @staticmethod
    def render_text(job: dict) -> str:
        title = jobs.display_title(job)
        title = title[:40] + '...' if len(title) > 40 else title
        elapsed = jobs.format_seconds(time.time() - (job.get("started_at") or time.time()))
        if job["state"] == jobs.RUNNING:
            # Keep the row short: "Transcribing audio with Whisper base" → "Transcribing audio".
            stage = (job.get("stage") or "Transcribing").split(" with ")[0]
            return f"[bold]󰄬 {title}[/bold]\n[dim]{stage} · {elapsed}[/dim]"
        if job["state"] == jobs.FAILED:
            return f"[bold $error]󰅚 {title}[/]\n[dim]Failed · R to retry · d to dismiss[/dim]"
        return f"[bold $warning]󰀦 {title}[/]\n[dim]Interrupted · R to retry · d to dismiss[/dim]"

    def update_job(self, job: dict) -> None:
        self.job = job
        self._label.update(self.render_text(job))

    def matches_search(self, query: str) -> bool:
        return not query or query.lower() in self.full_title.lower()


class NoteViewer(ScrollableContainer):
    """Display selected meeting note content."""
    
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.current_note = None
        
    def show_note(self, note_path: Path):
        """Display note content."""
        self.current_note = note_path
        
        try:
            with open(note_path, 'r') as f:
                content = f.read()
            
            # Remove frontmatter for cleaner display
            if content.startswith('---'):
                parts = content.split('---', 2)
                if len(parts) >= 3:
                    content = parts[2].strip()
            
            # Strip out "## Full Transcript" section for backwards compatibility with old notes
            if '## Full Transcript' in content:
                content = content.split('## Full Transcript')[0].strip()
                content += "\n\n---\n\n*This is an old format note. The transcript has been hidden. Press 't' to view in a separate window.*"
            
            self.remove_children()
            self.mount(Markdown(content))
            
        except Exception as e:
            self.remove_children()
            self.mount(Static(f"[red]Error loading note:[/red] {e}"))
    
    def show_job(self, job: dict):
        """Describe an in-progress or unfinished transcription."""
        self.current_note = None
        started = datetime.fromtimestamp(job.get("started_at") or time.time())
        elapsed = jobs.format_seconds(time.time() - (job.get("started_at") or time.time()))
        audio_len = job.get("audio_seconds")
        lines = [f"# {jobs.display_title(job)}", ""]
        if job["state"] == jobs.RUNNING:
            lines += [
                f"**Status:** {job.get('stage') or 'Transcribing'}",
                "",
                "The note will appear here when it's ready. Keep Omascribe open "
                "until then: closing it stops the transcription.",
            ]
        elif job["state"] == jobs.FAILED:
            lines += [
                "**Transcription failed.**",
                "",
                f"> {job.get('error') or 'Unknown error'}",
                "",
                "Press `R` to try again, or `d` to dismiss (the audio file is kept).",
            ]
        else:
            lines += [
                "**Transcription was interrupted** — Omascribe was closed before the note was saved.",
                "",
                "The audio is safe. Press `R` to transcribe it again, or `d` to dismiss "
                "(the audio file is kept).",
            ]
        lines += [
            "",
            f"- Started: {started:%Y-%m-%d %H:%M} ({elapsed} ago)",
        ]
        if audio_len:
            lines.append(f"- Recording length: {jobs.format_seconds(audio_len)}")
        lines.append(f"- Audio: `{job.get('audio_path', '')}`")
        self.remove_children()
        self.mount(Markdown("\n".join(lines)))

    def show_empty(self):
        """Show empty state."""
        self.remove_children()
        self.mount(Static("[dim]Select a meeting to view notes\n\nPress 'r' to start recording[/dim]"))


class ManageTagsScreen(ModalScreen[list]):
    """Modal screen for managing meeting tags."""
    
    CSS = """
    ManageTagsScreen {
        align: center middle;
    }
    
    #tags-dialog {
        width: 80%;
        max-width: 60;
        height: auto;
        border: solid $primary;
        background: $surface;
        padding: 1 2;
    }
    
    #tags-title {
        text-align: center;
        margin: 1 0;
        color: $text;
    }
    
    #current-tags {
        margin: 1 0;
        color: $text-muted;
    }
    
    #tags-input {
        width: 100%;
        margin: 1 0;
    }
    
    #tags-hint {
        color: $text-muted;
        text-align: center;
        margin: 0 0 1 0;
    }
    
    #tags-buttons {
        width: 100%;
        height: auto;
        align: center middle;
        margin-top: 1;
    }
    
    .tags-button {
        margin: 0 1;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]
    
    def __init__(self, current_tags: list, **kwargs):
        super().__init__(**kwargs)
        self.current_tags = current_tags or []
    
    def compose(self) -> ComposeResult:
        with Container(id="tags-dialog"):
            yield Static("🏷️  Manage Tags", id="tags-title")
            
            tags_display = ", ".join(self.current_tags) if self.current_tags else "No tags"
            yield Static(f"Current tags: {tags_display}", id="current-tags")
            
            yield Input(placeholder="Enter tags (comma-separated)...", id="tags-input")
            yield Static("Tip: Use commas to separate multiple tags", id="tags-hint")
            
            with Horizontal(id="tags-buttons"):
                yield Button("Cancel", variant="default", id="cancel-button", classes="tags-button")
                yield Button("Save", variant="primary", id="save-button", classes="tags-button")
    
    def on_mount(self) -> None:
        """Focus the input and populate with current tags."""
        tags_input = self.query_one("#tags-input", Input)
        if self.current_tags:
            tags_input.value = ", ".join(self.current_tags)
        tags_input.focus()
    
    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-button":
            tags_text = self.query_one("#tags-input", Input).value.strip()
            if tags_text:
                # Parse comma-separated tags
                tags = [t.strip() for t in tags_text.split(',') if t.strip()]
                self.dismiss(tags)
            else:
                self.dismiss([])
        else:
            self.dismiss(None)
    
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle Enter key in input."""
        tags_text = event.value.strip()
        if tags_text:
            tags = [t.strip() for t in tags_text.split(',') if t.strip()]
            self.dismiss(tags)
        else:
            self.dismiss([])

    def action_cancel(self) -> None:
        self.dismiss(None)


class TranscriptViewer(ModalScreen):
    """Modal screen for viewing full transcript."""
    
    CSS = """
    TranscriptViewer {
        align: center middle;
    }
    
    #transcript-container {
        width: 90%;
        height: 90%;
        border: solid $primary;
        background: $surface;
        padding: 0;
    }
    
    #transcript-header {
        dock: top;
        width: 100%;
        height: 3;
        background: $primary;
        color: $text;
        content-align: center middle;
        text-style: bold;
        padding: 1 2;
    }
    
    #transcript-content {
        width: 100%;
        height: 1fr;
        border: none;
        padding: 2;
    }
    
    #transcript-path {
        dock: top;
        width: 100%;
        height: 1;
        background: $surface-darken-1;
        color: $text-muted;
        content-align: left middle;
        padding: 0 2;
    }
    
    #transcript-footer {
        dock: bottom;
        width: 100%;
        height: 3;
        background: $surface-darken-1;
        color: $text-muted;
        content-align: center middle;
        padding: 1 2;
    }
    """
    
    def __init__(self, transcript_path: Path, **kwargs):
        super().__init__(**kwargs)
        self.transcript_path = transcript_path
    
    def compose(self) -> ComposeResult:
        """Build the transcript viewer UI."""
        with Container(id="transcript-container"):
            yield Static(f"TRANSCRIPT: {self.transcript_path.stem}", id="transcript-header")
            yield Static(f"📄 {self.transcript_path.absolute()}", id="transcript-path")
            
            try:
                content = self.transcript_path.read_text()
                yield ScrollableContainer(Static(content), id="transcript-content")
            except Exception as e:
                yield Static(f"[red]Error loading transcript:[/red] {e}", id="transcript-content")
            
            yield Static("Press 'Esc' to close  |  Press 'e' to open in editor", id="transcript-footer")
    
    def on_key(self, event) -> None:
        """Handle key events."""
        if event.key == "escape":
            self.dismiss()
        elif event.key == "e":
            self.dismiss()
            # Trigger edit action on parent app
            self.app.action_edit_transcript(self.transcript_path)


class EditTitleScreen(ModalScreen[str]):
    """Modal screen for editing meeting title."""
    
    CSS = """
    EditTitleScreen {
        align: center middle;
    }
    
    #edit-dialog {
        width: 80%;
        max-width: 60;
        height: auto;
        border: solid $primary;
        background: $surface;
        padding: 1 2;
    }
    
    #edit-title-label {
        text-align: center;
        margin: 1 0;
        color: $text;
    }
    
    #edit-title-input {
        width: 100%;
        margin: 1 0;
    }
    
    #edit-buttons {
        width: 100%;
        height: auto;
        align: center middle;
        margin-top: 1;
    }
    
    .edit-button {
        margin: 0 1;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]
    
    def __init__(self, current_title: str, **kwargs):
        super().__init__(**kwargs)
        self.current_title = current_title
    
    def compose(self) -> ComposeResult:
        with Container(id="edit-dialog"):
            yield Static("✏️  Edit Meeting Title", id="edit-title-label")
            yield Input(value=self.current_title, placeholder="Enter new title...", id="edit-title-input")
            with Horizontal(id="edit-buttons"):
                yield Button("Cancel", variant="default", id="cancel-button", classes="edit-button")
                yield Button("Save", variant="primary", id="save-button", classes="edit-button")
    
    def on_mount(self) -> None:
        """Focus the input when mounted."""
        self.query_one("#edit-title-input", Input).focus()
    
    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-button":
            new_title = self.query_one("#edit-title-input", Input).value.strip()
            if new_title:
                self.dismiss(new_title)
            else:
                self.dismiss(None)
        else:
            self.dismiss(None)
    
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle Enter key in input."""
        new_title = event.value.strip()
        if new_title:
            self.dismiss(new_title)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmDeleteScreen(ModalScreen):
    """Modal screen for confirming meeting deletion."""
    
    CSS = """
    ConfirmDeleteScreen {
        align: center middle;
    }
    
    #confirm-dialog {
        width: 80%;
        max-width: 60;
        height: auto;
        border: solid $error;
        background: $surface;
        padding: 1 2;
    }
    
    #confirm-message {
        text-align: center;
        margin: 1 0;
        color: $text;
    }
    
    #confirm-buttons {
        width: 100%;
        height: auto;
        align: center middle;
        margin-top: 1;
    }
    
    .confirm-button {
        margin: 0 1;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]
    
    def __init__(self, meeting_title: str, **kwargs):
        super().__init__(**kwargs)
        self.meeting_title = meeting_title
    
    def compose(self) -> ComposeResult:
        with Container(id="confirm-dialog"):
            yield Static("⚠️  Delete Meeting?", id="confirm-title")
            yield Static(
                f'Are you sure you want to delete:\n"{self.meeting_title}"?\n\n'
                "The meeting note and transcript will be removed. This cannot be undone.",
                id="confirm-message",
            )
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", variant="primary", id="cancel-button", classes="confirm-button")
                yield Button("Delete", variant="error", id="delete-button", classes="confirm-button")
    
    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "delete-button":
            self.dismiss(True)
        else:
            self.dismiss(False)

    def action_cancel(self) -> None:
        self.dismiss(False)


class ImportPickerScreen(ModalScreen):
    """Modal picker for importing an existing audio file for processing.

    Lists supported audio files in the configured recordings directory,
    sorted by most recently modified first. Selecting a file dismisses the
    modal with the Path; cancelling dismisses with None.

    Ported from @vVasile29's #14 onto the renamed omascribe/ package.
    """

    CSS = """
    ImportPickerScreen {
        align: center middle;
    }
    #import-dialog {
        width: 70%;
        max-height: 80%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    #import-hint {
        margin-bottom: 1;
        color: $text-muted;
    }
    #import-list {
        height: 1fr;
        border: round $primary-darken-2;
    }
    #import-footer {
        margin-top: 1;
        color: $text-muted;
        text-align: center;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Cancel", show=True),
        Binding("enter", "select", "Process", show=True),
    ]

    def __init__(self, audio_files: list, recordings_dir: str) -> None:
        super().__init__()
        self.audio_files = audio_files
        self.recordings_dir = recordings_dir

    def compose(self) -> ComposeResult:
        with Vertical(id="import-dialog"):
            yield Static("Import Recording", classes="panel-title")
            yield Static(
                f"Select a file from {self.recordings_dir} to transcribe and summarise:",
                id="import-hint",
            )
            yield ListView(id="import-list")
            yield Static("↑↓/j/k navigate  Enter select  Esc cancel", id="import-footer")

    def on_mount(self) -> None:
        lv = self.query_one("#import-list", ListView)
        for f in self.audio_files:
            size_mb = f.stat().st_size / (1024 * 1024)
            label = f"{f.name}  ({size_mb:.1f} MB)"
            lv.append(ListItem(Static(label)))
        if self.audio_files:
            lv.index = 0

    def action_select(self) -> None:
        lv = self.query_one("#import-list", ListView)
        if lv.index is not None and lv.index < len(self.audio_files):
            self.dismiss(self.audio_files[lv.index])

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        self.action_select()

    def on_key(self, event) -> None:
        # lazygit-style hjkl on top of the arrow keys
        if event.key == "j":
            self.query_one("#import-list", ListView).action_cursor_down()
        elif event.key == "k":
            self.query_one("#import-list", ListView).action_cursor_up()


class ConfirmDiscardScreen(ModalScreen[bool]):
    """Confirm destructive cancellation of an active recording."""

    CSS = """
    ConfirmDiscardScreen { align: center middle; }
    #discard-dialog {
        width: 80%;
        max-width: 60;
        height: auto;
        border: solid $error;
        background: $surface;
        padding: 1 2;
    }
    #discard-actions { height: auto; align: center middle; margin-top: 1; }
    #discard-actions Button { margin: 0 1; }
    """

    BINDINGS = [("escape", "keep", "Keep recording")]

    def compose(self) -> ComposeResult:
        with Container(id="discard-dialog"):
            yield Static("Discard this recording?\n\nCaptured audio and notes will be permanently removed.")
            with Horizontal(id="discard-actions"):
                yield Button("Keep recording", variant="primary", id="keep-recording")
                yield Button("Discard", variant="error", id="discard-recording")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "discard-recording")

    def action_keep(self) -> None:
        self.dismiss(False)


class OmascribeApp(App):
    """Main application with Lazygit-inspired layout."""
    
    CSS = """
    Screen {
        layout: vertical;
        background: $background;
    }

    #app-header {
        height: 3;
        padding: 1 2;
        color: $text;
        background: $surface;
        border-bottom: solid $primary 40%;
        text-style: bold;
    }

    #processing-banner {
        display: none;
        height: 3;
        padding: 1 2;
        color: $text;
        background: $boost;
        border-bottom: solid $primary;
    }
    
    #main-panels {
        layout: horizontal;
        height: 1fr;
    }
    
    #meetings-panel {
        width: 35%;
        height: 100%;
        border: solid $text-muted 40%;
        padding: 0 1;
    }
    
    #search-input {
        margin-bottom: 1;
        width: 100%;
    }
    
    #note-panel {
        width: 65%;
        height: 100%;
        border: solid $text-muted 40%;
        padding: 0 1;
        margin-left: 1;
    }

    #meetings-panel:focus-within,
    #note-panel:focus-within {
        border: solid $accent;
    }
    
    RecordingView {
        width: 100%;
        height: 100%;
        border: solid $error;
        padding: 1;
        background: $panel;
        align: center middle;
    }
    
    #recording-container {
        width: 100%;
        height: 100%;
        align: center middle;
    }
    
    #recording-columns {
        width: 100%;
        height: 1fr;
        layout: horizontal;
    }
    
    #recording-left-column {
        width: 40%;
        height: 100%;
        padding: 1;
    }
    
    #recording-right-column {
        width: 60%;
        height: 100%;
        padding: 1;
    }
    
    #recording-status {
        text-align: center;
        text-style: bold;
        color: $error;
        margin: 1 0 0 0;
        content-align: center middle;
    }
    
    #recording-timer {
        text-align: center;
        text-style: bold;
        color: $text;
        height: 3;
        content-align: center middle;
        margin: 0 0 1 0;
    }
    
    #audio-device-info {
        text-align: center;
        color: $text-muted;
        margin: 1 0;
        padding: 0 1;
        background: $panel;
        border: solid $text-muted 40%;
        width: 100%;
    }

    #audio-sources-label,
    #level-meter-label,
    #system-level-meter-label {
        text-align: center;
        color: $text-muted;
        margin-top: 1;
    }

    #audio-sources-list {
        text-align: center;
        color: $text;
        margin-bottom: 1;
        padding: 0 1;
        width: 100%;
    }

    #level-meter-bar,
    #system-level-meter-bar {
        text-align: center;
        color: $success;
        margin-bottom: 1;
        width: 100%;
    }
    
    #title-label {
        color: $text-muted;
        margin-bottom: 1;
    }
    
    #meeting-title-input {
        width: 100%;
        margin: 0 0 2 0;
    }
    
    #notes-label {
        color: $text-muted;
        margin-bottom: 1;
    }
    
    #user-notes-input {
        width: 100%;
        height: 1fr;
    }
    
    #auto-stop-warning {
        display: none;
        text-align: center;
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
        width: 100%;
    }

    #live-transcript-label {
        color: $text-muted;
        margin: 1 0;
    }

    #live-transcript-scroll {
        width: 100%;
        height: 1fr;
        border: solid $text-muted 40%;
        padding: 0 1;
    }

    #recording-hints {
        text-align: center;
        color: $text-muted;
        height: 1;
    }
    
    #meetings-panel, #note-panel {
        border-title-color: $accent;
        border-title-style: bold;
    }

    ListView {
        height: 1fr;
        margin-top: 1;
    }
    
    ListItem {
        padding: 0;
        height: 2;
    }
    
    ListItem:hover {
        background: $boost;
    }
    
    Footer {
        background: $panel;
    }

    .compact #main-panels { layout: vertical; }
    .compact #meetings-panel { width: 100%; height: 45%; }
    .compact #note-panel { width: 100%; height: 55%; margin-left: 0; margin-top: 1; }
    .compact #recording-columns { layout: vertical; }
    .compact #recording-left-column { width: 100%; height: auto; }
    .compact #recording-right-column { width: 100%; min-height: 14; }
    .compact #audio-device-info { display: none; }
    """
    
    BINDINGS = [
        Binding("r", "start_recording", "Record", show=True),
        Binding("i", "import_recording", "Import", show=True),
        Binding("s", "stop_recording", "Stop", show=False, priority=True),
        Binding("x", "cancel_recording", "Cancel", show=False, priority=True),
        # Not priority: while typing notes, "k" must reach the text area.
        Binding("k", "keep_recording", "Keep recording", show=False),
        Binding("o", "open_in_editor", "Open", show=True),
        Binding("c", "copy_to_clipboard", "Copy", show=True),
        Binding("p", "copy_path", "Copy Path", show=True),
        Binding("f", "show_in_folder", "Show in Folder", show=True),
        Binding("d", "delete_meeting", "Delete", show=True),
        Binding("R", "retry_job", "Retry", show=True),
        Binding("e", "edit_title", "Edit Title", show=True),
        Binding("t", "view_transcript", "Transcript", show=True),
        Binding("T", "manage_tags", "Tags", show=True),
        Binding("comma", "open_settings", "Settings", show=True),
        Binding("A", "audio_test", "Audio Test", show=True),
        Binding("slash", "focus_search", "Search", show=True),
        Binding("1", "focus_meetings", "Meetings", show=True),
        Binding("2", "focus_note", "Note", show=True),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("q", "quit", "Quit", show=True),
    ]
    
    def __init__(self, dev_mode: bool = False):
        super().__init__()
        self.register_theme(omarchy_theme())
        self.theme = "omarchy"
        self.dev_mode = dev_mode
        
        # Load configuration
        self.config = load_config()
        
        # Validate config
        valid, error = validate_config(self.config)
        if not valid:
            print(f"Warning: Config validation failed: {error}")
            print("Starting in transcription-only safe mode")
            logger.error(f"Invalid configuration; using safe defaults: {error}")
            self.config = AppConfig(ai_provider="none")
        
        # Initialize components with config values
        self.recorder: Optional[AudioRecorder] = None
        self._build_pipeline()
        self.is_recording = False
        self.is_processing = False
        self.timer_interval = None
        # Refreshes the "audio sources" panel in the recording view so
        # the user can see in real time which apps are routing to the
        # captured sink.
        self._routing_refresh_interval = None
        self.recording_start_time = None
        self.all_note_paths = []  # Store all note paths for filtering
        self.all_jobs: list[dict] = []  # Unfinished transcriptions (any app instance)
        self._jobs_signature: tuple = ()
        self._current_job_id: Optional[str] = None
        self._jobs_interval = None
        self._level_meter: Optional[MicLevelMeter] = None
        self._system_level_meter: Optional[MicLevelMeter] = None
        # Live transcript preview (AssemblyAI streaming), when enabled. The
        # worker threads only set _live_dirty; a UI-side interval renders.
        self._live: Optional[LiveTranscriber] = None
        self._live_dirty = False
        self._live_interval = None
        # Auto-stop on silence (config.auto_stop_minutes). The detector is fed
        # by the level meters; the 1 s timer tick decides.
        self._silence: Optional[SilenceDetector] = None
        self._auto_stop_warned = False
        self._pending_trim: Optional[float] = None
        # Updates per second from the meter thread are >> our redraw budget.
        # We coalesce to ~10 Hz by tracking the last render timestamp.
        self._last_level_render = 0.0
        self._last_system_level_render = 0.0
        # Peak amplitude seen on each leg during the current recording —
        # logged periodically so we can confirm in the log file that audio
        # was actually flowing. Resets at start_recording time.
        self._peak_mic_level = 0.0
        self._peak_system_level = 0.0
        self._last_peak_log = 0.0
        # Whether we've already emitted the "system audio looks silent"
        # warning for this recording session. Without this we'd spam the
        # log every 5 seconds for entire meetings where the user is just
        # talking (e.g. a 1:1 with no screen share). One warning is
        # enough; the level meter bar is the live signal.
        self._warned_silent_system = False
        # Track apps we've already warned about routing to the wrong sink.
        # Cleared at recording start. Prevents notification spam when an
        # app keeps a stream open on a non-captured sink for the whole
        # meeting.
        self._warned_misrouted_apps: set[str] = set()

    def compose(self) -> ComposeResult:
        """Build the UI."""
        yield Static("󰗠  OMASCRIBE", id="app-header")
        yield Static("", id="processing-banner")
        # Main content area
        with Container(id="main-panels"):
            # Meetings list panel
            with Vertical(id="meetings-panel"):
                yield Input(placeholder="Search meetings...", id="search-input")
                yield ListView(id="meetings")
            
            # Note viewer panel  
            with Vertical(id="note-panel"):
                yield NoteViewer(id="note-viewer")
        
        # Footer with keyboard shortcuts
        yield Footer()
    
    def on_mount(self) -> None:
        """Initialize app on mount."""
        logger.info("Initializing Omascribe app")
        logger.info(f"Config: {self.config.to_safe_dict()}")
        logger.debug(f"Dev mode: {self.dev_mode}")
        
        self.title = "Omascribe"
        self.sub_title = "Keyboard-driven meeting recorder"

        # Set pane titles with keyboard hints
        meetings_panel = self.query_one("#meetings-panel", Vertical)
        meetings_panel.border_title = "[1] Meetings"
        note_panel = self.query_one("#note-panel", Vertical)
        note_panel.border_title = "[2] Note"

        self.load_meetings()
        # Poll the job registry so transcriptions started by this or another
        # Omascribe window show up (and tick their elapsed time) in the list.
        self._jobs_interval = self.set_interval(2, self.refresh_jobs)
        
        # Initialize recorder with config
        logger.info(f"Initializing audio recorder (mode: {self.config.recording_mode})")
        self.recorder = AudioRecorder(
            output_dir=self.config.recordings_dir,
            mode=self.config.recording_mode,
            dev_mode=self.dev_mode,
            mic_device=self.config.mic_device or None,
            system_device=self.config.system_device or None,
        )
        
        self._write_desktop_status("ready")
        
        # Show empty state
        viewer = self.query_one("#note-viewer", NoteViewer)
        viewer.show_empty()
        
        # Focus on the meetings list instead of search input
        try:
            meetings_list = self.query_one("#meetings", ListView)
            meetings_list.focus()
        except Exception as e:
            logger.warning(f"Could not focus on meetings list: {e}")

    def on_resize(self, event) -> None:
        self.set_class(event.size.width <= 100, "compact")
    
    def on_unmount(self) -> None:
        """Cleanup when app exits."""
        # Kill any active recording to clean up processes. We use
        # cancel_recording rather than stop_recording so we don't leave a
        # background ffmpeg mix running after the TUI is gone.
        if self.recorder and self.recorder.is_recording():
            try:
                self.recorder.cancel_recording()
            except Exception:
                pass  # Ignore errors during shutdown

        # Stop timer if running
        if self.timer_interval:
            try:
                self.timer_interval.stop()
            except Exception:
                pass

        if self._routing_refresh_interval:
            try:
                self._routing_refresh_interval.stop()
            except Exception:
                pass

        # Always stop the level meter on shutdown so its parec subprocess
        # doesn't outlive the TUI.
        self._stop_level_meter()
        self._stop_live_transcript()
        clear_status()
    
    @staticmethod
    def _jobs_key(job_list: list[dict]) -> tuple:
        return tuple((j["id"], j["state"], j.get("stage")) for j in job_list)

    def refresh_jobs(self) -> None:
        """Re-read unfinished transcriptions; rebuild the list only if they changed."""
        try:
            current = jobs.list_jobs()
        except OSError as exc:
            logger.warning(f"Could not read transcription jobs: {exc}")
            return
        key = self._jobs_key(current)
        finished = {j[0] for j in self._jobs_signature} - {j[0] for j in key}
        if key != self._jobs_signature:
            # A job vanishing means its note was just written, possibly by
            # another window, so the notes list needs a reload too.
            if finished:
                self.load_meetings()
            else:
                self.all_jobs = current
                self._jobs_signature = key
                self.filter_meetings(self._search_query())
            return
        # Same jobs, same stages — just tick the elapsed time in place.
        by_id = {j["id"]: j for j in current}
        try:
            for item in self.query_one("#meetings", ListView).query(JobListItem):
                if item.job_id in by_id:
                    item.update_job(by_id[item.job_id])
        except Exception:
            pass

    def _search_query(self) -> str:
        try:
            return self.query_one("#search-input", Input).value
        except Exception:
            return ""

    def _highlighted_job_item(self) -> Optional[JobListItem]:
        try:
            item = self.query_one("#meetings", ListView).highlighted_child
        except Exception:
            return None
        return item if isinstance(item, JobListItem) else None

    def load_meetings(self):
        """Load meeting notes from disk."""
        try:
            self.all_jobs = jobs.list_jobs()
        except OSError:
            self.all_jobs = []
        self._jobs_signature = self._jobs_key(self.all_jobs)
        notes = sorted(
            self.notes_dir.glob("*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True
        )
        
        # Store all note paths
        self.all_note_paths = list(notes)
        
        # Apply current search filter
        self.filter_meetings(self._search_query())
    
    def filter_meetings(self, query: str = ""):
        """Filter meetings based on search query."""
        try:
            meeting_list = self.query_one("#meetings", ListView)
        except Exception:
            return  # ListView not mounted yet
        
        # Remember what was highlighted so periodic refreshes don't yank the
        # cursor back to the top.
        previous = meeting_list.highlighted_child
        previous_key = None
        if isinstance(previous, JobListItem):
            previous_key = ("job", previous.job_id)
        elif isinstance(previous, MeetingListItem):
            previous_key = ("note", previous.note_path)

        meeting_list.clear()

        job_items = [JobListItem(job) for job in self.all_jobs]
        job_items = [item for item in job_items if item.matches_search(query)]
        for item in job_items:
            meeting_list.append(item)

        if not self.all_note_paths:
            if not job_items:
                meeting_list.append(ListItem(Label("[dim]No meetings yet\nPress 'r' to record[/dim]")))
            self._restore_highlight(meeting_list, previous_key)
            return
        
        # Filter meetings by query - create fresh MeetingListItem for each check
        filtered_paths = []
        for note_path in self.all_note_paths:
            # Create temporary item to check if it matches
            temp_item = MeetingListItem(note_path)
            if temp_item.matches_search(query):
                filtered_paths.append(note_path)
        
        if not filtered_paths:
            if not job_items:
                meeting_list.append(ListItem(Label(f"[dim]No meetings match '{query}'[/dim]")))
        else:
            # Create fresh MeetingListItem instances for display
            for note_path in filtered_paths:
                meeting_list.append(MeetingListItem(note_path))
        self._restore_highlight(meeting_list, previous_key)

    def _restore_highlight(self, meeting_list: ListView, key) -> None:
        if key is None:
            return
        for index, item in enumerate(meeting_list.children):
            if (
                (key[0] == "job" and isinstance(item, JobListItem) and item.job_id == key[1])
                or (key[0] == "note" and isinstance(item, MeetingListItem) and item.note_path == key[1])
            ):
                meeting_list.index = index
                return
    
    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle meeting selection."""
        if isinstance(event.item, MeetingListItem):
            viewer = self.query_one("#note-viewer", NoteViewer)
            viewer.show_note(event.item.note_path)
        elif isinstance(event.item, JobListItem):
            self.query_one("#note-viewer", NoteViewer).show_job(event.item.job)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Keep the preview synchronized with keyboard navigation."""
        if isinstance(event.item, MeetingListItem):
            self.query_one("#note-viewer", NoteViewer).show_note(event.item.note_path)
        elif isinstance(event.item, JobListItem):
            self.query_one("#note-viewer", NoteViewer).show_job(event.item.job)
        self.refresh_bindings()
    
    def on_input_changed(self, event: Input.Changed) -> None:
        """Handle search input changes."""
        if event.input.id == "search-input":
            self.filter_meetings(event.value)

    def _write_desktop_status(self, state: str, duration: str = "") -> None:
        """Publish optional desktop state without affecting recording."""
        try:
            write_status(state, duration)
        except OSError as exc:
            logger.warning(f"Could not update desktop status: {exc}")
    
    def check_action(self, action: str, parameters: tuple) -> bool | None:
        """Control which actions are available based on recording state."""
        if action == "start_recording":
            return not self.is_recording and not self.is_processing
        elif action == "import_recording":
            # Same as start_recording: don't allow starting a new pipeline
            # while one is already running.
            return not self.is_recording and not self.is_processing
        elif action in ["stop_recording", "cancel_recording", "keep_recording"]:
            return self.is_recording
        elif action == "retry_job":
            job_item = self._highlighted_job_item()
            if job_item is None or job_item.job["state"] == jobs.RUNNING:
                return False
            return not self.is_recording and not self.is_processing
        elif action == "audio_test":
            # Hide from the footer while recording — running the test mid-meeting
            # would fight the recorder for the same source.
            return not self.is_recording and not self.is_processing
        elif self.is_recording and action in {
            "open_in_editor", "copy_to_clipboard", "copy_path", "show_in_folder",
            "delete_meeting", "edit_title", "view_transcript", "manage_tags",
            "open_settings", "quit",
        }:
            return False
        elif self.is_processing and action in {"open_settings", "quit"}:
            return False
        return True  # All other actions always available

    def action_focus_search(self) -> None:
        search = self.query_one("#search-input", Input)
        search.focus()

    def action_focus_meetings(self) -> None:
        if not self.is_recording:
            self.query_one("#meetings", ListView).focus()

    def action_focus_note(self) -> None:
        if not self.is_recording:
            self.query_one("#note-viewer", NoteViewer).focus()

    def action_cursor_down(self) -> None:
        meeting_list = self.query_one("#meetings", ListView)
        meeting_list.focus()
        meeting_list.action_cursor_down()

    def action_cursor_up(self) -> None:
        meeting_list = self.query_one("#meetings", ListView)
        meeting_list.focus()
        meeting_list.action_cursor_up()

    def action_back(self) -> None:
        search = self.query_one("#search-input", Input)
        if search.has_focus or search.value:
            search.value = ""
            self.query_one("#meetings", ListView).focus()
    
    def update_recording_timer(self) -> None:
        """Called every second to update recording timer."""
        if self.is_recording and self.recording_start_time:
            if self.recorder is not None and not self.recorder.is_healthy():
                logger.error("A recording process exited unexpectedly; stopping remaining capture")
                self.notify(
                    "A recording source stopped unexpectedly. Recovering captured audio now.",
                    severity="error",
                    timeout=12,
                )
                self.action_stop_recording()
                return
            self._check_auto_stop()
            if not self.is_recording:
                return
            elapsed = int(time.time() - self.recording_start_time)
            duration_str = f"{elapsed // 60:02d}:{elapsed % 60:02d}"

            self._write_desktop_status("recording", duration=duration_str)

            try:
                recording_view = self.query_one(RecordingView)
                recording_view.elapsed_time = elapsed
            except Exception:
                pass  # View might not be mounted yet

    def update_audio_sources_panel(self) -> None:
        """Refresh the 'Audio sources' panel with what's currently playing.

        Pulls `pactl list sink-inputs`, filters to the sink we're recording,
        and shows app names. If nothing is routing to our sink, we say so
        loudly — that's the user-actionable signal that the system-audio
        leg won't capture other meeting participants.
        """
        if not self.is_recording or self.recorder is None:
            return

        try:
            recording_view = self.query_one(RecordingView)
            widget = recording_view.query_one("#audio-sources-list", Static)
        except Exception:
            return

        try:
            target_sink = self.recorder.resolved_system_sink
            active = list_active_sink_inputs(include_corked=False)
            on_target = []
            elsewhere = []
            # active sink-inputs reference sinks by numeric index;
            # we need to map to names to compare against the target.
            from omascribe.recorder import _sink_index_to_name

            idx_to_name = _sink_index_to_name()
            for si in active:
                sink_name = idx_to_name.get(si.sink, si.sink)
                label = si.application or si.media_name or "?"
                if target_sink and sink_name == target_sink:
                    on_target.append(label)
                else:
                    elsewhere.append((label, sink_name))

            lines = []
            if on_target:
                lines.append(
                    f"[green]✓ Capturing:[/green] {', '.join(sorted(set(on_target)))}"
                )
            else:
                lines.append(
                    "[yellow]⚠ Nothing routing to the captured sink right now[/yellow]"
                )
            if elsewhere:
                # Surface mis-routed audio so the user can fix it on the fly
                pairs = ", ".join(
                    f"{app} → {sink}" for app, sink in elsewhere[:3]
                )
                lines.append(f"[red]Playing elsewhere:[/red] {pairs}")
            widget.update("\n".join(lines))

            # Surface a TOAST notification when a meeting-style app appears
            # on a non-captured sink for the first time. This is the
            # high-stakes moment: "Zoom just opened on your laptop speakers
            # instead of the Scarlett — your system audio is silent right
            # now". We only fire once per app per recording session so we
            # don't spam the user.
            _MEETING_APP_HINTS = (
                "zoom", "meet", "chrome", "chromium", "firefox", "teams",
                "slack", "discord", "skype", "webex", "jitsi",
            )
            for app, sink_name in elsewhere:
                if app in self._warned_misrouted_apps:
                    continue
                app_l = app.lower()
                if not any(h in app_l for h in _MEETING_APP_HINTS):
                    continue
                self._warned_misrouted_apps.add(app)
                msg = (
                    f"⚠ {app} just started playing on {sink_name} — "
                    f"you're capturing {target_sink}. "
                    f"This audio will NOT be in your meeting notes."
                )
                logger.warning(f"misrouted-app alert: {msg}")
                notify_desktop(
                    "A meeting app is playing through a different output. Its audio will not be recorded.",
                    urgency="critical",
                    glyph="󰓃",
                )
                try:
                    self.notify(msg, severity="warning", timeout=12)
                except Exception:
                    pass

            # Also log so we have an audit trail after the recording finishes
            logger.info(
                f"audio sources @ {int(time.time() - (self.recording_start_time or 0))}s: "
                f"on_target={on_target!r}, elsewhere={elsewhere!r}, "
                f"target_sink={target_sink!r}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"update_audio_sources_panel failed: {exc}")

    @staticmethod
    def _format_level_bar(level: float, width: int = 30) -> str:
        filled = int(round(level * width))
        if level >= 0.9:
            color = "red"
        elif level >= 0.7:
            color = "yellow"
        else:
            color = "green"
        bar = f"[{color}]{'█' * filled}[/{color}][dim]{'░' * (width - filled)}[/dim]"
        state = "SILENT" if level < 0.01 else "LOW" if level < 0.08 else "CLIP" if level >= 0.9 else "GOOD"
        return f"{bar}  {int(level * 100):3d}% {state}"

    def _maybe_log_peaks(self) -> None:
        """Once every ~5s, log the running peak levels so the file log can
        confirm audio was actually flowing during a recording. This is what
        makes 'I recorded for 12 minutes and only my voice came through'
        diagnosable after the fact."""
        now = time.monotonic()
        if now - self._last_peak_log < 5.0:
            return
        self._last_peak_log = now
        logger.info(
            f"level-meter peaks (rolling 5s window): "
            f"mic={self._peak_mic_level * 100:.0f}%, "
            f"system={self._peak_system_level * 100:.0f}%"
        )
        # Only warn ONCE per recording about a flat system meter. After
        # the first warning the live system-audio bar is the user's
        # ongoing signal; we don't need to spam the log every 5s for an
        # hour-long meeting where the user happens to be just talking
        # (no shared video / screen-share / participants speaking).
        if self._peak_system_level < 0.01 and not self._warned_silent_system:
            logger.warning(
                "level-meter: system audio peak < 1% in the last 5s — "
                "monitor capture may be silent. Check what's playing "
                "(this warning will not repeat for this recording)."
            )
            self._warned_silent_system = True
        # Reset rolling peaks for the next window
        self._peak_mic_level = 0.0
        self._peak_system_level = 0.0

    def _render_level(self, level: float) -> None:
        """Render the mic level-meter bar. Called from the meter thread."""
        if self._silence is not None:
            self._silence.feed("mic", level, time.time())
        if level > self._peak_mic_level:
            self._peak_mic_level = level
        self._maybe_log_peaks()

        now = time.monotonic()
        if now - self._last_level_render < 0.08:
            return
        self._last_level_render = now

        text = self._format_level_bar(level)

        def _update():
            try:
                view = self.query_one(RecordingView)
                view.query_one("#level-meter-bar", Static).update(text)
            except Exception:
                pass  # view torn down; meter will be stopped shortly

        try:
            self.call_from_thread(_update)
        except Exception:
            pass

    def _render_system_level(self, level: float) -> None:
        """Render the system-audio level-meter bar. Called from the meter thread."""
        if self._silence is not None:
            self._silence.feed("system", level, time.time())
        if level > self._peak_system_level:
            self._peak_system_level = level
        self._maybe_log_peaks()

        now = time.monotonic()
        if now - self._last_system_level_render < 0.08:
            return
        self._last_system_level_render = now

        text = self._format_level_bar(level)

        def _update():
            try:
                view = self.query_one(RecordingView)
                view.query_one("#system-level-meter-bar", Static).update(text)
            except Exception:
                pass

        try:
            self.call_from_thread(_update)
        except Exception:
            pass

    def _start_level_meter(self) -> None:
        """Start both the mic and system-audio level meters and reset peaks."""
        self._peak_mic_level = 0.0
        self._peak_system_level = 0.0
        self._last_peak_log = time.monotonic()

        # Mic meter
        if self._level_meter is None and self.config.recording_mode in ("mic", "combined"):
            device = self.config.mic_device or None
            logger.info(f"level-meter[mic]: starting on device={device or 'default'}")
            meter = MicLevelMeter(on_level=self._render_level, device=device)
            if not meter.is_available():
                logger.warning(
                    "level-meter[mic]: unavailable (no parec/pw-record); skipping"
                )
            else:
                meter.start()
                self._level_meter = meter

        # System-audio meter: reads from the SAME monitor source the recorder is
        # using, so the user sees exactly what's being captured to disk.
        if (
            self._system_level_meter is None
            and self.config.recording_mode in ("system", "combined")
            and self.recorder is not None
        ):
            sink = self.recorder.resolved_system_sink or self.config.system_device or None
            monitor = None
            if sink:
                monitor = f"{sink}.monitor"
            logger.info(
                f"level-meter[system]: starting on sink={sink!r}, monitor={monitor!r}"
            )
            sys_meter = MicLevelMeter(on_level=self._render_system_level, device=monitor)
            if not sys_meter.is_available():
                logger.warning(
                    "level-meter[system]: unavailable (no parec/pw-record); skipping"
                )
            else:
                sys_meter.start()
                self._system_level_meter = sys_meter

    def _stop_level_meter(self) -> None:
        """Stop both level meters and log the final peaks."""
        # Final peak log so we have something even if we never hit the 5s window
        logger.info(
            f"level-meter: final peaks "
            f"mic={self._peak_mic_level * 100:.0f}%, "
            f"system={self._peak_system_level * 100:.0f}%"
        )
        for attr in ("_level_meter", "_system_level_meter"):
            meter = getattr(self, attr, None)
            if meter is not None:
                try:
                    meter.stop()
                    logger.debug(f"level-meter: stopped {attr}")
                except Exception as exc:
                    logger.debug(f"level-meter: error stopping {attr}: {exc}")
                setattr(self, attr, None)

    def _start_live_transcript(self) -> None:
        """Start the live transcript preview, if enabled. Never blocks recording."""
        if not self.config.live_transcription or self._live is not None or self.recorder is None:
            return
        mode = self.config.recording_mode
        mic = LiveLeg(speaker=None, device=self.config.mic_device or None)
        sink = self.recorder.resolved_system_sink or self.config.system_device or None
        # Without a monitor the "system" leg would silently fall back to the
        # default source, i.e. the mic, and transcribe you twice.
        system = LiveLeg(speaker=None, device=f"{sink}.monitor") if sink else None
        if mode == "combined":
            mic.speaker = "You"
            legs = [mic]
            if system is not None:
                system.speaker = "Them"
                legs.append(system)
        elif mode == "system":
            legs = [system] if system is not None else []
        else:
            legs = [mic]
        if not legs:
            self._show_live_status("No system audio source to transcribe")
            return

        current = self.recorder.current_file
        sidecar = Path(current).with_suffix(".live.md") if current else None
        if self.config.live_engine == "assemblyai":
            backend = assemblyai_backend(self.config.assemblyai_api_key or os.getenv("ASSEMBLYAI_API_KEY") or "")
        else:
            backend = local_backend(self.config.live_local_model)
        self._live = LiveTranscriber(
            legs, backend, on_update=self._mark_live_dirty, on_status=self._live_status, sidecar=sidecar,
        )
        logger.info(
            f"live: starting engine={self.config.live_engine} model={self.config.live_local_model} "
            f"legs={[(l.speaker, l.device) for l in legs]}, sidecar={sidecar}"
        )
        self._live.start()
        self._live_interval = self.set_interval(0.5, self._render_live_transcript)

    def _prefetch_live_model(self) -> None:
        """Download the local live model before the first recording needs it."""
        if self.config.live_transcription and self.config.live_engine == "local":
            model = LOCAL_MODELS.get(self.config.live_local_model)
            if model is not None and not ensure_model_async(model):
                logger.info(f"live: downloading {model.name} in the background")

    def _stop_live_transcript(self, discard: bool = False) -> None:
        if self._live_interval is not None:
            self._live_interval.stop()
            self._live_interval = None
        live, self._live = self._live, None
        if live is None:
            return
        try:
            # Final turns keep flushing to the sidecar in the background.
            if discard:
                live.discard()
            else:
                live.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"live: error stopping: {exc}")

    def _mark_live_dirty(self) -> None:
        """Called from worker threads; rendering happens on the UI interval."""
        self._live_dirty = True
        # Recognised words mean someone is talking, whatever the meters say.
        if self._silence is not None:
            self._silence.activity(time.time())

    def _check_auto_stop(self) -> None:
        """Warn, then stop, once no leg has had sound for auto_stop_minutes."""
        if self._silence is None or not self.is_recording:
            return
        now = time.time()
        timeout = self.config.auto_stop_minutes * 60
        silent = self._silence.silent_for(now)
        if silent >= timeout:
            minutes = self.config.auto_stop_minutes
            logger.info(f"auto-stop: no sound for {silent:.0f}s; stopping")
            if self.recording_start_time is not None:
                self._pending_trim = self._silence.last_activity - self.recording_start_time + TRIM_PADDING
            self.notify(f"Stopped after {minutes} min of silence. Processing the recording.",
                        severity="warning", timeout=15)
            notify_desktop(f"Recording stopped after {minutes} min of silence", glyph="󰏤")
            self.action_stop_recording()
            return
        if silent >= timeout - warning_lead(timeout):
            remaining = math.ceil(timeout - silent)
            self._set_auto_stop_warning(
                f"No sound for {int(silent // 60)}:{int(silent % 60):02d}. "
                f"Stopping in {remaining}s. Press K to keep recording."
            )
            if not self._auto_stop_warned:
                self._auto_stop_warned = True
                logger.info(f"auto-stop: warning, stopping in {remaining}s")
                self.notify(f"No sound detected. Recording stops in {remaining}s; press K to keep it going.",
                            severity="warning", timeout=10)
                notify_desktop(f"No sound detected. Recording stops in {remaining}s.",
                               urgency="critical", glyph="󰏤")
        elif self._auto_stop_warned:
            self._auto_stop_warned = False
            self._set_auto_stop_warning("")

    def _set_auto_stop_warning(self, text: str) -> None:
        try:
            banner = self.query_one(RecordingView).query_one("#auto-stop-warning", Static)
            banner.update(text)
            banner.display = bool(text)
        except Exception:
            pass

    def action_keep_recording(self) -> None:
        """Reset the silence countdown (the user is still here)."""
        if self._silence is None or not self.is_recording:
            return
        self._silence.activity(time.time())
        if self._auto_stop_warned:
            self._auto_stop_warned = False
            self._set_auto_stop_warning("")
            self.notify("Still recording", severity="information")

    def _live_status(self, message: str, severity: str) -> None:
        """Called from worker threads with problems worth showing."""
        def _show():
            self.notify(message, severity=severity, timeout=8)
            if self._live is not None and not self._live.lines():
                self._show_live_status(message)
        try:
            self.call_from_thread(_show)
        except Exception:
            pass

    def _show_live_status(self, message: str) -> None:
        try:
            view = self.query_one(RecordingView)
            view.query_one("#live-transcript", Static).update(f"[dim]{escape(message)}[/dim]")
        except Exception:
            pass

    def _render_live_transcript(self) -> None:
        if not self._live_dirty or self._live is None:
            return
        self._live_dirty = False
        lines = self._live.lines()
        if not lines:
            return
        rendered = []
        for line in lines:
            speaker = f"[b]{escape(line.speaker)}:[/b] " if line.speaker else ""
            text = escape(line.text) if line.final else f"[dim italic]{escape(line.text)}[/dim italic]"
            rendered.append(f"[dim]{format_timestamp(line.start)}[/dim] {speaker}{text}")
        try:
            view = self.query_one(RecordingView)
            scroll = view.query_one("#live-transcript-scroll", ScrollableContainer)
            # Follow the newest text unless the user scrolled up to reread.
            follow = scroll.scroll_y >= scroll.max_scroll_y - 1
            view.query_one("#live-transcript", Static).update("\n".join(rendered))
            if follow:
                scroll.call_after_refresh(scroll.scroll_end, animate=False)
        except Exception:
            pass

    # Audio extensions accepted by import_recording. These are the ones ffmpeg
    # reads without extra codecs on a stock install, plus mp4 because Zoom /
    # Teams recordings arrive as .mp4 with an audio track.
    IMPORT_AUDIO_EXTENSIONS = ("*.wav", "*.mp3", "*.m4a", "*.ogg", "*.flac", "*.mp4")

    def action_import_recording(self) -> None:
        """Pick an existing audio file from the recordings dir and process it.

        Zoom, Teams, phone voice memos etc. produce files outside this app —
        this lets the transcribe/summarise pipeline run on them without a
        workaround. Feature suggested by @vVasile29 in #14.
        """
        if self.is_recording or self.is_processing:
            self.notify("Wait for the current recording to finish", severity="warning")
            return

        recordings_dir = Path(self.config.recordings_dir).expanduser()
        recordings_dir.mkdir(parents=True, exist_ok=True)

        audio_files = []
        for pattern in self.IMPORT_AUDIO_EXTENSIONS:
            audio_files.extend(recordings_dir.glob(pattern))
        # Most recently modified first — matches "the file I just dropped in".
        audio_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        if not audio_files:
            self.notify(
                f"No audio files found in {recordings_dir}. "
                "Drop a .wav / .m4a / .mp3 / .mp4 file there and try again.",
                severity="warning",
            )
            return

        def on_file_selected(selected_path) -> None:
            if selected_path is None:
                return
            logger.info(f"Importing recording: {selected_path}")
            self.is_processing = True
            self.refresh_bindings()
            self._write_desktop_status("processing")
            self.notify("Processing imported recording…", severity="information")
            # process_recording is @work(exclusive=True, thread=True) so this
            # returns immediately and the pipeline runs in the background.
            self.process_recording(str(selected_path), meeting_title=None, user_notes="")

        self.push_screen(ImportPickerScreen(audio_files, self.config.recordings_dir), on_file_selected)

    def action_start_recording(self) -> None:
        """Start recording and switch to full-screen recording view."""
        if self.is_processing:
            self.notify("Wait for the current recording to finish processing", severity="warning")
            return
        logger.info(
            f"action_start_recording: mode={self.config.recording_mode}, "
            f"mic_device={self.config.mic_device!r}, "
            f"system_device={self.config.system_device!r}"
        )
        if self.recorder and not self.recorder.is_recording():
            try:
                # Start the actual recorder FIRST. If it fails (bad device,
                # missing tool, busy hardware) we want to surface the error
                # without having torn down the main UI.
                self.recorder.start_recording()
                self.is_recording = True
                self.recording_start_time = time.time()
                # Reset mid-recording warning state for this session
                self._warned_misrouted_apps = set()
                self._warned_silent_system = False
                logger.info(
                    f"action_start_recording: recorder running, "
                    f"resolved_system_sink={self.recorder.resolved_system_sink!r}"
                )

                # Now swap UI to recording view
                main_panels = self.query_one("#main-panels", Container)
                main_panels.display = False
                recording_view = RecordingView(
                    live=self.config.live_transcription, auto_stop=self.config.auto_stop_minutes > 0,
                )
                self.mount(recording_view)

                self._write_desktop_status("recording", duration="00:00")
                notify_desktop("Recording started", glyph="󰦕")

                # Get and display audio device info
                device_info = self.recorder.get_audio_device_info()
                logger.info(f"action_start_recording: device_info={device_info}")
                mode_display = {
                    'mic': '🎤 Microphone Only',
                    'system': '🔊 System Audio Only',
                    'combined': '🎤🔊 Microphone + System Audio'
                }
                info_lines = [mode_display.get(device_info['mode'], device_info['mode'])]

                if 'mic_device' in device_info:
                    info_lines.append(f"Mic: {device_info['mic_device']}")
                if 'system_device' in device_info:
                    info_lines.append(f"System: {device_info['system_device']}")
                
                audio_info_text = '\n'.join(info_lines)
                audio_info_widget = recording_view.query_one("#audio-device-info", Static)
                audio_info_widget.update(audio_info_text)
                
                # Start timer updates (every 1 second)
                self.timer_interval = self.set_interval(1.0, self.update_recording_timer)

                # Start the live level meters (mic + system audio).
                # Real-time visual feedback that audio is actually arriving
                # — and CRUCIALLY that system-audio capture isn't silent.
                self._auto_stop_warned = False
                self._pending_trim = None
                self._silence = (
                    SilenceDetector(time.time()) if self.config.auto_stop_minutes > 0 else None
                )
                self._start_level_meter()
                self._start_live_transcript()

                # Refresh the "what is playing right now" list every 3 seconds
                # so the user can see when meeting participants start/stop
                # being captured.
                self._routing_refresh_interval = self.set_interval(
                    3.0, self.update_audio_sources_panel
                )
                self.update_audio_sources_panel()  # populate immediately

                # Update footer bindings
                self.refresh_bindings()
                
            except Exception as e:
                logger.error(f"Failed to start recording: {e}", exc_info=True)
                if self.recorder is not None and self.recorder.current_file is not None:
                    try:
                        self.recorder.cancel_recording()
                    except Exception:
                        logger.exception("Failed to clean up recorder after UI startup error")
                self.notify(f"Failed to start recording: {e}", severity="error")
                self.is_recording = False
                self._write_desktop_status("ready")
                notify_desktop("Recording could not start. Open the app for details.", urgency="critical")
                # Restore main panels if something failed
                try:
                    main_panels = self.query_one("#main-panels", Container)
                    main_panels.display = True
                except Exception:
                    pass
    
    def action_cancel_recording(self) -> None:
        """Ask before discarding an active recording."""
        if not self.is_recording:
            return
        self.push_screen(ConfirmDiscardScreen(), self._handle_discard_confirmation)

    def _handle_discard_confirmation(self, confirmed: Optional[bool]) -> None:
        if confirmed:
            self._discard_recording()

    def _discard_recording(self) -> None:
        """Cancel recording and discard without processing."""
        logger.info("Cancelling recording")
        if not self.is_recording or not self.recorder:
            return
        
        try:
            # Stop timer + level meter + routing refresh
            if self.timer_interval:
                self.timer_interval.stop()
                self.timer_interval = None
            if self._routing_refresh_interval:
                self._routing_refresh_interval.stop()
                self._routing_refresh_interval = None
            self._stop_level_meter()
            self._stop_live_transcript(discard=True)
            self._silence = None
            self._pending_trim = None

            # Discard recording (kills processes, deletes files, no ffmpeg mix)
            self.recorder.cancel_recording()
            self.is_recording = False
            self.recording_start_time = None
            logger.info("Recording cancelled successfully")
            
            self._write_desktop_status("ready")
            
            # Remove recording view
            try:
                recording_view = self.query_one(RecordingView)
                recording_view.remove()
            except Exception:
                pass
            
            # Show main panels
            main_panels = self.query_one("#main-panels", Container)
            main_panels.display = True
            
            # Update footer bindings
            self.refresh_bindings()
            
            # Notify user
            self.notify("Recording cancelled", severity="warning")
            notify_desktop("Recording cancelled", glyph="󰜺")
            
        except Exception as e:
            logger.error(f"Failed to cancel recording: {e}", exc_info=True)
            self.notify(f"Failed to cancel recording: {e}", severity="error")
            self._write_desktop_status("ready")
            notify_desktop("Recording could not be cancelled cleanly. Open the app for details.", urgency="critical")
    
    def action_stop_recording(self) -> None:
        """Stop recording, get title if provided, and process."""
        logger.info("Stopping recording")
        if self.recorder and self.is_recording:
            try:
                # Get meeting title if provided
                meeting_title = None
                user_notes = ""
                try:
                    recording_view = self.query_one(RecordingView)
                    title_input = recording_view.query_one("#meeting-title-input", Input)
                    meeting_title = title_input.value.strip() if title_input.value else None
                    if meeting_title:
                        logger.info(f"Meeting title: {meeting_title}")
                    
                    # Get user notes from text area
                    notes_input = recording_view.query_one("#user-notes-input", TextArea)
                    user_notes = notes_input.text.strip() if notes_input.text else ""
                    if user_notes:
                        logger.info(f"User notes captured: {len(user_notes)} characters")
                except Exception:
                    pass  # No title input found
                
                # Stop timer + level meter + routing refresh
                if self.timer_interval:
                    self.timer_interval.stop()
                    self.timer_interval = None
                if self._routing_refresh_interval:
                    self._routing_refresh_interval.stop()
                    self._routing_refresh_interval = None
                self._stop_level_meter()
                self._stop_live_transcript()
                self._silence = None
                trim_after, self._pending_trim = self._pending_trim, None

                # Stop recording
                audio_path = self.recorder.stop_recording()
                self.is_recording = False
                self.recording_start_time = None
                logger.info(f"Recording stopped. Audio saved to: {audio_path}")

                # Surface per-leg silence warnings BEFORE the user navigates
                # away. This is the bug that ate James' first real meeting:
                # silent system-audio leg → transcript only has his voice.
                if getattr(self.recorder, "last_system_silent", False):
                    self.notify(
                        "⚠ System audio leg looked silent during this recording. "
                        "Other participants may be missing. Temp files preserved.",
                        severity="warning",
                        timeout=15,
                    )
                    notify_desktop(
                        "System audio looked silent. Other participants may be missing.",
                        urgency="critical",
                        glyph="󰓃",
                    )
                if getattr(self.recorder, "last_mic_silent", False):
                    self.notify(
                        "⚠ Microphone leg looked silent during this recording. "
                        "Your voice may be missing. Temp files preserved.",
                        severity="warning",
                        timeout=15,
                    )
                    notify_desktop(
                        "Microphone audio looked silent. Your voice may be missing.",
                        urgency="critical",
                        glyph="󰍭",
                    )
                preserved = getattr(self.recorder, "last_temp_files", [])
                if preserved:
                    logger.warning(
                        f"Preserved temp files for manual recovery: {preserved}"
                    )

                self.is_processing = True
                self._write_desktop_status("processing")
                self._set_processing_stage("󰄬  Preparing transcription…")
                
                # Remove recording view
                try:
                    recording_view = self.query_one(RecordingView)
                    recording_view.remove()
                except Exception:
                    pass
                
                # Show main panels
                main_panels = self.query_one("#main-panels", Container)
                main_panels.display = True
                
                # Update footer bindings
                self.refresh_bindings()
                
                # Process in background
                self.notify("Processing recording...", severity="information")
                notify_desktop("Recording stopped. Transcription is processing.", glyph="󰄬")
                self.process_recording(audio_path, meeting_title, user_notes, trim_after=trim_after)
                
            except Exception as e:
                logger.error(f"Failed to stop recording: {e}", exc_info=True)
                self.notify(f"Failed to stop recording: {e}", severity="error")
                if self.recorder.last_temp_files:
                    self.notify(
                        "Separate mic/system recovery files were preserved in the recordings directory.",
                        severity="warning",
                        timeout=15,
                    )
                self.is_recording = False
                self.is_processing = False
                self.recording_start_time = None
                self._write_desktop_status("ready")
                try:
                    self.query_one(RecordingView).remove()
                except Exception:
                    pass
                try:
                    self.query_one("#main-panels", Container).display = True
                except Exception:
                    pass
                self.refresh_bindings()
                notify_desktop("Recording could not be stopped. Open the app for details.", urgency="critical")
    
    @work(exclusive=True, thread=True)
    def process_recording(self, audio_path: str, meeting_title: Optional[str] = None, user_notes: str = "",
                          trim_after: Optional[float] = None) -> None:
        """Process recording in background thread.

        ``trim_after`` (seconds) cuts the trailing silence of an auto-stopped
        recording before anything else sees the file.
        """
        logger.info(f"Processing recording: {audio_path}")
        try:
            self._current_job_id = jobs.create_job(audio_path, meeting_title, user_notes)
        except OSError as exc:
            logger.warning(f"Could not register transcription job: {exc}")
            self._current_job_id = None
        self.call_from_thread(self.refresh_jobs)
        if trim_after is not None:
            # Atomic replace: a crash here leaves the whole recording, and
            # the job registered above can still be retried.
            self.call_from_thread(self._set_processing_stage, "󰏤  Trimming trailing silence…")
            trim_wav(Path(audio_path), trim_after)
        try:
            engine = self.transcriber.describe()
            if self.config.transcriber == "whisper":
                # Load Whisper model (if not already loaded)
                logger.info("Loading Whisper model")
                self.call_from_thread(self._set_processing_stage, f"󰄬  Loading {engine}…")
                self.call_from_thread(self.notify, f"Loading {engine} model...", severity="information")
                self.transcriber.load_model()
            
            # Transcribe
            logger.info(f"Starting transcription ({engine})")
            self.call_from_thread(self._set_processing_stage, f"󰄬  Transcribing audio with {engine}…")
            self.call_from_thread(self.notify, f"Transcribing audio with {engine} (this may take a few minutes)...", severity="information")
            result = self.transcriber.transcribe(audio_path)
            
            word_count = len(result.text.split())
            logger.info(f"Transcription complete: {word_count} words")
            self.call_from_thread(self.notify, f"✓ Transcribed {word_count} words. Generating AI summary...", severity="information")
            
            # Format transcript
            formatted = format_segments(result.segments)
            
            # Generate note with AI summary (pass custom title if provided)
            logger.info("Creating note with AI summary")
            stage = (
                "󰄬  Summarising with Claude Code…"
                if self.config.ai_provider == "claude-code"
                else "󰄬  Generating meeting note…"
            )
            self.call_from_thread(self._set_processing_stage, stage)
            duration = result.duration or (result.segments[-1].end if result.segments else 0)
            note_path, transcript_path, ai_error = self.note_maker.create_note(
                transcript_text=result.text,
                formatted_transcript=formatted,
                duration=duration,
                title=meeting_title,
                user_notes=user_notes,
                summary_input=result.speaker_text(),
            )
            
            # Update UI
            if ai_error:
                logger.warning(f"Note created but AI summarization failed: {ai_error}")
                self.call_from_thread(self.notify, f"⚠ Note created but {ai_error}", severity="warning")
                self.call_from_thread(self.notify, f"Check ~/.config/omascribe/errors.log for details", severity="warning")
                notify_desktop("Note saved, but AI summarization failed. Click to inspect it.", urgency="critical")
            else:
                logger.info(f"Note created successfully: {note_path}")
                logger.info(f"Transcript saved: {transcript_path}")
                self.call_from_thread(self.notify, f"✓ Note created: {Path(note_path).name}", severity="information")
                notify_desktop("Your note and transcript are ready.", glyph="󰈙")
            if self._current_job_id:
                jobs.remove_job(self._current_job_id)
            self.call_from_thread(self.load_meetings)
            
        except Exception as e:
            if self._current_job_id:
                try:
                    jobs.fail_job(self._current_job_id, str(e))
                except OSError:
                    pass
            logger.error(f"Error processing recording: {e}", exc_info=True)
            self.call_from_thread(self.notify, f"Error processing: {e}", severity="error")
            notify_desktop("Processing failed. Click to open the app and check the private log.", urgency="critical")
            
        finally:
            self._write_desktop_status("ready")
            self.is_processing = False
            self._current_job_id = None
            try:
                self.call_from_thread(self._set_processing_stage, "")
                self.call_from_thread(self.refresh_jobs)
                self.call_from_thread(self.refresh_bindings)
            except Exception:
                pass
    
    def _open_in_new_terminal(self, editor: str, file_path: str) -> bool:
        """
        Open editor in a new terminal window.
        
        Returns:
            True if successfully opened in new terminal, False otherwise
        """
        import shutil
        
        # If running inside tmux, open editor in a new tmux window
        if os.getenv("TMUX"):
            try:
                subprocess.Popen(["tmux", "new-window", "--", editor, file_path])
                return True
            except Exception:
                pass  # Fall through to terminal detection
        # Try to detect terminal emulator (check $TERMINAL first, then common terminals)
        terminal = os.getenv('TERMINAL')
        
        terminal_commands = {
            'alacritty': ['alacritty', '-e', editor, file_path],
            'kitty': ['kitty', editor, file_path],
            'ghostty': ['ghostty', '-e', editor, file_path],
            'wezterm': ['wezterm', 'start', '--', editor, file_path],
            'foot': ['foot', editor, file_path],
            'gnome-terminal': ['gnome-terminal', '--', editor, file_path],
            'konsole': ['konsole', '-e', editor, file_path],
            'xterm': ['xterm', '-e', editor, file_path],
            'urxvt': ['urxvt', '-e', editor, file_path],
            'st': ['st', '-e', editor, file_path],
        }
        
        # If $TERMINAL is set and exists, try it first
        if terminal:
            terminal_name = Path(terminal).name
            if terminal_name in terminal_commands:
                try:
                    subprocess.Popen(terminal_commands[terminal_name])
                    return True
                except Exception:
                    pass  # Fall through to auto-detection
        
        # Auto-detect by checking which terminals are available
        for term_name, cmd in terminal_commands.items():
            if shutil.which(term_name):
                try:
                    subprocess.Popen(cmd)
                    return True
                except Exception:
                    continue
        
        return False
    
    def action_open_in_editor(self) -> None:
        """Open selected note in editor in a new terminal window."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            import shutil
            
            editor = self.config.editor
            file_path = str(viewer.current_note)
            
            # Check if editor exists
            if not shutil.which(editor):
                self.notify(f"✗ Editor '{editor}' not found. Update in settings (,) or install it.", severity="error")
                return
            
            # Try to open in new terminal window
            try:
                if self._open_in_new_terminal(editor, file_path):
                    self.notify(f"✓ Opened in {editor}", severity="information")
                else:
                    # Fallback: open in same terminal (will replace TUI temporarily)
                    subprocess.Popen([editor, file_path])
                    self.notify(f"⚠ Opened in {editor} (same terminal - no terminal emulator detected)", severity="warning")
            except Exception as e:
                self.notify(f"✗ Failed to open editor: {e}", severity="error")
        else:
            self.notify("No note selected", severity="warning")
    
    def action_copy_to_clipboard(self) -> None:
        """Copy selected note to clipboard."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            try:
                with open(viewer.current_note, 'r') as f:
                    content = f.read()
                
                # Try clipboard tools in order: wl-copy (Wayland), xclip, xsel
                import shutil
                
                if shutil.which('wl-copy'):
                    # Wayland (Hyprland, Sway, etc.)
                    process = subprocess.Popen(
                        ['wl-copy'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(content.encode())
                    self.notify("✓ Copied to clipboard", severity="information")
                elif shutil.which('xclip'):
                    # X11 with xclip
                    process = subprocess.Popen(
                        ['xclip', '-selection', 'clipboard'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(content.encode())
                    self.notify("✓ Copied to clipboard", severity="information")
                elif shutil.which('xsel'):
                    # X11 with xsel
                    process = subprocess.Popen(
                        ['xsel', '--clipboard'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(content.encode())
                    self.notify("✓ Copied to clipboard", severity="information")
                else:
                    self.notify("Install wl-clipboard (Wayland) or xclip/xsel (X11)", severity="error")
                    
            except Exception as e:
                self.notify(f"Failed to copy: {e}", severity="error")
        else:
            self.notify("No note selected", severity="warning")
    
    def action_show_in_folder(self) -> None:
        """Show selected note in file manager and focus on the file."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            try:
                import shutil
                file_path = str(viewer.current_note.absolute())
                folder = str(viewer.current_note.parent)

                # If a terminal file browser is configured, use it
                terminal_browser = self.config.terminal_file_browser
                if terminal_browser and shutil.which(terminal_browser):
                    if self._open_in_new_terminal(terminal_browser, folder):
                        self.notify(
                            f"Opened in {terminal_browser}", severity="information"
                        )
                        return

                # Try to detect file manager and use --select flag
                # This focuses on the specific file instead of just opening the folder
                file_managers = [
                    (['dolphin', '--select', file_path], 'dolphin'),  # KDE
                    (['nautilus', '--select', file_path], 'nautilus'),  # GNOME
                    (['nemo', file_path], 'nemo'),  # Cinnamon
                    (['thunar', file_path], 'thunar'),  # XFCE
                    (['pcmanfm', '--select', file_path], 'pcmanfm'),  # LXDE
                ]
                
                # Try each file manager
                opened = False
                for cmd, fm_name in file_managers:
                    if shutil.which(cmd[0]):
                        subprocess.Popen(cmd)
                        self.notify(f"Opened in {fm_name}", severity="information")
                        return

                # Fallback: try to auto-detect a terminal file browser
                terminal_browsers = [
                    "ranger",
                    "yazi",
                    "lf",
                    "nnn",
                    "vifm",
                    "mc",
                    "vidir",
                    "joshuto",
                    "broot",
                ]
                for browser in terminal_browsers:
                    if shutil.which(browser):
                        if self._open_in_new_terminal(browser, folder):
                            self.notify(f"Opened in {browser}", severity="information")
                            return
                
                # Fallback: just open the folder
                subprocess.Popen(['xdg-open', folder])
                self.notify(f"Opened folder (file manager doesn't support --select)", severity="information")

            except Exception as e:
                self.notify(f"Failed to open: {e}", severity="error")
        else:
            self.notify("No note selected", severity="warning")
    
    def action_copy_path(self) -> None:
        """Copy the full absolute path of the selected note to clipboard."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            try:
                import shutil
                file_path = str(viewer.current_note.absolute())
                
                # Try clipboard tools in order: wl-copy (Wayland), xclip, xsel
                if shutil.which('wl-copy'):
                    # Wayland (Hyprland, Sway, etc.)
                    process = subprocess.Popen(
                        ['wl-copy'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(file_path.encode())
                    self.notify(f"✓ Copied path to clipboard", severity="information")
                elif shutil.which('xclip'):
                    # X11 with xclip
                    process = subprocess.Popen(
                        ['xclip', '-selection', 'clipboard'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(file_path.encode())
                    self.notify(f"✓ Copied path to clipboard", severity="information")
                elif shutil.which('xsel'):
                    # X11 with xsel
                    process = subprocess.Popen(
                        ['xsel', '--clipboard'],
                        stdin=subprocess.PIPE
                    )
                    process.communicate(file_path.encode())
                    self.notify(f"✓ Copied path to clipboard", severity="information")
                else:
                    self.notify("Install wl-clipboard (Wayland) or xclip/xsel (X11)", severity="error")
                    
            except Exception as e:
                self.notify(f"Failed to copy path: {e}", severity="error")
        else:
            self.notify("No note selected", severity="warning")
    
    def action_retry_job(self) -> None:
        """Re-run transcription for an interrupted or failed recording."""
        job_item = self._highlighted_job_item()
        if job_item is None or job_item.job["state"] == jobs.RUNNING:
            return
        if self.is_recording or self.is_processing:
            self.notify("Wait for the current recording to finish", severity="warning")
            return
        job = job_item.job
        audio_path = job.get("audio_path", "")
        if not Path(audio_path).exists():
            self.notify(f"Audio file no longer exists: {audio_path}", severity="error")
            return
        logger.info(f"Retrying transcription: {audio_path}")
        self.is_processing = True
        self.refresh_bindings()
        self._write_desktop_status("processing")
        self.notify("Retrying transcription…", severity="information")
        self.process_recording(audio_path, job.get("title") or None, job.get("user_notes") or "")

    def _dismiss_job(self, job_item: JobListItem) -> None:
        if job_item.job["state"] == jobs.RUNNING:
            self.notify("This recording is still being transcribed", severity="warning")
            return
        jobs.remove_job(job_item.job_id)
        self.notify(
            f"Dismissed. Audio kept at {job_item.job.get('audio_path', '')}",
            severity="information",
        )
        self.query_one("#note-viewer", NoteViewer).show_empty()
        self.load_meetings()

    def action_delete_meeting(self) -> None:
        """Delete the selected meeting after confirmation."""
        job_item = self._highlighted_job_item()
        if job_item is not None:
            self._dismiss_job(job_item)
            return
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            # Get the meeting item to show its title
            meeting_item = None
            try:
                meeting_list = self.query_one("#meetings", ListView)
                if meeting_list.highlighted_child and isinstance(meeting_list.highlighted_child, MeetingListItem):
                    meeting_item = meeting_list.highlighted_child
            except Exception:
                pass
            
            title = meeting_item.full_title if meeting_item else viewer.current_note.name
            
            # Show confirmation modal
            self.push_screen(
                ConfirmDeleteScreen(title),
                self.handle_delete_confirmation
            )
        else:
            self.notify("No note selected", severity="warning")
    
    def handle_delete_confirmation(self, confirmed: Optional[bool]) -> None:
        """Handle the result of delete confirmation."""
        if confirmed is True:
            viewer = self.query_one("#note-viewer", NoteViewer)
            if viewer.current_note:
                try:
                    note_path = Path(viewer.current_note)
                    transcript_path = None
                    content = note_path.read_text(encoding="utf-8")
                    if content.startswith("---"):
                        parts = content.split("---", 2)
                        if len(parts) >= 2:
                            for line in parts[1].splitlines():
                                if line.strip().startswith("transcript_file:"):
                                    filename = line.split(":", 1)[1].strip().strip('"')
                                    base = Path(self.config.transcripts_dir).expanduser().resolve()
                                    candidate = (base / filename).resolve()
                                    if candidate.is_relative_to(base):
                                        transcript_path = candidate
                                    break

                    staged_note = note_path.with_name(f".{note_path.name}.deleting-{os.getpid()}")
                    staged_transcript = None
                    note_path.replace(staged_note)
                    try:
                        if transcript_path and transcript_path.exists():
                            staged_transcript = transcript_path.with_name(
                                f".{transcript_path.name}.deleting-{os.getpid()}"
                            )
                            transcript_path.replace(staged_transcript)
                    except Exception:
                        staged_note.replace(note_path)
                        raise

                    for staged in (staged_note, staged_transcript):
                        if staged is not None:
                            try:
                                staged.unlink()
                            except OSError:
                                logger.warning(f"Could not purge staged deleted file: {staged}")
                    self.notify("✓ Deleted meeting and transcript", severity="information")
                    
                    # Clear viewer
                    viewer.show_empty()
                    
                    # Reload meetings list
                    self.load_meetings()
                    
                except Exception as e:
                    self.notify(f"Failed to delete: {e}", severity="error")
    
    def action_edit_title(self) -> None:
        """Edit the title of the selected meeting."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            # Get the current title
            meeting_item = None
            try:
                meeting_list = self.query_one("#meetings", ListView)
                if meeting_list.highlighted_child and isinstance(meeting_list.highlighted_child, MeetingListItem):
                    meeting_item = meeting_list.highlighted_child
            except Exception:
                pass
            
            current_title = meeting_item.full_title if meeting_item else "Meeting"
            
            # Show edit modal
            self.push_screen(
                EditTitleScreen(current_title),
                self.handle_edit_title
            )
        else:
            self.notify("No note selected", severity="warning")
    
    def handle_edit_title(self, new_title: Optional[str]) -> None:
        """Handle the result of title editing."""
        if new_title:
            viewer = self.query_one("#note-viewer", NoteViewer)
            if viewer.current_note:
                try:
                    # Read the file
                    with open(viewer.current_note, 'r') as f:
                        content = f.read()
                    
                    # Update the title in frontmatter
                    if content.startswith('---'):
                        parts = content.split('---', 2)
                        if len(parts) >= 3:
                            frontmatter = parts[1]
                            body = parts[2]
                            
                            # Replace title line
                            lines = frontmatter.split('\n')
                            new_lines = []
                            for line in lines:
                                if line.strip().startswith('title:'):
                                    new_lines.append(f'title: "{new_title}"')
                                else:
                                    new_lines.append(line)
                            
                            new_frontmatter = '\n'.join(new_lines)
                            new_content = f"---{new_frontmatter}---{body}"
                            
                            # Write back to file
                            with open(viewer.current_note, 'w') as f:
                                f.write(new_content)
                            
                            self.notify(f"✓ Updated title", severity="information")
                            
                            # Reload meetings and refresh viewer
                            self.load_meetings()
                            viewer.show_note(viewer.current_note)
                    
                except Exception as e:
                    self.notify(f"Failed to update title: {e}", severity="error")
    
    def action_manage_tags(self) -> None:
        """Manage tags for the selected meeting."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            # Get the current tags
            meeting_item = None
            try:
                meeting_list = self.query_one("#meetings", ListView)
                if meeting_list.highlighted_child and isinstance(meeting_list.highlighted_child, MeetingListItem):
                    meeting_item = meeting_list.highlighted_child
            except Exception:
                pass
            
            current_tags = meeting_item.tags if meeting_item else []
            
            # Show tags modal
            self.push_screen(
                ManageTagsScreen(current_tags),
                self.handle_manage_tags
            )
        else:
            self.notify("No note selected", severity="warning")
    
    def handle_manage_tags(self, new_tags: Optional[list]) -> None:
        """Handle the result of tag management."""
        if new_tags is not None:
            viewer = self.query_one("#note-viewer", NoteViewer)
            if viewer.current_note:
                try:
                    # Read the file
                    with open(viewer.current_note, 'r') as f:
                        content = f.read()
                    
                    # Update the tags in frontmatter
                    if content.startswith('---'):
                        parts = content.split('---', 2)
                        if len(parts) >= 3:
                            frontmatter = parts[1]
                            body = parts[2]
                            
                            # Build new tags list (always include default tags)
                            all_tags = ['meeting', 'auto-generated'] + new_tags
                            tags_str = f"tags: [{', '.join(all_tags)}]"
                            
                            # Replace tags line
                            lines = frontmatter.split('\n')
                            new_lines = []
                            tags_found = False
                            for line in lines:
                                if line.strip().startswith('tags:'):
                                    new_lines.append(tags_str)
                                    tags_found = True
                                else:
                                    new_lines.append(line)
                            
                            # If no tags line exists, add it before the closing ---
                            if not tags_found:
                                new_lines.insert(-1, tags_str)
                            
                            new_frontmatter = '\n'.join(new_lines)
                            new_content = f"---{new_frontmatter}---{body}"
                            
                            # Write back to file
                            with open(viewer.current_note, 'w') as f:
                                f.write(new_content)
                            
                            tag_count = len(new_tags)
                            self.notify(f"✓ Updated tags ({tag_count} custom tag{'s' if tag_count != 1 else ''})", severity="information")
                            
                            # Reload meetings and refresh viewer
                            self.load_meetings()
                            viewer.show_note(viewer.current_note)
                    
                except Exception as e:
                    self.notify(f"Failed to update tags: {e}", severity="error")
    
    def action_view_transcript(self) -> None:
        """View transcript for the selected meeting."""
        viewer = self.query_one("#note-viewer", NoteViewer)
        if viewer.current_note:
            # Guard against the underlying note file having been deleted
            # since it was loaded (e.g. cleaned up externally) — otherwise
            # the open() below crashes with FileNotFoundError.
            if not Path(viewer.current_note).exists():
                self.notify("Note file no longer exists", severity="warning")
                return
            try:
                # Read note to get transcript_file from frontmatter
                with open(viewer.current_note, 'r') as f:
                    content = f.read()
                
                # Parse transcript_file from frontmatter
                transcript_filename = None
                if content.startswith('---'):
                    parts = content.split('---', 2)
                    if len(parts) >= 2:
                        frontmatter = parts[1]
                        for line in frontmatter.split('\n'):
                            if line.strip().startswith('transcript_file:'):
                                transcript_filename = line.split(':', 1)[1].strip().strip('"')
                                break
                
                if transcript_filename:
                    transcript_path = Path(self.config.transcripts_dir).expanduser() / transcript_filename
                    
                    if transcript_path.exists():
                        self.push_screen(TranscriptViewer(transcript_path))
                    else:
                        self.notify(f"Transcript not found: {transcript_filename}", severity="error")
                else:
                    self.notify("This note doesn't have a separate transcript file", severity="warning")
                    
            except Exception as e:
                logger.error(f"Error viewing transcript: {e}", exc_info=True)
                self.notify(f"Error viewing transcript: {e}", severity="error")
        else:
            self.notify("No note selected", severity="warning")
    
    def action_edit_transcript(self, transcript_path: Path) -> None:
        """Open transcript in external editor."""
        editor = self.config.editor or os.environ.get('EDITOR', 'vim')
        
        try:
            # Suspend the app to open editor
            with self.suspend():
                subprocess.run([editor, str(transcript_path)])
            
            self.notify(f"Edited: {transcript_path.name}")
        except Exception as e:
            logger.error(f"Error opening editor: {e}", exc_info=True)
            self.notify(f"Error opening editor: {e}", severity="error")
    
    def action_open_settings(self) -> None:
        """Open the settings screen."""
        if self.is_recording or self.is_processing:
            self.notify("Settings are unavailable while recording or processing", severity="warning")
            return
        self.push_screen(SettingsScreen(self.config), self.handle_settings_closed)

    def action_audio_test(self) -> None:
        """Open the audio test / diagnostics screen.

        Disabled while a real recording is in flight so the test capture
        can't fight the meeting capture for the same source.
        """
        if self.is_recording or self.is_processing:
            self.notify("Stop the current recording before running the audio test.",
                        severity="warning")
            return
        self.push_screen(AudioTestScreen(self.config))

    def _set_processing_stage(self, message: str) -> None:
        banner = self.query_one("#processing-banner", Static)
        banner.update(message)
        banner.display = bool(message)
        if message and self._current_job_id:
            stage = message.split("  ", 1)[-1].rstrip("…").strip()
            try:
                jobs.update_stage(self._current_job_id, stage)
            except OSError:
                pass
            self.refresh_jobs()
    
    def _build_pipeline(self) -> None:
        """(Re)build transcriber and note maker from the current config."""
        self.transcriber = build_transcriber(self.config)
        self.note_maker = NoteMaker(
            output_dir=self.config.notes_dir,
            transcripts_dir=self.config.transcripts_dir,
            ai_provider=self.config.ai_provider,
            ai_model=self.config.ai_model,
            api_key=self.config.provider_api_key(),
        )
        self.notes_dir = Path(self.config.notes_dir).expanduser()
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self._prefetch_live_model()

    def handle_settings_closed(self, new_config: Optional[AppConfig]) -> None:
        """Handle settings screen closing."""
        if new_config:
            # Settings were saved, reload config and components
            self.config = new_config
            
            # Reinitialize components with new config
            self._build_pipeline()

            # Reinitialize recorder if not currently recording
            if not self.is_recording:
                self.recorder = AudioRecorder(
                    output_dir=self.config.recordings_dir,
                    mode=self.config.recording_mode,
                    dev_mode=self.dev_mode,
                    mic_device=self.config.mic_device or None,
                    system_device=self.config.system_device or None,
                )
            
            # Reload meetings from potentially new directory
            self.load_meetings()
            
            self.notify("✓ Settings saved and applied", severity="information")


def run(dev_mode: bool = False):
    """Run the application."""
    # Pre-initialize the multiprocessing resource tracker while sys.stderr
    # is still the real fd 2.  Textual's app.run() redirects stderr to a
    # _PrintCapture whose fileno() returns -1, which later causes
    # "bad value(s) in fds_to_keep" when whisper/tqdm triggers
    # resource_tracker._launch().
    try:
        multiprocessing.resource_tracker.ensure_running()
    except Exception:
        pass  # Non-critical, best effort

    # Belt-and-braces: tqdm lazily creates a multiprocessing.RLock the first
    # time it is used, which on Python 3.14 also triggers the same
    # fork_exec/fds_to_keep validation against a now-closed stderr. Force
    # tqdm's lock to be created here while stderr is still valid; tqdm caches
    # it at the class level so whisper's later progress bars reuse it.
    try:
        import tqdm
        tqdm.tqdm.get_lock()
    except Exception:
        pass  # Non-critical, best effort

    app = OmascribeApp(dev_mode=dev_mode)
    app.run()
