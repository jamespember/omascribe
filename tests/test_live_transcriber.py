"""Live transcript: AssemblyAI streaming protocol, turn bookkeeping, reconnects.

No network and no audio hardware: the websocket is a scripted fake and the
capture process is ``head -c N /dev/zero`` (N bytes of silent PCM).
"""
import json
import threading
import time

import pytest

from omascribe import live_transcriber as lt
from omascribe.config import AppConfig, validate_config
from omascribe.live_transcriber import (
    AssemblyAIStream, LiveLeg, LiveLine, LiveTranscriber, StreamError, assemblyai_backend, render_markdown,
)


def turn(order, text, end=False, start_ms=None):
    words = [{"start": start_ms, "end": start_ms + 100, "text": "w"}] if start_ms is not None else []
    return json.dumps({"type": "Turn", "turn_order": order, "transcript": text,
                       "end_of_turn": end, "turn_is_formatted": end, "words": words})


class FakeWS:
    """Replays ``script`` from recv(); answers Terminate with ``on_terminate`` then Termination."""

    def __init__(self, script=(), on_terminate=()):
        self.url = None
        self.headers = None
        self.binary = []
        self.text = []
        self._queue = list(script)
        self._on_terminate = list(on_terminate)
        self._cond = threading.Condition()
        self._closed = False

    def settimeout(self, _):
        pass

    def send_binary(self, data):
        self.binary.append(data)

    def send(self, data):
        self.text.append(json.loads(data))
        with self._cond:
            if json.loads(data).get("type") == "Terminate":
                self._queue += self._on_terminate + [json.dumps({"type": "Termination",
                                                                 "audio_duration_seconds": 1})]
            self._cond.notify_all()

    def recv(self):
        with self._cond:
            while not self._queue and not self._closed:
                self._cond.wait(0.05)
            if self._queue:
                return self._queue.pop(0)
            raise OSError("closed")

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()


def silence(seconds):
    """A capture command producing ``seconds`` of s16le mono 16 kHz silence."""
    return lambda device: ["head", "-c", str(int(seconds * lt.BYTES_PER_SECOND)), "/dev/zero"]


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --- protocol ---------------------------------------------------------------

def test_stream_connects_with_raw_key_and_pcm_params():
    ws = FakeWS()

    def connect(url, headers):
        ws.url, ws.headers = url, headers
        return ws

    stream = AssemblyAIStream("secret", lambda *a: None, connect=connect)
    stream.open()
    stream.finish(timeout=1)
    assert ws.url.startswith("wss://streaming.assemblyai.com/v3/ws?")
    assert "sample_rate=16000" in ws.url and "encoding=pcm_s16le" in ws.url
    assert "secret" not in ws.url  # never put the permanent key in a URL
    assert ws.headers == ["Authorization: secret"]
    assert ws.text == [{"type": "Terminate"}]


def test_turn_message_reports_start_in_seconds_and_finality():
    seen = []
    stream = AssemblyAIStream("k", lambda *a: seen.append(a))
    stream.handle_message(json.loads(turn(3, " hello there ", end=True, start_ms=1500)))
    stream.handle_message(json.loads(turn(4, "partial")))
    assert seen == [(3, "hello there", 1.5, True), (4, "partial", None, False)]


@pytest.mark.parametrize("code,text,fatal", [
    (1008, "Unauthorized Connection: Invalid API key", True),
    (1008, "Unauthorized Connection: Insufficient funds", True),
    (1008, "Unauthorized Connection: Too many concurrent sessions", False),
    (3005, "Session Cancelled: An error occurred", False),
])
def test_error_messages_classified(code, text, fatal):
    stream = AssemblyAIStream("k", lambda *a: None)
    stream.handle_message({"type": "Error", "error_code": code, "error": text})
    assert stream.error.fatal is fatal


def test_handshake_401_is_fatal():
    class Rejected(Exception):
        status_code = 401

    def connect(url, headers):
        raise Rejected("401 Unauthorized")

    with pytest.raises(StreamError) as info:
        AssemblyAIStream("bad", lambda *a: None, connect=connect).open()
    assert info.value.fatal


# --- turn bookkeeping ---------------------------------------------------------

