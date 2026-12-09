"""One recording in progress, without any UI.

Both front ends (the terminal app and the desktop window) drive this: it owns
the recorder, the level meters, the live transcript and silence detection.
Callbacks run on worker threads; each front end moves them to its own thread.
"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .auto_stop import TRIM_PADDING, SilenceDetector, warning_lead
from .config import AppConfig
from .level_meter import MicLevelMeter
from .live_transcriber import LiveLeg, LiveTranscriber, assemblyai_backend, local_backend
from .logger import get_logger
from .recorder import AudioRecorder, _sink_index_to_name, is_meeting_app, list_active_sink_inputs

logger = get_logger(__name__)

PEAK_LOG_SECONDS = 5.0


def build_recorder(config: AppConfig, dev_mode: bool = False) -> AudioRecorder:
    return AudioRecorder(
        output_dir=config.recordings_dir,
        mode=config.recording_mode,
        dev_mode=dev_mode,
        mic_device=config.mic_device or None,
        system_device=config.system_device or None,
    )


@dataclass
class Silence:
    """The recording is quiet enough to warn about, or to stop."""

    silent: float
    remaining: int
    stop: bool


@dataclass
class Routing:
    """Which apps are playing into the captured output, and which aren't."""

    target: Optional[str]
    captured: list[str] = field(default_factory=list)
    elsewhere: list[tuple[str, str]] = field(default_factory=list)  # (app, output)
    newly_missed: list[tuple[str, str]] = field(default_factory=list)  # meeting apps, once each


@dataclass
class Stopped:
    audio_path: str
    trim_after: Optional[float]
    mic_silent: bool
    system_silent: bool


