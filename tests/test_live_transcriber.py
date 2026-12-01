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
    AssemblyAIStream, LiveLeg, LiveLine, LiveTranscriber, StreamError, render_markdown,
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
    live = LiveTranscriber("k", [LiveLeg("You", None), LiveLeg("Them", "sink.monitor")], sidecar=sidecar)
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


def test_empty_turns_are_hidden():
    live = LiveTranscriber("k", [LiveLeg(None, None)])
    stream = live.make_stream(0, 1, offset=0.0)
    stream.handle_message(json.loads(turn(0, "")))
    stream.handle_message(json.loads(turn(1, "hi", start_ms=0)))
    stream.handle_message(json.loads(turn(1, "", end=True)))  # ForceEndpoint with nothing pending
    assert live.lines() == []


def test_render_markdown_without_speakers():
    assert render_markdown([LiveLine(65, None, "Hello.", True)]) == "**[01:05]** Hello."


def test_discard_removes_sidecar_and_ignores_late_turns(tmp_path):
    sidecar = tmp_path / "m.live.md"
    live = LiveTranscriber("k", [LiveLeg(None, None)], sidecar=sidecar)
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
    live = LiveTranscriber("k", [LiveLeg(None, None)], sidecar=sidecar,
                           connect=lambda url, headers: ws, capture_cmd=silence(1.0))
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
    live = LiveTranscriber("k", [LiveLeg(None, None)], connect=connect, capture_cmd=silence(1.0),
                           on_status=lambda m, s: statuses.append((m, s)))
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
    live = LiveTranscriber("k", [LiveLeg(None, None)], connect=connect, capture_cmd=silence(1.0),
                           on_status=lambda m, s: statuses.append(s))
    live.start()
    live._workers[0].thread.join(5)  # the leg gives up on its own
    assert not live._workers[0].thread.is_alive()
    live.stop()
    assert len(attempts) == 1
    assert statuses == ["error"]


def test_missing_key_reports_without_starting():
    statuses = []
    live = LiveTranscriber("", [LiveLeg(None, None)], on_status=lambda m, s: statuses.append(m),
                           capture_cmd=lambda d: pytest.fail("capture must not start"))
    live.start()
    live.stop()
    assert statuses == ["Live transcript needs an AssemblyAI API key"]


# --- config ------------------------------------------------------------------

def test_live_transcription_defaults_off_and_must_be_bool():
    assert AppConfig().live_transcription is False
    ok, _ = validate_config(AppConfig(ai_provider="none", live_transcription=True))
    assert ok
    ok, error = validate_config(AppConfig(ai_provider="none", live_transcription="yes"))
    assert not ok and "live_transcription" in error