def test_turns_are_upserted_and_only_finals_reach_the_sidecar(tmp_path):
    sidecar = tmp_path / "meeting.live.md"
    live = LiveTranscriber([LiveLeg("You", None), LiveLeg("Them", "sink.monitor")], assemblyai_backend("k"),
                           sidecar=sidecar)
    you = live.make_stream(0, 1, offset=0.0)
    them = live.make_stream(1, 1, offset=0.0)

    you.handle_message(json.loads(turn(0, "so the", start_ms=2000)))
    you.handle_message(json.loads(turn(0, "so the plan is")))  # no words: keeps its start
    them.handle_message(json.loads(turn(0, "Morning.", end=True, start_ms=500)))
    assert not sidecar.exists() or "so the" not in sidecar.read_text()

    you.handle_message(json.loads(turn(0, "So the plan is to ship.", end=True, start_ms=2000)))
    assert live.lines() == [
        LiveLine(0.5, "Them", "Morning.", True),
        LiveLine(2.0, "You", "So the plan is to ship.", True),
    ]
    assert sidecar.read_text() == "**[00:00] Them:** Morning.\n\n**[00:02] You:** So the plan is to ship.\n"


def test_recognised_words_report_their_speaker():
    heard = []
    live = LiveTranscriber([LiveLeg("You", None), LiveLeg("Them", "sink.monitor")], assemblyai_backend("k"),
                           on_speech=heard.append)
    live.make_stream(1, 1, offset=0.0).handle_message(json.loads(turn(0, "Morning.", start_ms=0)))
    live.make_stream(0, 1, offset=0.0).handle_message(json.loads(turn(0, "", end=True)))  # no words
    live.make_stream(0, 1, offset=0.0).handle_message(json.loads(turn(1, "Hi.", start_ms=0)))
    assert heard == ["Them", "You"]


def test_empty_turns_are_hidden():
    live = LiveTranscriber([LiveLeg(None, None)], assemblyai_backend("k"))
    stream = live.make_stream(0, 1, offset=0.0)
    stream.handle_message(json.loads(turn(0, "")))
    stream.handle_message(json.loads(turn(1, "hi", start_ms=0)))
    stream.handle_message(json.loads(turn(1, "", end=True)))  # ForceEndpoint with nothing pending
    assert live.lines() == []


def test_render_markdown_without_speakers():
    assert render_markdown([LiveLine(65, None, "Hello.", True)]) == "**[01:05]** Hello."


def test_discard_removes_sidecar_and_ignores_late_turns(tmp_path):
    sidecar = tmp_path / "m.live.md"
    live = LiveTranscriber([LiveLeg(None, None)], assemblyai_backend("k"), sidecar=sidecar)
    stream = live.make_stream(0, 1, offset=0.0)
    stream.handle_message(json.loads(turn(0, "kept?", end=True, start_ms=0)))
    assert sidecar.exists()
    live.discard()
    stream.handle_message(json.loads(turn(1, "late", end=True, start_ms=100)))
    assert not sidecar.exists()


# --- end to end with a fake capture ---------------------------------------------

def test_leg_streams_audio_in_100ms_frames_and_flushes_on_stop(tmp_path):
    ws = FakeWS(on_terminate=[turn(0, "Last words.", end=True, start_ms=0)])
    sidecar = tmp_path / "m.live.md"
    live = LiveTranscriber([LiveLeg(None, None)], assemblyai_backend("k", connect=lambda url, headers: ws),
                           sidecar=sidecar, capture_cmd=silence(1.0))
    live.start()
    assert wait_for(lambda: len(ws.binary) == 10)
    live.stop(wait=5)

    assert all(len(frame) == lt.CHUNK_BYTES for frame in ws.binary)
    assert ws.text == [{"type": "Terminate"}]
    assert sidecar.read_text() == "**[00:00]** Last words.\n"


def test_reconnect_offsets_timestamps_by_audio_already_read(monkeypatch):
    monkeypatch.setattr(lt._LegWorker, "RETRY_DELAYS", (0,))
    ws = FakeWS(on_terminate=[turn(0, "After the blip.", end=True, start_ms=1000)])
    attempts = []

    def connect(url, headers):
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("network down")
        return ws

    statuses = []
    live = LiveTranscriber([LiveLeg(None, None)], assemblyai_backend("k", connect=connect),
                           capture_cmd=silence(1.0), on_status=lambda m, s: statuses.append((m, s)))
    live.start()
    assert wait_for(lambda: len(ws.binary) == 9)  # 10 chunks read, the first while disconnected
    live.stop(wait=5)

    assert len(attempts) == 2
    # The first 100 ms chunk was read while disconnected, so the second
    # connection's clock starts 0.1 s into the recording.
    assert live.lines() == [LiveLine(1.1, None, "After the blip.", True)]
    assert ("Live transcript disconnected; retrying", "warning") in statuses
    assert ("Live transcript reconnected", "information") in statuses


