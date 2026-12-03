"""Recording and processing as the desktop window drives them (no GTK, no audio)."""
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from omascribe import jobs
from omascribe.auto_stop import SilenceDetector
from omascribe.config import AppConfig
from omascribe.desktop import read_status
from omascribe.gui.controller import Controller
from omascribe.gui.library import Library
from omascribe.note_maker import NoteMaker
from omascribe.pipeline import Pipeline
from omascribe.transcriber import TranscriptResult, TranscriptSegment


class Recorder:
    resolved_system_sink = None
    last_temp_files = []
    last_mic_silent = last_system_silent = False
    current_file = None
    count = 0

    def __init__(self, folder):
        self.folder, self.healthy, self.fail = folder, True, None

    def start_recording(self):
        Recorder.count += 1
        self.path = self.folder / f"2026-11-30-0900{Recorder.count % 60:02d}.wav"
        self.path.write_bytes(b"audio")

    def is_healthy(self):
        return self.healthy

    def stop_recording(self):
        if self.fail:
            raise RuntimeError(self.fail)
        return str(self.path)

    def cancel_recording(self):
        self.path.unlink()


class World:
    def __init__(self, tmp_path):
        self.config = AppConfig(ai_provider="none", notes_dir=str(tmp_path / "notes"),
                                transcripts_dir=str(tmp_path / "transcripts"), recordings_dir=str(tmp_path))
        self.library = Library(tmp_path / "notes", tmp_path / "transcripts", tmp_path / "data" / "drafts")
        self.events, self.recorders = [], []
        self.gate = threading.Event()  # transcription waits for this
        self.gate.set()
        self.error = None
        self.folder = tmp_path
        self.c = Controller(self.library, self.events.append, lambda: self.config, self.recorder, self.pipeline)

    def recorder(self, _config):
        self.recorders.append(Recorder(self.folder))
        return self.recorders[-1]

    def pipeline(self, config):
        p = Pipeline(config)

        def transcribe(_path):
            assert self.gate.wait(5)
            if self.error:
                raise RuntimeError(self.error)
            return TranscriptResult(text="hi all", segments=[TranscriptSegment(0, 2, "hi all")], language="en", duration=2.0)

        p.transcriber = SimpleNamespace(describe=lambda: "Fake", load_model=lambda: None, transcribe=transcribe)
        return p

    def wait(self, condition):
        end = time.time() + 5
        while not condition():
            assert time.time() < end, self.events
            time.sleep(0.01)

    def idle(self):
        self.wait(lambda: not self.c.is_processing and {"type": "idle"} in self.events)

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr("omascribe.session.RecordingSession._start_meters", lambda self: None)
    return World(tmp_path)


def test_a_recorded_draft_becomes_a_meeting_with_everything_typed(world):
    draft = world.library.save_draft(None, "Standup", "before")["id"]
    world.c.start(draft)
    assert world.c.recording()["id"] == draft and read_status()["state"] == "recording"
    assert world.c.items()[0]["recording"]
    world.library.save_draft(draft, "Standup", "before, during")
    world.gate.clear()
    world.c.stop()
    assert world.c.recording() is None and read_status()["state"] == "processing"
    world.wait(lambda: (world.c.items()[0]["job"] or {}).get("stage", "").startswith("Transcribing"))
    world.library.save_draft(draft, "Standup", "before, during, after")
    world.gate.set()
    world.idle()

    [item] = world.c.items()
    assert (item["kind"], item["title"], item["when"][:10]) == ("meeting", "Standup", "2026-11-30")
    assert world.c.note("meeting", item["id"])["mine"] == "before, during, after"
    assert world.of("finished") == [{"type": "finished", "draft": draft, "meeting": item["id"]}]
    assert jobs.list_jobs() == [] and read_status() is None


def test_the_next_meeting_can_be_recorded_while_one_is_processing(world):
    first, second = (world.library.save_draft(None, t, "")["id"] for t in ("One", "Two"))
    world.gate.clear()
    world.c.start(first)
    world.c.stop()
    world.c.start(second)
    with pytest.raises(RuntimeError, match="Another note"):
        world.c.start(world.library.save_draft(None, "Three", "")["id"])
    world.c.stop()
    assert any(i["job"] and i["job"]["stage"].startswith("Waiting") for i in world.c.items())
    world.gate.set()
    world.wait(lambda: len(world.of("finished")) == 2)
    world.idle()
    assert {i["title"] for i in world.c.items() if i["kind"] == "meeting"} == {"One", "Two"}


def test_failed_processing_can_be_retried_and_keeps_the_note(world):
    draft = world.library.save_draft(None, "T", "words")["id"]
    world.error = "no model"
    world.c.start(draft)
    world.c.stop()
    world.idle()
    note = world.c.note("draft", draft)
    assert note["job"]["state"] == "failed" and note["job"]["error"] == "no model" and note["mine"] == "words"
    assert any("no model" in e["message"] for e in world.of("notice"))

    world.error = None
    world.c.retry("draft", draft)
    world.wait(lambda: world.of("finished"))
    world.idle()
    [item] = world.c.items()
    assert item["kind"] == "meeting"