class RecordingSession:
    def __init__(
        self,
        config: AppConfig,
        recorder: AudioRecorder,
        on_level: Callable[[str, float], None] = lambda leg, level: None,
        on_live_change: Callable[[], None] = lambda: None,
        on_live_status: Callable[[str, str], None] = lambda message, severity: None,
    ):
        self.config = config
        self.recorder = recorder
        self.started_at: Optional[float] = None
        self.live: Optional[LiveTranscriber] = None
        self.silence: Optional[SilenceDetector] = None
        self.trim_after: Optional[float] = None
        self._on_level = on_level
        self._on_live_change = on_live_change
        self._on_live_status = on_live_status
        self._meters: list[MicLevelMeter] = []
        self._peak_lock = threading.Lock()
        self._peaks = {"mic": 0.0, "system": 0.0}
        self._last_peak_log = 0.0
        self._warned_silent_system = False
        self._warned_apps: set[str] = set()

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Start capturing. Raises if the recorder can't; nothing is left running."""
        self.recorder.start_recording()
        self.started_at = time.time()
        if self.config.auto_stop_minutes > 0:
            # In combined mode the system leg is the other side of the call.
            far = "system" if self.config.recording_mode == "combined" else None
            self.silence = SilenceDetector(self.started_at, far_leg=far)

    def start_monitors(self) -> None:
        """Start the meters and the live transcript. Neither can hurt the recording."""
        for start in (self._start_meters, self.start_live):
            try:
                start()
            except Exception:  # noqa: BLE001
                logger.exception("session: a monitor failed to start; recording continues")

    def stop(self) -> Stopped:
        """Stop and return the finished file. Slow: combined mode mixes with ffmpeg.

        Raises if no usable file came out; ``recorder.last_temp_files`` then
        lists what was kept.
        """
        self.stop_monitors()
        audio_path = self.recorder.stop_recording()
        preserved = getattr(self.recorder, "last_temp_files", [])
        if preserved:
            logger.warning(f"Preserved temp files for manual recovery: {preserved}")
        return Stopped(
            audio_path=audio_path,
            trim_after=self.trim_after,
            mic_silent=bool(getattr(self.recorder, "last_mic_silent", False)),
            system_silent=bool(getattr(self.recorder, "last_system_silent", False)),
        )

    def discard(self) -> None:
        """Stop and delete everything captured."""
        self.stop_monitors(discard=True)
        self.recorder.cancel_recording()

    def stop_monitors(self, discard: bool = False) -> None:
        if self._meters:
            logger.info(f"level-meter: final peaks {self._format_peaks()}")
        meters, self._meters = self._meters, []
        for meter in meters:
            try:
                meter.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"level-meter: error stopping: {exc}")
        live, self.live = self.live, None
        if live is not None:
            try:
                # Final turns keep flushing to the sidecar in the background.
                live.discard() if discard else live.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"live: error stopping: {exc}")

    @property
    def elapsed(self) -> int:
        return int(time.time() - self.started_at) if self.started_at else 0

    # -- level meters ----------------------------------------------------

    def _start_meters(self) -> None:
        self._last_peak_log = time.monotonic()
        mode = self.config.recording_mode
        legs = []
        if mode in ("mic", "combined"):
            legs.append(("mic", self.config.mic_device or None))
        if mode in ("system", "combined"):
            # The same monitor the recorder uses, so the meter shows exactly
            # what's being captured to disk.
            sink = self._sink()
            legs.append(("system", f"{sink}.monitor" if sink else None))
        for leg, device in legs:
            logger.info(f"level-meter[{leg}]: starting on device={device or 'default'}")
            meter = MicLevelMeter(on_level=lambda level, leg=leg: self.feed_level(leg, level), device=device)
            if not meter.is_available():
                logger.warning(f"level-meter[{leg}]: unavailable (no parec/pw-record); skipping")
                continue
            meter.start()
            self._meters.append(meter)

    def feed_level(self, leg: str, level: float) -> None:
        """One reading, on a meter's thread."""
        if self.silence is not None:
            self.silence.feed(leg, level, time.time())
        with self._peak_lock:
            self._peaks[leg] = max(self._peaks[leg], level)
        self._log_peaks()
        self._on_level(leg, level)

    def _format_peaks(self) -> str:
        return ", ".join(f"{leg}={peak * 100:.0f}%" for leg, peak in self._peaks.items())

    def _log_peaks(self) -> None:
        """Every few seconds, log the peaks so the log file can show whether
        audio was really flowing ("only my voice came through")."""
        now = time.monotonic()
        with self._peak_lock:
            if now - self._last_peak_log < PEAK_LOG_SECONDS:
                return
            self._last_peak_log = now
            summary = self._format_peaks()
            system_silent = self._peaks["system"] < 0.01
            self._peaks = {"mic": 0.0, "system": 0.0}
        logger.info(f"level-meter peaks (rolling 5s window): {summary}")
        if system_silent and not self._warned_silent_system and self.config.recording_mode != "mic":
            # Once per recording: silence is normal while only you are talking.
            self._warned_silent_system = True
            logger.warning(
                "level-meter: system audio peak < 1% in the last 5s — monitor capture may be silent. "
                "Check what's playing (this warning will not repeat for this recording)."
            )

    # -- live transcript -------------------------------------------------

    def _sink(self) -> Optional[str]:
        return self.recorder.resolved_system_sink or self.config.system_device or None

    def start_live(self) -> None:
        """Start the live transcript, if enabled. Never blocks recording."""
        if not self.config.live_transcription or self.live is not None:
            return
        mode = self.config.recording_mode
        mic = LiveLeg(speaker=None, device=self.config.mic_device or None)
        sink = self._sink()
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
            self._on_live_status("No system audio source to transcribe", "warning")
            return

        current = self.recorder.current_file
        sidecar = Path(current).with_suffix(".live.md") if current else None
        if self.config.live_engine == "assemblyai":
            backend = assemblyai_backend(self.config.assemblyai_api_key or os.getenv("ASSEMBLYAI_API_KEY") or "")
        else:
            backend = local_backend(self.config.live_local_model)
        self.live = LiveTranscriber(
            legs, backend, on_update=self.live_changed, on_status=self._on_live_status, sidecar=sidecar,
            on_speech=self.live_speech,
        )
        logger.info(
            f"live: starting engine={self.config.live_engine} model={self.config.live_local_model} "
            f"legs={[(leg.speaker, leg.device) for leg in legs]}, sidecar={sidecar}"
        )
        self.live.start()

    def live_changed(self) -> None:
        self._on_live_change()

    def live_speech(self, speaker: Optional[str]) -> None:
        """Recognised words mean someone is talking, whatever the meters say.
        Attributed to their leg, so the mic hearing the room after a call
        doesn't keep it going."""
        if self.silence is not None:
            leg = {"You": "mic", "Them": "system"}.get(speaker or "")
            self.silence.activity(time.time(), leg)

    # -- auto-stop -------------------------------------------------------

    def check_silence(self) -> Optional[Silence]:
        """None while there's sound. With ``stop`` set, call :meth:`stop` next;
        it then also returns where to trim the silent tail."""
        if self.silence is None or self.started_at is None:
            return None
        timeout = self.config.auto_stop_minutes * 60
        silent = self.silence.silent_for(time.time())
        if silent >= timeout:
            logger.info(f"auto-stop: no sound for {silent:.0f}s; stopping")
            self.trim_after = self.silence.last_activity - self.started_at + TRIM_PADDING
            return Silence(silent, 0, True)
        if silent >= timeout - warning_lead(timeout):
            return Silence(silent, math.ceil(timeout - silent), False)
        return None

    def keep_recording(self) -> None:
        """Reset the silence countdown (the user is still here)."""
        if self.silence is not None:
            self.silence.activity(time.time())

    # -- routing ---------------------------------------------------------

    def routing(self) -> Routing:
        """What's playing right now, and whether we're capturing it. Runs pactl."""
        target = self.recorder.resolved_system_sink
        result = Routing(target=target)
        names = _sink_index_to_name()
        for stream in list_active_sink_inputs(include_corked=False):
            sink = names.get(stream.sink, stream.sink)
            app = stream.application or stream.media_name or "?"
            if target and sink == target:
                result.captured.append(app)
                continue
            result.elsewhere.append((app, sink))
            if is_meeting_app(app) and app not in self._warned_apps:
                self._warned_apps.add(app)
                result.newly_missed.append((app, sink))
                logger.warning(f"misrouted-app alert: {app} is playing on {sink}, capturing {target}")
        logger.info(
            f"audio sources @ {self.elapsed}s: on_target={result.captured!r}, "
            f"elsewhere={result.elsewhere!r}, target_sink={target!r}"
        )
        return result
