"""Recording and processing for the desktop window, without any GTK.

A recording belongs to a draft. When it stops, the draft's recording joins a
queue that one worker thread turns into meeting notes, so the next meeting can
be recorded while the last one is still being transcribed.

``emit`` receives event dicts for the page and must be safe to call from any
thread. Public methods may block (starting and stopping audio does), so the
window calls them off its own thread.
"""

from __future__ import annotations

import os
import queue
import shlex
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .. import calendars, jobs
from ..config import AppConfig, load_config, validate_config
from ..desktop import clear_status, notify_desktop, read_status, write_status
from ..live_transcriber import prefetch_model
from ..logger import get_logger
from ..pipeline import Pipeline
from ..session import RecordingSession, build_recorder
from ..transcriber import format_timestamp
from . import settings
from .library import Library

logger = get_logger(__name__)

LEVEL_INTERVAL = 0.08
ROUTING_INTERVAL = 4.0


def window_config() -> AppConfig:
    """The saved settings, with folders made absolute. If the AI settings are
    broken, record without a summary rather than not at all."""
    config = settings.resolved(load_config())
    valid, error = validate_config(config)
    if valid:
        return config
    logger.error(f"desktop: invalid configuration: {error}")
    fallback = replace(config, ai_provider="none")
    if validate_config(fallback)[0]:
        return fallback
    raise ValueError(f"There's a problem in your settings: {error}")


def other_window_state() -> Optional[str]:
    """What another running Omascribe (the terminal app) is doing, if there is one."""
    status = read_status()
    return status.get("state") if status and status.get("pid") != os.getpid() else None


def notify(body: str, **kwargs) -> None:
    notify_desktop(body, on_click=shlex.quote(str(Path(sys.argv[0]).absolute())), **kwargs)