def test_discard_deletes_the_audio_and_keeps_the_note(world):
    draft = world.library.save_draft(None, "T", "words")["id"]
    world.c.start(draft)
    world.c.discard()
    assert not world.recorders[0].path.exists()
    note = world.c.note("draft", draft)
    assert note["mine"] == "words" and note["audio"] == "" and world.c.recording() is None


def test_a_recorder_that_cannot_finish_is_reported(world):
    draft = world.library.save_draft(None, "T", "")["id"]
    world.c.start(draft)
    world.recorders[0].fail = "mix failed"
    world.recorders[0].last_temp_files = [Path("/rec/temp-mic.wav")]
    world.c.stop()
    assert world.c.recording() is None and not world.c.is_processing
    assert "mix failed" in world.of("notice")[0]["message"] and "/rec" in world.of("notice")[0]["message"]


def test_a_dead_capture_process_saves_what_there_is(world):
    draft = world.library.save_draft(None, "T", "")["id"]
    world.c.start(draft)
    world.recorders[0].healthy = False
    world.c.tick()
    world.c.tick()
    world.wait(lambda: world.of("finished"))
    world.idle()


def test_silence_warns_then_stops(world):
    world.config.auto_stop_minutes = 5
    draft = world.library.save_draft(None, "T", "")["id"]
    world.c.start(draft)
    session, now = world.c._session, time.time()
    session.silence = SilenceDetector(now - 260)
    session.silence.feed("mic", 0.01, now - 260)
    world.c.tick()
    assert 35 <= world.c.recording()["silence"]["remaining"] <= 40
    world.c.keep_recording()
    world.c.tick()
    assert world.c.recording()["silence"] is None
    session.silence = SilenceDetector(now - 400)
    session.silence.feed("mic", 0.01, now - 400)
    world.c.tick()
    world.wait(lambda: world.of("finished"))
    world.idle()


def test_live_lines_are_sent_from_the_first_change(world):
    draft = world.library.save_draft(None, "T", "")["id"]
    world.c.start(draft)
    lines = [SimpleNamespace(start=1, speaker="You", text="Hi", final=True),
             SimpleNamespace(start=3, speaker="Them", text="Hel", final=False)]
    world.c._session.live = SimpleNamespace(lines=lambda: list(lines), discard=lambda: None)
    world.c._on_live_change()
    world.c.tick()
    lines[1] = SimpleNamespace(start=3, speaker="Them", text="Hello", final=True)
    world.c._on_live_change()
    world.c.tick()
    world.c.tick()
    sent = world.of("live")
    assert [(e["from"], [line["text"] for line in e["lines"]]) for e in sent] == [(0, ["Hi", "Hel"]), (1, ["Hello"])]
    world.c.discard()


def test_recordings_left_by_the_terminal_app_are_listed_and_retried(world):
    audio = world.folder / "old.wav"
    audio.write_bytes(b"x")
    job = jobs.create_job(str(audio), "From TUI", "typed there")
    jobs.fail_job(job, "oops")
    [item] = world.c.items()
    assert (item["kind"], item["title"], item["job"]["state"]) == ("job", "From TUI", "failed")
    assert world.c.items("nothing") == []
    world.c.retry("job", item["id"])
    world.wait(lambda: world.of("finished"))
    world.idle()
    [item] = world.c.items()
    assert item["title"] == "From TUI" and world.c.note("meeting", item["id"])["mine"] == "typed there"


def test_search_does_not_turn_a_hidden_draft_into_a_bare_job(world):
    draft = world.library.save_draft(None, "Alpha", "")["id"]
    world.error = "x"
    world.c.start(draft)
    world.c.stop()
    world.idle()
    assert world.c.items("2026") == [] or all(i["kind"] != "job" for i in world.c.items("2026"))


def test_shutdown_while_recording_keeps_the_audio_for_a_retry(world):
    draft = world.library.save_draft(None, "T", "")["id"]
    world.gate.clear()
    world.c.start(draft)
    world.c.shutdown()
    note = world.c.note("draft", draft)
    assert Path(note["audio"]).exists() and note["job"]["state"] == "running"  # "interrupted" once we're gone
    world.gate.set()
    world.idle()


def test_will_not_record_while_the_terminal_app_is(world, monkeypatch):
    monkeypatch.setattr("omascribe.gui.controller.read_status", lambda: {"state": "recording", "pid": 1})
    with pytest.raises(RuntimeError, match="another window"):
        world.c.start(world.library.save_draft(None, "T", "")["id"])
    assert world.recorders == []
