"""Stop a recording by itself once the meeting has gone quiet.

Design notes
------------
- The signal is the level meters the recording view already runs (one per
  leg, a peak every ~100 ms), so this costs no extra capture and works with
  live transcription on or off.
- Sound is judged per leg against that leg's own noise floor, not a fixed
  level. Logged meters on a real setup put a quiet room's mic at 1-4% peak,
  the same range as soft speech, while a silent system leg reads exactly 0.
  The floor follows the quietest level instantly and creeps up slowly, so a
  pause between words pulls it back down and a fan or hum is absorbed.
- One loud chunk (a click, a bumped desk) is not activity: a leg needs
  several chunks above its threshold within a second.
- On a call (combined mode) the far end is the system leg. Once it has had
  sound, only it keeps the recording alive: after the call ends the mic keeps
  hearing the room (typing, someone nearby), which on a real recording held
  a 5-minute auto-stop open for half an hour. A recording where the far end
  never spoke (an in-person meeting) still goes by the mic.
- Failure is biased toward recording on. A noisy room, a dead meter, or no
  meter at all means "not silent", never a false stop.
- After an automatic stop the trailing silence is cut from the WAV: it is
  minutes of nothing to upload or transcribe, and Whisper tends to invent
  text ("Thanks for watching!") in long silence.
"""

from __future__ import annotations

import os
import threading
import wave
from collections import deque
from pathlib import Path
from typing import Optional

from .logger import get_logger

logger = get_logger(__name__)

# Sound must be this many times the leg's noise floor (~10 dB)...
FLOOR_MARGIN = 3.0
# ...and above this absolute peak, so a digitally silent leg (floor 0) isn't
# triggered by dither.
MIN_LEVEL = 0.008
# How many loud chunks within ACTIVITY_WINDOW count as activity.
ACTIVITY_CHUNKS = 3
ACTIVITY_WINDOW = 1.0
# How fast the floor rises toward the current level, per chunk (~100 ms).
# 1/1200 is a time constant of about two minutes.
FLOOR_RISE = 1 / 1200
# Audio kept after the last activity when trimming an auto-stopped recording.
TRIM_PADDING = 10.0


class _Leg:
    def __init__(self) -> None:
        self.floor: Optional[float] = None
        self.loud: deque[float] = deque()

    def feed(self, level: float, now: float) -> bool:
        """Record one level; True when the leg shows activity."""
        if self.floor is None or level < self.floor:
            self.floor = level
        else:
            self.floor += (level - self.floor) * FLOOR_RISE
        if level >= max(MIN_LEVEL, self.floor * FLOOR_MARGIN):
            self.loud.append(now)
        while self.loud and now - self.loud[0] > ACTIVITY_WINDOW:
            self.loud.popleft()
        return len(self.loud) >= ACTIVITY_CHUNKS


class SilenceDetector:
    """Tracks when any leg last had sound. Thread-safe: meters feed it from
    their own threads, the UI reads it on its timer."""

    def __init__(self, now: float, far_leg: Optional[str] = None):
        self._lock = threading.Lock()
        self._legs: dict[str, _Leg] = {}
        self.started = now
        self.last_activity = now
        # The leg carrying the other side of a call; None when there's no call.
        self.far_leg = far_leg
        self.far_heard = False

    def feed(self, leg: str, level: float, now: float) -> None:
        with self._lock:
            state = self._legs.setdefault(leg, _Leg())
            if state.feed(level, now):
                self._active(leg, now)

    def activity(self, now: float, leg: Optional[str] = None) -> None:
        """Something else showed the meeting is alive: a key or click
        (``leg`` None, always counts) or a live transcript turn from ``leg``."""
        with self._lock:
            self._active(leg, now)

    def _active(self, leg: Optional[str], now: float) -> None:
        """Called with the lock held."""
        if leg is not None and self.far_leg is not None:
            if leg == self.far_leg:
                if not self.far_heard:
                    logger.info(f"auto-stop: far end ({leg}) heard; from now on only it counts as sound")
                self.far_heard = True
            elif self.far_heard:
                return  # the room after the call, not the meeting
        self.last_activity = max(self.last_activity, now)

    def silent_for(self, now: float) -> float:
        """Seconds since the last activity; 0 until any meter has reported."""
        with self._lock:
            if not self._legs:
                return 0.0
            return max(0.0, now - self.last_activity)


def warning_lead(timeout: float) -> float:
    """How long before stopping to warn: a minute, or half of a short timeout."""
    return min(60.0, timeout / 2)


def trim_wav(path: Path, keep_seconds: float) -> bool:
    """Cut ``path`` to its first ``keep_seconds``, in place. True if it was cut.

    Writes a sibling file and swaps it in, so a failure (or a crash) leaves
    the original untouched.
    """
    path = Path(path)
    tmp = path.with_name(f"{path.stem}.trimming{path.suffix}")
    try:
        with wave.open(str(path), "rb") as src:
            params = src.getparams()
            keep = int(max(0.0, keep_seconds) * params.framerate)
            if keep >= params.nframes:
                return False
            with wave.open(str(tmp), "wb") as dst:
                dst.setparams(params)
                remaining = keep
                while remaining > 0:
                    frames = src.readframes(min(remaining, params.framerate * 10))
                    if not frames:
                        break
                    dst.writeframes(frames)
                    remaining -= len(frames) // (params.sampwidth * params.nchannels)
        os.replace(tmp, path)
        logger.info(
            f"auto-stop: trimmed {path.name} from {params.nframes / params.framerate:.0f}s "
            f"to {keep / params.framerate:.0f}s"
        )
        return True
    except (OSError, wave.Error, EOFError) as exc:
        logger.warning(f"auto-stop: could not trim {path.name}, keeping it whole: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
