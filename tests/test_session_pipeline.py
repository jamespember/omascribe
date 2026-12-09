"""The recording session and the processing pipeline both front ends share."""
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from omascribe import jobs, session as session_module
from omascribe.auto_stop import SilenceDetector
from omascribe.config import AppConfig
from omascribe.pipeline import Pipeline, recorded_at
from omascribe.session import RecordingSession
from omascribe.transcriber import TranscriptResult, TranscriptSegment


class FakeRecorder:
    resolved_system_sink = "speakers"
    last_temp_files = []
    last_mic_silent = False
    last_system_silent = True
    current_file = None

    def __init__(self):
        self.calls = []

    def start_recording(self):
        self.calls.append("start")

    def stop_recording(self):
        self.calls.append("stop")
        return "/tmp/x.wav"

    def cancel_recording(self):
        self.calls.append("cancel")


def test_session_stop_reports_silent_legs_and_no_trim_by_default():
    s = RecordingSession(AppConfig(), FakeRecorder())
    s.start()
    assert s.silence is None and s.check_silence() is None
    stopped = s.stop()
    assert (stopped.audio_path, stopped.trim_after, stopped.mic_silent, stopped.system_silent) == ("/tmp/x.wav", None, False, True)


def test_session_silence_warns_then_stops_with_a_trim_point():
    s = RecordingSession(AppConfig(auto_stop_minutes=5), FakeRecorder())
    s.start()
    now = time.time()
    s.started_at = now - 1000
    s.silence = SilenceDetector(now - 250)
    assert s.check_silence() is None  # no meter has reported yet
    s.silence.feed("mic", 0.01, now - 250)
    quiet = s.check_silence()
    assert not quiet.stop and 45 <= quiet.remaining <= 50
    s.keep_recording()
    assert s.check_silence() is None
    s.silence = SilenceDetector(now - 400)
    s.silence.feed("mic", 0.01, now - 400)
    assert s.check_silence().stop
    assert s.stop().trim_after == pytest.approx(610, abs=1)


@pytest.mark.parametrize("mode,far", [("combined", "system"), ("mic", None), ("system", None)])
def test_session_treats_the_system_leg_as_the_far_end_only_in_combined_mode(mode, far):
    s = RecordingSession(AppConfig(auto_stop_minutes=5, recording_mode=mode), FakeRecorder())
    s.start()
    assert s.silence.far_leg == far


def test_live_turns_from_the_mic_do_not_hold_a_finished_call_open():
    s = RecordingSession(AppConfig(auto_stop_minutes=5, recording_mode="combined"), FakeRecorder())
    s.start()
    now = time.time()
    s.started_at = now - 1000
    s.silence = SilenceDetector(now - 400, far_leg="system")
    s.silence.feed("mic", 0.01, now - 400)
    s.live_speech("Them")  # far end heard...
    s.silence.last_activity = now - 400  # ...400 s ago
    s.live_speech("You")
    assert s.check_silence().stop
    s.live_speech(None)  # a single-leg transcript always counts
    assert s.check_silence() is None


def test_session_warns_once_about_a_meeting_app_on_another_output(monkeypatch):
    streams = [SimpleNamespace(sink="1", application="Zoom", media_name=""),
               SimpleNamespace(sink="1", application="mpv", media_name=""),
               SimpleNamespace(sink="2", application="Firefox", media_name="")]
    monkeypatch.setattr(session_module, "list_active_sink_inputs", lambda **kw: streams)
    monkeypatch.setattr(session_module, "_sink_index_to_name", lambda: {"1": "headset", "2": "speakers"})
    s = RecordingSession(AppConfig(), FakeRecorder())
    first = s.routing()
    assert first.captured == ["Firefox"] and first.newly_missed == [("Zoom", "headset")]
    assert s.routing().newly_missed == []


def test_failing_monitors_do_not_stop_the_recording(monkeypatch):
    s = RecordingSession(AppConfig(), FakeRecorder())
    s.start()
    monkeypatch.setattr(s, "_start_meters", lambda: 1 / 0)
    s.start_monitors()
    assert s.recorder.calls == ["start"]


def test_recorded_at_only_trusts_our_own_names():
    assert recorded_at("/x/2026-12-01-090144.wav") == datetime(2026, 12, 1, 9, 1, 44)
    assert recorded_at("/x/zoom-2026-12-01-090144.wav") is None
    assert recorded_at("/x/2026-99-01-090144.wav") is None


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    p = Pipeline(AppConfig(ai_provider="none", notes_dir=str(tmp_path / "notes"),
                           transcripts_dir=str(tmp_path / "transcripts")))
    p.transcriber = SimpleNamespace(
        describe=lambda: "Fake", load_model=lambda: None,
        transcribe=lambda path: TranscriptResult(
            text="hello there", segments=[TranscriptSegment(start=0, end=2, text="hello there")], language="en", duration=2.0))
    return p


def test_pipeline_uses_the_latest_notes_and_the_start_time(pipeline, tmp_path):
    stages = []
    done = pipeline.process(str(tmp_path / "2026-11-30-090000.wav"), "Old", "old notes",
                            on_stage=stages.append, latest=lambda: ("New title", "newer notes"))
    text = open(done.note_path).read()
    assert "date: 2026-11-30" in text and 'time: "09:00"' in text
    assert 'title: "New title"' in text and "newer notes" in text and "old notes" not in text
    assert (done.title, done.user_notes) == ("New title", "newer notes")
    assert any(s.startswith("Transcribing") for s in stages)
    assert jobs.list_jobs() == []


def test_pipeline_failure_leaves_a_retryable_job(pipeline, tmp_path):
    pipeline.transcriber.transcribe = lambda path: 1 / 0
    with pytest.raises(ZeroDivisionError):
        pipeline.process(str(tmp_path / "a.wav"), "T", "n")
    [job] = jobs.list_jobs()
    assert job["state"] == jobs.FAILED and job["title"] == "T" and job["user_notes"] == "n"


def test_a_leg_that_speaks_briefly_is_not_silent(tmp_path):
    import wave
    from omascribe.recorder import _is_wav_effectively_silent

    def write(name, loud):
        with wave.open(str(tmp_path / name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            for second in range(40):
                w.writeframes((b"\x00\x20" if second in loud else b"\x00\x00") * 8000)
        return tmp_path / name

    assert not _is_wav_effectively_silent(write("a.wav", {26, 27}))
    assert _is_wav_effectively_silent(write("b.wav", set()))