def test_fatal_error_stops_retrying_and_reports_once(monkeypatch):
    monkeypatch.setattr(lt._LegWorker, "RETRY_DELAYS", (0,))
    attempts = []

    class Rejected(Exception):
        status_code = 401

    def connect(url, headers):
        attempts.append(url)
        raise Rejected("401")

    statuses = []
    live = LiveTranscriber([LiveLeg(None, None)], assemblyai_backend("k", connect=connect),
                           capture_cmd=silence(1.0), on_status=lambda m, s: statuses.append(s))
    live.start()
    live._workers[0].thread.join(5)  # the leg gives up on its own
    assert not live._workers[0].thread.is_alive()
    live.stop()
    assert len(attempts) == 1
    assert statuses == ["error"]


def test_missing_key_is_fatal_without_connecting():
    statuses = []
    live = LiveTranscriber([LiveLeg(None, None)],
                           assemblyai_backend("", connect=lambda *a: pytest.fail("must not connect")),
                           on_status=lambda m, s: statuses.append(m), capture_cmd=silence(1.0))
    live.start()
    live._workers[0].thread.join(5)
    live.stop()
    assert statuses == ["Live transcript needs an AssemblyAI API key"]


# --- config ------------------------------------------------------------------

def test_live_transcription_defaults_off_and_must_be_bool():
    assert AppConfig().live_transcription is False
    assert AppConfig().live_engine == "local" and AppConfig().live_local_model == "small"
    assert not validate_config(AppConfig(ai_provider="none", live_engine="whisper"))[0]
    assert not validate_config(AppConfig(ai_provider="none", live_local_model="huge"))[0]
    ok, _ = validate_config(AppConfig(ai_provider="none", live_transcription=True))
    assert ok
    ok, error = validate_config(AppConfig(ai_provider="none", live_transcription="yes"))
    assert not ok and "live_transcription" in error


# --- local engine ---------------------------------------------------------------

class FakeResult:
    def __init__(self, text, start_time):
        self.text = text
        # Like sherpa: the segment starts 0.05 s before its first token.
        self.start_time = start_time - 0.05
        self.timestamps = [0.05] if text else []


class FakeRecognizer:
    """Hears one word per non-silent chunk; a silent chunk ends the turn."""

    def __init__(self):
        self.streams = []

    def create_stream(self):
        stream = type("S", (), {"words": [], "pending": [], "endpoint": False, "start": 0.0, "fed": 0.0,
                                "finished": False})()
        stream.accept_waveform = lambda rate, samples, s=stream: self._accept(s, rate, samples)
        stream.input_finished = lambda s=stream: setattr(s, "finished", True)
        self.streams.append(stream)
        return stream

    def _accept(self, s, rate, samples):
        assert rate == 16000 and all(-1.0 <= x < 1.0 for x in samples)
        s.pending.append(any(samples))
        s.fed += len(samples) / rate

    def is_ready(self, s):
        return bool(s.pending)

    def decode_stream(self, s):
        if s.pending.pop(0):
            if not s.words:
                s.start = s.fed - 0.1
            s.words.append(f"w{len(s.words)}")
        elif s.words:
            s.endpoint = True

    def get_result_all(self, s):
        return FakeResult(" ".join(s.words), s.start)

    def is_endpoint(self, s):
        return s.endpoint

    def reset(self, s):
        s.words, s.endpoint = [], False


