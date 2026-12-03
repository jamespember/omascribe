"""From a finished recording to a saved note, without any UI.

Runs on a worker thread. The job registry is kept up to date throughout, so a
recording whose processing fails or is interrupted can always be retried.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import jobs
from .auto_stop import trim_wav
from .config import AppConfig
from .logger import get_logger
from .note_maker import NoteMaker
from .transcriber import build_transcriber, format_segments

logger = get_logger(__name__)

_RECORDING_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{6}$")


def recorded_at(audio_path: str) -> Optional[datetime]:
    """When a recording started, from the name the recorder gave it. None for
    imported files, whose names mean nothing to us."""
    stem = Path(audio_path).stem
    if not _RECORDING_NAME.match(stem):
        return None
    try:
        return datetime.strptime(stem, "%Y-%m-%d-%H%M%S")
    except ValueError:
        return None


@dataclass
class Processed:
    note_path: str
    transcript_path: str
    ai_error: Optional[str]
    # What went into the note, for a caller whose user kept typing meanwhile.
    title: Optional[str]
    user_notes: str


class Pipeline:
    def __init__(self, config: AppConfig):
        self.config = config
        self.transcriber = build_transcriber(config)
        self.note_maker = NoteMaker(
            output_dir=config.notes_dir,
            transcripts_dir=config.transcripts_dir,
            ai_provider=config.ai_provider,
            ai_model=config.ai_model,
            api_key=config.provider_api_key(),
        )

    def process(
        self,
        audio_path: str,
        title: Optional[str] = None,
        user_notes: str = "",
        *,
        trim_after: Optional[float] = None,
        job_id: Optional[str] = None,
        on_stage: Callable[[str], None] = lambda stage: None,
        on_transcribed: Callable[[int], None] = lambda words: None,
        latest: Optional[Callable[[], tuple[Optional[str], str]]] = None,
    ) -> Processed:
        """Transcribe, summarise and save. Raises on failure, with the job
        marked as failed and the audio kept.

        ``trim_after`` (seconds) cuts the silent tail of an auto-stopped
        recording first. ``latest`` re-reads ``(title, user_notes)`` just
        before summarising, for notes edited during transcription.
        """
        logger.info(f"Processing recording: {audio_path}")
        if job_id is None:
            try:
                job_id = jobs.create_job(audio_path, title, user_notes)
            except OSError as exc:
                logger.warning(f"Could not register transcription job: {exc}")

        def stage(text: str) -> None:
            if job_id:
                try:
                    jobs.update_stage(job_id, text)
                except OSError:
                    pass
            on_stage(text)

        try:
            if trim_after is not None:
                # Atomic replace: a crash here leaves the whole recording, and
                # the job registered above can still be retried.
                stage("Trimming trailing silence")
                trim_wav(Path(audio_path), trim_after)

            engine = self.transcriber.describe()
            if self.config.transcriber == "whisper":
                stage(f"Loading {engine}")
                self.transcriber.load_model()
            stage(f"Transcribing audio with {engine}")
            result = self.transcriber.transcribe(audio_path)
            words = len(result.text.split())
            logger.info(f"Transcription complete: {words} words")
            on_transcribed(words)

            stage("Summarising with Claude Code" if self.config.ai_provider == "claude-code"
                  else "Generating meeting note")
            if latest is not None:
                title, user_notes = latest()
            duration = result.duration or (result.segments[-1].end if result.segments else 0)
            note_path, transcript_path, ai_error = self.note_maker.create_note(
                transcript_text=result.text,
                formatted_transcript=format_segments(result.segments),
                duration=duration,
                title=title,
                user_notes=user_notes,
                summary_input=result.speaker_text(),
                started_at=recorded_at(audio_path),
            )
        except Exception as exc:
            logger.error(f"Error processing recording: {exc}", exc_info=True)
            if job_id:
                try:
                    jobs.fail_job(job_id, str(exc))
                except OSError:
                    pass
            raise
        if job_id:
            jobs.remove_job(job_id)
        logger.info(f"Note created: {note_path}; transcript: {transcript_path}; AI error: {ai_error}")
        return Processed(note_path, transcript_path, ai_error, title, user_notes)