class Controller:
    def __init__(
        self,
        library: Library,
        emit: Callable[[dict], None],
        get_config: Callable[[], AppConfig] = window_config,
        make_recorder: Callable = build_recorder,
        make_pipeline: Callable = Pipeline,
    ):
        self.library = library
        self.emit = emit
        self._get_config = get_config
        self._make_recorder = make_recorder
        self._make_pipeline = make_pipeline
        self._commands = threading.RLock()  # one start/stop/discard at a time
        self._session: Optional[RecordingSession] = None
        self._draft: Optional[str] = None
        self._stopping = False
        self._silence: Optional[dict] = None
        self._levels = {"mic": 0.0, "system": 0.0}
        self._last_levels = 0.0
        self._live_dirty = False
        self._live_sent: list[dict] = []
        self._last_routing = 0.0
        self._pipeline: Optional[Pipeline] = None
        self._queue: queue.Queue = queue.Queue()
        self._pending = 0
        self._pending_lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._status_lock = threading.Lock()

    # -- what's going on -------------------------------------------------

    @property
    def is_recording(self) -> bool:
        return self._session is not None

    @property
    def is_processing(self) -> bool:
        return self._pending > 0

    def recording(self) -> Optional[dict]:
        session = self._session
        if session is None:
            return None
        return {
            "id": self._draft,
            "started": session.started_at,
            "stopping": self._stopping,
            "live": session.config.live_transcription,
            "silence": self._silence,
        }

    def live_lines(self) -> list[dict]:
        session = self._session
        live = session.live if session is not None else None
        if live is None:
            return []
        return [
            {"time": format_timestamp(line.start), "speaker": line.speaker or "", "text": line.text, "final": line.final}
            for line in live.lines()
        ]

    def items(self, query: str = "") -> list[dict]:
        """The library, with what's happening to each recording."""
        unfinished = {job["audio_path"]: job for job in jobs.list_jobs() if job.get("audio_path")}
        items = self.library.list(query)
        for item in items:
            item["job"] = self._job(unfinished.pop(item["audio"], None)) if item["audio"] else None
            item["recording"] = item["kind"] == "draft" and item["id"] == self._draft
        if query.strip():
            # A draft hidden by the search must not come back as a bare job.
            for draft in self.library.list():
                unfinished.pop(draft["audio"], None)
        words = query.lower().split()
        for job in unfinished.values():  # from the terminal app
            title = jobs.display_title(job)
            if all(word in title.lower() for word in words):
                when = datetime.fromtimestamp(job.get("started_at") or time.time())
                items.append({
                    "id": job["id"], "kind": "job", "title": title, "when": when.isoformat(timespec="seconds"),
                    "duration": int(job.get("audio_seconds") or 0), "tags": [], "snippet": "", "audio": "",
                    "job": self._job(job), "recording": False,
                })
        items.sort(key=lambda item: item["when"], reverse=True)
        return items

    def note(self, kind: str, note_id: str) -> dict:
        note = self.library.get(kind, note_id)
        job = next((j for j in jobs.list_jobs() if j.get("audio_path") == note["audio"]), None) if note["audio"] else None
        note["job"] = self._job(job)
        return note

    def calendar(self) -> dict:
        """Today's meetings from the calendars in the settings, not over yet."""
        urls = load_config().calendar_urls
        if not urls:
            return {"events": [], "problems": []}
        try:
            found = calendars.upcoming(urls)
        except ImportError:
            return {"events": [], "problems": ["Calendars need icalendar. Run integrations/desktop/install.sh."]}
        today = datetime.now().astimezone().date()
        events = [e for e in found["events"] if e.starts.astimezone().date() <= today]
        return {"events": calendars.as_page(events), "problems": found["problems"]}

    @staticmethod
    def _job(job: Optional[dict]) -> Optional[dict]:
        if job is None:
            return None
        return {key: job.get(key) for key in ("id", "state", "stage", "error", "started_at")}

    # -- recording ---------------------------------------------------------

    def start(self, draft_id: str) -> None:
        with self._commands:
            if self._session is not None:
                raise RuntimeError("Another note is being recorded.")
            if other_window_state() == "recording":
                raise RuntimeError("Omascribe is already recording in another window.")
            if self.library.get("draft", draft_id)["audio"]:
                raise RuntimeError("This note already has a recording.")
            config = self._get_config()
            session = RecordingSession(
                config, self._make_recorder(config), on_level=self._on_level,
                on_live_change=self._on_live_change, on_live_status=self._on_live_status,
            )
            session.start()
            self._draft, self._stopping, self._silence = draft_id, False, None
            self._live_sent, self._live_dirty = [], False
            self._last_routing = time.monotonic()
            self._session = session
            session.start_monitors()
        self._publish_status()
        self._emit_recording()
        notify("Recording started", glyph="󰦕")

    def stop(self) -> None:
        """Stop, and queue the recording for processing."""
        with self._commands:
            session, draft_id = self._session, self._draft
            if session is None or draft_id is None:
                return
            self._stopping = True
            self._emit_recording()
            try:
                stopped = session.stop()
                audio = str(Path(stopped.audio_path).absolute())
                self.library.set_draft_audio(draft_id, audio)
                self._enqueue(audio, draft_id, stopped.trim_after)
            except Exception as exc:
                logger.error(f"desktop: failed to stop recording: {exc}", exc_info=True)
                kept = getattr(session.recorder, "last_temp_files", [])
                where = f" The separate audio files were kept in {Path(kept[0]).parent}." if kept else ""
                self._notice(f"The recording couldn't be finished. {exc}{where}")
                notify("Recording could not be finished. Open the app for details.", urgency="critical")
                return
            finally:
                self._session = self._draft = self._silence = None
                self._stopping = False
                self._publish_status()
                self._emit_recording()
        if stopped.system_silent:
            self._notice("The other side of the call sounded silent, so it may be missing from this note.")
            notify("System audio looked silent. Other participants may be missing.", urgency="critical", glyph="󰓃")
        if stopped.mic_silent:
            self._notice("Your microphone sounded silent, so your voice may be missing from this note.")
            notify("Microphone audio looked silent. Your voice may be missing.", urgency="critical", glyph="󰍭")

    def discard(self) -> None:
        """Stop and delete the audio. The note itself stays."""
        with self._commands:
            session = self._session
            if session is None:
                return
            try:
                session.discard()
            finally:
                self._session = self._draft = self._silence = None
                self._publish_status()
                self._emit_recording()

    def keep_recording(self) -> None:
        if self._session is not None:
            self._session.keep_recording()
            self._silence = None
            self._emit_recording()

    def enable_live(self) -> None:
        """Turn on the live transcript in the settings, and for this recording."""
        if "pending" in settings.change({"live_transcription": True}):
            raise RuntimeError("The live transcript needs an AssemblyAI key. Add it in Settings.")
        with self._commands:
            session = self._session
            if session is not None and not self._stopping:
                session.config.live_transcription = True
                session.start_live()
        if session is None:
            prefetch_model(load_config())
        self._emit_recording()

    def change_settings(self, changes: dict) -> dict:
        """Save settings. A running recording keeps the ones it started with."""
        moving = set(changes) & set(settings.FOLDERS)
        if moving and (self.is_recording or self.is_processing):
            raise RuntimeError("Folders can't change while a meeting is being recorded or processed.")
        page = settings.change(changes)
        if "pending" not in page:
            config = load_config()
            prefetch_model(config)
            if moving:
                self._follow_folders(settings.resolved(config))
                self.emit({"type": "jobs"})
        return page

    def _follow_folders(self, config: AppConfig) -> None:
        self.library.notes_dir = Path(config.notes_dir)
        self.library.transcripts_dir = Path(config.transcripts_dir)

    def tick(self) -> None:
        """Twice a second, from the window's thread."""
        session = self._session
        if session is None or self._stopping:
            return
        self._send_live()
        if not session.recorder.is_healthy():
            logger.error("desktop: a capture process exited unexpectedly; stopping")
            self._notice("A recording source stopped unexpectedly. Saving what was captured.")
            self._stop_in_background()
            return
        quiet = session.check_silence()
        if quiet is not None and quiet.stop:
            minutes = session.config.auto_stop_minutes
            self._notice(f"Recording stopped after {minutes} minutes of silence.")
            notify(f"Recording stopped after {minutes} min of silence", glyph="󰏤")
            self._stop_in_background()
            return
        silence = {"silent": int(quiet.silent), "remaining": quiet.remaining} if quiet else None
        if silence != self._silence:
            if self._silence is None:
                notify(f"No sound detected. Recording stops in {silence['remaining']}s.", urgency="critical", glyph="󰏤")
            self._silence = silence
            self._emit_recording()
        self._publish_status()
        if time.monotonic() - self._last_routing >= ROUTING_INTERVAL:
            self._last_routing = time.monotonic()
            threading.Thread(target=self._check_routing, args=(session,), daemon=True).start()

    def _stop_in_background(self) -> None:
        self._stopping = True  # so the next tick doesn't do this again
        threading.Thread(target=self.stop, name="stop-recording").start()

    def _check_routing(self, session: RecordingSession) -> None:
        if session.config.recording_mode == "mic":
            return
        try:
            missed = session.routing().newly_missed
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"desktop: routing check failed: {exc}")
            return
        for app, _sink in missed:
            self._notice(f"{app} is playing through a different output, so its sound isn't being recorded.")
            notify("A meeting app is playing through a different output. Its audio will not be recorded.",
                   urgency="critical", glyph="󰓃")

    def _on_level(self, leg: str, level: float) -> None:
        self._levels[leg] = max(self._levels[leg], level)
        now = time.monotonic()
        if now - self._last_levels >= LEVEL_INTERVAL:
            self._last_levels = now
            levels, self._levels = self._levels, {"mic": 0.0, "system": 0.0}
            self.emit({"type": "levels", **{k: round(v, 3) for k, v in levels.items()}})

    def _on_live_change(self) -> None:
        self._live_dirty = True

    def _on_live_status(self, message: str, severity: str) -> None:
        self.emit({"type": "live-status", "message": message})

    def _send_live(self) -> None:
        """Send the lines from the first one that changed."""
        if not self._live_dirty:
            return
        self._live_dirty = False
        lines, sent = self.live_lines(), self._live_sent
        same = 0
        while same < min(len(lines), len(sent)) and lines[same] == sent[same]:
            same += 1
        self._live_sent = lines
        self.emit({"type": "live", "from": same, "lines": lines[same:]})

    # -- processing ----------------------------------------------------------

    def retry(self, kind: str, note_id: str) -> None:
        """Process a recording again after it failed or was interrupted."""
        if kind == "draft":
            audio, draft_id, title, notes = self.library.get("draft", note_id)["audio"], note_id, None, ""
        else:
            job = next((j for j in jobs.list_jobs() if j["id"] == note_id), None)
            if job is None:
                raise RuntimeError("That recording has already been processed.")
            audio, draft_id = job["audio_path"], None
            title, notes = job.get("title") or None, job.get("user_notes") or ""
        if any(j["state"] == jobs.RUNNING and j.get("audio_path") == audio for j in jobs.list_jobs()):
            raise RuntimeError("This recording is already being processed.")
        if not audio or not Path(audio).exists():
            raise RuntimeError("The audio file for this note no longer exists.")
        self._enqueue(audio, draft_id, None, title, notes)

    def dismiss(self, job_id: str) -> None:
        if any(j["id"] == job_id and j["state"] == jobs.RUNNING for j in jobs.list_jobs()):
            raise RuntimeError("This recording is still being processed.")
        jobs.remove_job(job_id)
        self.emit({"type": "jobs"})

    def delete_draft(self, draft_id: str) -> None:
        """Delete a draft. A recording it has stays in the recordings folder."""
        if draft_id == self._draft:
            raise RuntimeError("Stop the recording first.")
        job = self.note("draft", draft_id)["job"]
        if job is not None:
            self.dismiss(job["id"])
        self.library.delete_draft(draft_id)

    def _draft_text(self, draft_id: str) -> tuple[Optional[str], str]:
        draft = self.library.get("draft", draft_id)
        return draft["title"] or None, draft["mine"].strip()

    def _enqueue(self, audio: str, draft_id: Optional[str], trim_after: Optional[float],
                 title: Optional[str] = None, notes: str = "") -> None:
        if draft_id is not None:
            title, notes = self._draft_text(draft_id)
        job_id = None
        try:
            job_id = jobs.create_job(audio, title, notes)
            if self.is_processing:
                jobs.update_stage(job_id, "Waiting for the previous meeting")
        except OSError as exc:
            logger.warning(f"desktop: could not register transcription job: {exc}")
        with self._pending_lock:
            self._pending += 1
        self._queue.put((audio, draft_id, trim_after, title, notes, job_id))
        if self._worker is None:
            self._worker = threading.Thread(target=self._work, name="processing", daemon=True)
            self._worker.start()
        self.emit({"type": "jobs"})

    def _work(self) -> None:
        while True:
            task = self._queue.get()
            try:
                self._process(*task)
            except Exception as exc:
                logger.error(f"desktop: processing failed: {exc}", exc_info=True)
                self._notice(f"A recording couldn't be turned into a note. {exc}")
                notify("Processing failed. Click to open the app and try again.", urgency="critical")
            finally:
                with self._pending_lock:
                    self._pending -= 1
                self._publish_status()
                self.emit({"type": "jobs"})
                if not self.is_processing:
                    self.emit({"type": "idle"})

    def _process(self, audio: str, draft_id: Optional[str], trim_after: Optional[float],
                 title: Optional[str], notes: str, job_id: Optional[str]) -> None:
        self._publish_status()
        try:
            config = self._get_config()
            self._follow_folders(config)  # the terminal app may have moved them
            if self._pipeline is None or self._pipeline.config != config:
                self._pipeline = self._make_pipeline(config)  # else keep the loaded Whisper model
        except Exception as exc:
            if job_id:
                jobs.fail_job(job_id, str(exc))
            raise
        done = self._pipeline.process(
            audio, title, notes, trim_after=trim_after, job_id=job_id,
            on_stage=lambda _stage: self.emit({"type": "jobs"}),
            latest=(lambda: self._draft_text(draft_id)) if draft_id else None,
        )
        meeting_id = Path(done.note_path).stem
        if draft_id:
            self.library.finish_draft(draft_id, meeting_id, done.title, done.user_notes)
        self.emit({"type": "finished", "draft": draft_id, "meeting": meeting_id})
        if done.ai_error:
            self._notice(f"The note was saved without an AI summary. {done.ai_error}")
            notify("Note saved, but AI summarization failed.", urgency="critical")
        else:
            notify("Your note and transcript are ready.", glyph="󰈙")

    # -- leaving -------------------------------------------------------------

    def shutdown(self) -> None:
        """The process is about to end: save the audio of a running recording.
        Its job shows up as interrupted next time, ready to retry."""
        try:
            self.stop()
        finally:
            clear_status()

    # -- helpers -------------------------------------------------------------

    def _notice(self, message: str) -> None:
        self.emit({"type": "notice", "message": message})

    def _emit_recording(self) -> None:
        self.emit({"type": "recording", "recording": self.recording()})

    def _publish_status(self) -> None:
        """Tell the bar and panel, without taking over from another window.

        Locked, so a thread that looked before a change can't write after it.
        """
        with self._status_lock:
            try:
                session = self._session
                if session is not None:
                    elapsed = session.elapsed
                    write_status("recording", f"{elapsed // 60:02d}:{elapsed % 60:02d}")
                elif self.is_processing and other_window_state() != "recording":
                    write_status("processing")
                elif not self.is_processing:
                    clear_status()
            except OSError as exc:
                logger.warning(f"desktop: could not update status: {exc}")