def test_local_stream_reports_growing_turn_then_final():
    rec, seen = FakeRecognizer(), []
    stream = lt.LocalStream(lambda: (rec, threading.Lock()), lambda *a: seen.append(a))
    stream.open()
    loud = b"\x00\x40" * 1600  # 100 ms at half scale
    quiet = b"\x00\x00" * 1600
    for chunk in (quiet, loud, loud, quiet, quiet, loud):
        stream.send_audio(chunk)
    stream.finish()
    assert seen == [
        (0, "W0", pytest.approx(0.1), False),
        (0, "W0 w1", pytest.approx(0.1), False),
        (0, "W0 w1", pytest.approx(0.1), True),   # silence ends the turn
        (1, "W0", pytest.approx(0.5), False),
        (1, "W0", pytest.approx(0.5), True),      # finish flushes the open turn
    ]
    assert stream.closed


def test_local_backend_reports_download_then_runs(tmp_path, monkeypatch):
    """While the model downloads the leg keeps retrying with the download notice."""
    monkeypatch.setattr(lt._LegWorker, "RETRY_DELAYS", (0,))
    rec = FakeRecognizer()
    calls = []

    def load():
        calls.append(1)
        if len(calls) < 3:
            raise StreamError("not yet", notice="Downloading the live transcript model (~100 MB, first use only)…")
        return rec, threading.Lock()

    statuses = []
    live = LiveTranscriber([LiveLeg(None, None)], lambda on_turn: lt.LocalStream(load, on_turn),
                           capture_cmd=silence(1.0), on_status=lambda m, s: statuses.append((m, s)))
    live.start()
    assert wait_for(lambda: rec.streams and rec.streams[0].finished)
    live.stop(wait=5)
    assert statuses[0] == ("Downloading the live transcript model (~100 MB, first use only)…", "warning")
    assert ("Live transcript is running", "information") in statuses


def make_archive(tmp_path, name, extra=()):
    """A model tarball like the release's, plus test_wavs and anything in ``extra``."""
    import tarfile
    src = tmp_path / "src"
    (src / name / "test_wavs").mkdir(parents=True)
    for f in lt.MODEL_FILES:
        (src / name / f).write_text(f"contents of {f}")
    (src / name / "test_wavs" / "0.wav").write_text("wav")
    archive = tmp_path / f"{name}.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(src / name, arcname=name)
        for arcname, path in extra:
            tar.add(path, arcname=arcname)
    return archive


def test_download_model_extracts_only_model_files(tmp_path):
    model = lt.LOCAL_MODELS["small"]
    evil = tmp_path / "evil.onnx"
    evil.write_text("nope")
    archive = make_archive(tmp_path, model.name, extra=[(f"../encoder.int8.onnx", evil),
                                                        (f"other/{model.name}/tokens.txt", evil)])
    root = tmp_path / "models"
    path = lt.download_model(model, root, url=archive.as_uri())
    assert sorted(p.name for p in path.iterdir()) == sorted(lt.MODEL_FILES)
    assert (path / "encoder.int8.onnx").read_text() == "contents of encoder.int8.onnx"
    assert (path / "tokens.txt").read_text() == "contents of tokens.txt"
    assert sorted(p.name for p in root.iterdir()) == [model.name]  # no .part leftovers
    assert lt.model_installed(model, root)


def test_download_model_rejects_incomplete_archive(tmp_path):
    import tarfile
    model = lt.LOCAL_MODELS["small"]
    (tmp_path / "src" / model.name).mkdir(parents=True)
    (tmp_path / "src" / model.name / "tokens.txt").write_text("t")
    archive = tmp_path / "bad.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(tmp_path / "src" / model.name, arcname=model.name)
    root = tmp_path / "models"
    with pytest.raises(RuntimeError, match="missing"):
        lt.download_model(model, root, url=archive.as_uri())
    assert not lt.model_installed(model, root)
    assert list(root.iterdir()) == []


def test_load_recognizer_starts_download_and_asks_to_retry(tmp_path, monkeypatch):
    started = threading.Event()
    monkeypatch.setattr(lt, "download_model", lambda model, root: started.set())
    with pytest.raises(StreamError) as info:
        lt.load_recognizer(lt.LOCAL_MODELS["large"], tmp_path)
    assert not info.value.fatal
    assert "440 MB" in info.value.notice
    assert started.wait(2)


def test_auto_stop_minutes_validation():
    assert AppConfig().auto_stop_minutes == 0
    assert validate_config(AppConfig(ai_provider="none", auto_stop_minutes=5))[0]
    for bad in (-1, 2.5, True, "5"):
        assert not validate_config(AppConfig(ai_provider="none", auto_stop_minutes=bad))[0]
