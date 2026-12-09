"""Live transcript shown while a meeting is being recorded.

Design notes
------------
- This is a *preview*. The recorder is untouched: we run our own capture
  process per leg (PipeWire/Pulse allow several readers on one source, the
  same trick ``level_meter.py`` uses), so a broken network or a bad key can
  never cost the recording. The transcript made after stopping stays the
  authoritative one.
- Each leg is transcribed separately. In combined mode the mic leg is "You"
  and the system leg is "Them": speaker attribution for free, without
  real-time diarisation.
- Two engines, behind the same small stream interface (``open`` /
  ``send_audio`` / ``finish``, reporting ``on_turn``):
  - ``local``: sherpa-onnx with an NVIDIA streaming model, on the CPU. Free,
    offline, private. The model downloads once into the data dir.
  - ``assemblyai``: AssemblyAI's streaming API (v3 websocket).
  Either way a turn's text is re-reported as it grows; later reports for the
  same turn supersede earlier ones, so turns are upserted, never appended. A
  turn is final at its end-of-turn.
- If a stream fails (network blip, the 3-hour session limit, a model still
  downloading) the leg keeps draining its capture and reopens with backoff.
  Timestamps from a reopened stream are offset by how much audio the leg had
  read, so the transcript stays on the recording's clock. Errors retrying
  can't fix (bad key, missing package) stop the retries.
- Final turns are mirrored to a sidecar Markdown file next to the recording,
  so a crash mid-meeting still leaves the text behind.
"""

from __future__ import annotations

import array
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

from .logger import get_logger
from .transcriber import format_timestamp

logger = get_logger(__name__)


RATE = 16000
BYTES_PER_SECOND = RATE * 2  # s16le mono
# AssemblyAI accepts 20-1000 ms per frame and recommends 50-100 ms.
CHUNK_BYTES = BYTES_PER_SECOND // 10  # 100 ms


@dataclass
class LiveLine:
    """One turn of the live transcript, as the UI should show it."""
    start: float  # seconds since the leg started
    speaker: Optional[str]
    text: str
    final: bool


@dataclass
class LiveLeg:
    """One audio source to transcribe: a label and a Pulse source name."""
    speaker: Optional[str]
    device: Optional[str]  # None = default source


class StreamError(RuntimeError):
    """A stream could not run. ``fatal`` means retrying won't help.

    ``notice`` is what to tell the user while retrying, when the default
    "disconnected" message would be misleading (e.g. a model downloading).
    """

    def __init__(self, message: str, fatal: bool = False, notice: Optional[str] = None):
        super().__init__(message)
        self.fatal = fatal
        self.notice = notice


OnTurn = Callable[[int, str, Optional[float], bool], None]


def capture_cmd(device: Optional[str]) -> Optional[list[str]]:
    """Raw 16 kHz mono s16le on stdout, preferring parec (see recorder.py on monitor levels)."""
    if shutil.which("parec"):
        cmd = ["parec", f"--rate={RATE}", "--channels=1", "--format=s16le", "--raw", "--latency-msec=50"]
        if device:
            cmd.append(f"--device={device}")
        return cmd
    if shutil.which("pw-record"):
        cmd = ["pw-record", f"--rate={RATE}", "--channels=1", "--format=s16", "--latency=50ms"]
        if device:
            cmd.append(f"--target={device}")
        cmd.append("-")
        return cmd
    return None


def _default_connect(url: str, headers: list[str]):
    try:
        import websocket  # noqa: WPS433 (websocket-client)
    except ImportError:
        raise StreamError("websocket-client is not installed. Run: pip install -e '.[assemblyai]'", fatal=True)
    return websocket.create_connection(url, header=headers, timeout=10)


class AssemblyAIStream:
    """One websocket session to AssemblyAI's streaming API.

    ``on_turn(turn_order, text, start_seconds, final)`` fires from the
    receiver thread. ``start_seconds`` is relative to this connection's
    first audio byte, or None when the message carries no words.
    """

    URL = "wss://streaming.assemblyai.com/v3/ws"
    retry_notice = "Live transcript disconnected; retrying"
    recovered_notice = "Live transcript reconnected"
    SPEECH_MODEL = "universal-3-6-pro"
    # Retrying these will not help: the key or account needs fixing.
    FATAL_1008 = ("invalid api key", "missing authorization", "insufficient funds", "disabled", "no metronome")

    def __init__(self, api_key: str, on_turn: OnTurn,
                 connect: Callable = _default_connect):
        self.api_key = api_key
        self.on_turn = on_turn
        self._connect = connect
        self._ws = None
        self._reader: Optional[threading.Thread] = None
        self._terminated = threading.Event()
        self._send_lock = threading.Lock()
        self.error: Optional[StreamError] = None
        self.closed = False

    def open(self) -> None:
        if not self.api_key:
            raise StreamError("Live transcript needs an AssemblyAI API key", fatal=True)
        params = urlencode({"sample_rate": RATE, "encoding": "pcm_s16le", "speech_model": self.SPEECH_MODEL})
        try:
            # The key goes in verbatim: AssemblyAI rejects a "Bearer " prefix.
            self._ws = self._connect(f"{self.URL}?{params}", [f"Authorization: {self.api_key}"])
        except StreamError:
            raise
        except Exception as exc:  # noqa: BLE001 - socket, TLS, handshake errors
            status = getattr(exc, "status_code", None)
            raise StreamError(f"could not connect to AssemblyAI streaming: {exc}",
                              fatal=status in (401, 403)) from exc
        self._ws.settimeout(None)
        self._reader = threading.Thread(target=self._read_loop, name="live-transcript-reader", daemon=True)
        self._reader.start()

    def send_audio(self, chunk: bytes) -> None:
        if self.closed or self._ws is None:
            raise StreamError("stream is closed")
        try:
            with self._send_lock:
                self._ws.send_binary(chunk)
        except Exception as exc:  # noqa: BLE001
            self.closed = True
            raise StreamError(f"send failed: {exc}") from exc

    def finish(self, timeout: float = 5.0) -> None:
        """Ask the server to flush the last turn, wait for Termination, then close."""
        if self._ws is None:
            return
        if not self.closed:
            try:
                with self._send_lock:
                    self._ws.send(json.dumps({"type": "Terminate"}))
                self._terminated.wait(timeout)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"live: terminate failed: {exc}")
        self.close()

    def close(self) -> None:
        self.closed = True
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:  # noqa: BLE001
            pass

    def _read_loop(self) -> None:
        try:
            while True:
                raw = self._ws.recv()
                if not raw:
                    break
                if isinstance(raw, bytes):
                    continue
                self.handle_message(json.loads(raw))
                if self._terminated.is_set():
                    break
        except Exception as exc:  # noqa: BLE001 - closed socket ends the loop
            if not self.closed:
                logger.info(f"live: connection lost: {exc}")
        finally:
            self.closed = True
            self._terminated.set()

    def handle_message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "Turn":
            words = msg.get("words") or []
            start = words[0]["start"] / 1000 if words and "start" in words[0] else None
            self.on_turn(int(msg.get("turn_order", 0)), (msg.get("transcript") or "").strip(),
                         start, bool(msg.get("end_of_turn")))
        elif kind == "Begin":
            model = (msg.get("configuration") or {}).get("model")
            logger.info(f"live: session {msg.get('id')} started (model={model or '?'})")
        elif kind == "Termination":
            logger.info(f"live: session ended after {msg.get('audio_duration_seconds')}s of audio")
            self._terminated.set()
        elif kind == "Error":
            code, text = msg.get("error_code"), msg.get("error") or "unknown error"
            fatal = code == 1008 and any(n in text.lower() for n in self.FATAL_1008)
            self.error = StreamError(f"AssemblyAI streaming error {code}: {text}", fatal=fatal)
            logger.warning(str(self.error))


# --- local engine (sherpa-onnx) ----------------------------------------------


@dataclass(frozen=True)
class LocalModel:
    """A sherpa-onnx streaming transducer from the project's asr-models release."""
    key: str
    name: str  # release asset / directory name
    label: str
    size_mb: int  # download size
    threads: int


# Measured on the bundled test WAVs, streaming 100 ms chunks: both were
# near word-perfect; small decodes at ~0.08x real time on one thread, large
# at ~0.25x on two and punctuates some of the time. Each leg pays that, so
# combined mode costs twice.
LOCAL_MODELS = {
    "small": LocalModel("small", "sherpa-onnx-nemo-streaming-fast-conformer-transducer-en-480ms-int8",
                        "FastConformer (light on CPU, no punctuation)", 100, 1),
    "large": LocalModel("large", "sherpa-onnx-nemotron-speech-streaming-en-0.6b-560ms-int8-2026-04-25",
                        "Nemotron 0.6B (larger, some punctuation, ~3x the CPU)", 440, 2),
}
MODEL_FILES = ("tokens.txt", "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx")
MODEL_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{name}.tar.bz2"


def models_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "omascribe" / "models"


def model_installed(model: LocalModel, root: Optional[Path] = None) -> bool:
    path = (root or models_dir()) / model.name
    return all((path / f).is_file() for f in MODEL_FILES)


def download_model(model: LocalModel, root: Optional[Path] = None, url: Optional[str] = None) -> Path:
    """Download and unpack a model (blocking). Only MODEL_FILES are extracted.

    Files are written to paths we build from their basenames, so a hostile
    archive can't place anything outside the model directory.
    """
    root = root or models_dir()
    root.mkdir(parents=True, exist_ok=True)
    final = root / model.name
    url = url or MODEL_URL.format(name=model.name)
    archive = root / f"{model.name}.tar.bz2.part"
    staging = root / f"{model.name}.part"
    logger.info(f"live: downloading {url}")
    with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as out:  # noqa: S310
        shutil.copyfileobj(response, out, length=1 << 20)
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        with tarfile.open(archive, "r:bz2") as tar:
            wanted = {f"{model.name}/{f}": f for f in MODEL_FILES}
            for member in tar:
                name = member.name[2:] if member.name.startswith("./") else member.name
                if member.isfile() and name in wanted:
                    source = tar.extractfile(member)
                    with (staging / wanted[name]).open("wb") as out:
                        shutil.copyfileobj(source, out, length=1 << 20)
        missing = [f for f in MODEL_FILES if not (staging / f).is_file()]
        if missing:
            raise RuntimeError(f"model archive is missing {missing}")
        shutil.rmtree(final, ignore_errors=True)
        staging.rename(final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        archive.unlink(missing_ok=True)
    logger.info(f"live: model ready at {final}")
    return final


_models_lock = threading.Lock()
_downloads: dict[tuple[str, Path], threading.Thread] = {}
_recognizers: dict[tuple[str, Path], tuple[object, threading.Lock]] = {}


def ensure_model_async(model: LocalModel, root: Optional[Path] = None) -> bool:
    """True if the model is ready; otherwise start downloading it in the background."""
    root = root or models_dir()
    if model_installed(model, root):
        return True
    key = (model.key, root)
    with _models_lock:
        thread = _downloads.get(key)
        if thread is None or not thread.is_alive():
            def run():
                try:
                    download_model(model, root)
                except Exception as exc:  # noqa: BLE001 - retried on the next open
                    logger.warning(f"live: model download failed: {exc}")
            thread = threading.Thread(target=run, name=f"live-model-{model.key}", daemon=True)
            _downloads[key] = thread
            thread.start()
    return False


def prefetch_model(config) -> None:
    """Download the local live model before the first recording needs it."""
    if config.live_transcription and config.live_engine == "local":
        model = LOCAL_MODELS.get(config.live_local_model)
        if model is not None and not ensure_model_async(model):
            logger.info(f"live: downloading {model.name} in the background")


def load_recognizer(model: LocalModel, root: Optional[Path] = None):
    """The shared recognizer for a model and the lock that serialises decoding."""
    root = root or models_dir()
    key = (model.key, root)
    with _models_lock:
        if key in _recognizers:
            return _recognizers[key]
    if not ensure_model_async(model, root):
        raise StreamError(f"model {model.name} not downloaded yet",
                          notice=f"Downloading the live transcript model (~{model.size_mb} MB, first use only)…")
    try:
        import sherpa_onnx  # noqa: WPS433
    except ImportError:
        raise StreamError("Local live transcript needs sherpa-onnx. Run: pip install -e '.[live]'", fatal=True)
    path = root / model.name
    try:
        recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(path / "tokens.txt"), encoder=str(path / "encoder.int8.onnx"),
            decoder=str(path / "decoder.int8.onnx"), joiner=str(path / "joiner.int8.onnx"),
            num_threads=model.threads, sample_rate=RATE, enable_endpoint_detection=True,
            # A turn ends after 1.2 s of silence. Shorter (0.8 s) split
            # sentences at breaths and lost words at the seams.
            rule1_min_trailing_silence=2.4, rule2_min_trailing_silence=1.2, rule3_min_utterance_length=30,
        )
    except Exception as exc:  # noqa: BLE001 - a corrupt download; let it be fetched again
        logger.error(f"live: could not load {path}: {exc}")
        shutil.rmtree(path, ignore_errors=True)
        raise StreamError(f"could not load the live transcript model: {exc}",
                          notice="Live transcript model was damaged; downloading it again")
    with _models_lock:
        return _recognizers.setdefault(key, (recognizer, threading.Lock()))


class LocalStream:
    """One leg's decoding state on a shared sherpa-onnx recognizer."""

    retry_notice = "Live transcript stopped; restarting"
    recovered_notice = "Live transcript is running"

    def __init__(self, load: Callable[[], tuple], on_turn: OnTurn):
        self._load = load
        self.on_turn = on_turn
        self.closed = False
        self.error: Optional[StreamError] = None
        self._recognizer = None
        self._lock: Optional[threading.Lock] = None
        self._stream = None
        self._turn = 0
        self._last = ""

    def open(self) -> None:
        self._recognizer, self._lock = self._load()
        with self._lock:
            self._stream = self._recognizer.create_stream()

    def send_audio(self, chunk: bytes) -> None:
        if self.closed or self._stream is None:
            raise StreamError("stream is closed")
        samples = [s / 32768 for s in array.array("h", chunk)]
        r = self._recognizer
        with self._lock:
            self._stream.accept_waveform(RATE, samples)
            while r.is_ready(self._stream):
                r.decode_stream(self._stream)
            result = r.get_result_all(self._stream)
            endpoint = r.is_endpoint(self._stream)
            if endpoint:
                r.reset(self._stream)
        self._emit(result, endpoint)

    def finish(self, timeout: float = 5.0) -> None:
        if self.closed or self._stream is None:
            self.closed = True
            return
        r = self._recognizer
        with self._lock:
            self._stream.input_finished()
            while r.is_ready(self._stream):
                r.decode_stream(self._stream)
            result = r.get_result_all(self._stream)
        self._emit(result, True)
        self.close()

    def close(self) -> None:
        self.closed = True

    def _emit(self, result, final: bool) -> None:
        text = (result.text or "").strip()
        # The small model writes lowercase; a capital makes turns scannable.
        text = text[:1].upper() + text[1:]
        if text != self._last or (final and text):
            # start_time is where the segment began, silence included; the
            # first token's offset moves it to where speech began.
            start = getattr(result, "start_time", None)
            tokens = getattr(result, "timestamps", None) or []
            if start is not None and tokens:
                start += tokens[0]
            self.on_turn(self._turn, text, start, final)
        self._last = "" if final else text
        if final:
            self._turn += 1


Backend = Callable[[OnTurn], object]


def local_backend(model_key: str, root: Optional[Path] = None) -> Backend:
    model = LOCAL_MODELS.get(model_key, LOCAL_MODELS["small"])
    return lambda on_turn: LocalStream(lambda: load_recognizer(model, root), on_turn)


def assemblyai_backend(api_key: str, connect: Callable = _default_connect) -> Backend:
    return lambda on_turn: AssemblyAIStream(api_key, on_turn, connect=connect)


class _LegWorker:
    """Captures one leg and keeps a stream fed, reopening it when it fails."""

    RETRY_DELAYS = (2, 5, 10, 30)

    def __init__(self, owner: "LiveTranscriber", index: int, leg: LiveLeg):
        self.owner = owner
        self.index = index
        self.leg = leg
        self.proc: Optional[subprocess.Popen] = None
        self.thread = threading.Thread(target=self.run, name=f"live-transcript-{index}", daemon=True)

    def run(self) -> None:
        cmd = self.owner.capture_cmd(self.leg.device)
        if cmd is None:
            self.owner.report("Live transcript needs parec or pw-record")
            return
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as exc:
            self.owner.report(f"Live transcript capture failed: {exc}")
            return

        stream = None
        connection = 0
        failures = 0
        next_attempt = 0.0
        bytes_read = 0
        try:
            while not self.owner.stopping.is_set():
                chunk = self._read_chunk()
                if not chunk:
                    break
                if stream is not None and stream.closed:
                    if stream.error is not None and stream.error.fatal:
                        self.owner.report(str(stream.error))
                        return
                    self.owner.report(stream.retry_notice, severity="warning")
                    stream = None
                    next_attempt = time.monotonic() + self._delay(failures)
                    failures += 1
                if stream is None and time.monotonic() >= next_attempt:
                    offset = bytes_read / BYTES_PER_SECOND
                    connection += 1
                    stream = self.owner.make_stream(self.index, connection, offset)
                    try:
                        stream.open()
                        if failures:
                            self.owner.report(stream.recovered_notice, severity="information")
                        failures = 0
                    except StreamError as exc:
                        logger.warning(f"live[{self.leg.speaker or self.index}]: {exc}")
                        if exc.fatal:
                            self.owner.report(str(exc))
                            return
                        self.owner.report(exc.notice or stream.retry_notice, severity="warning")
                        stream = None
                        next_attempt = time.monotonic() + self._delay(failures)
                        failures += 1
                if stream is not None:
                    try:
                        stream.send_audio(chunk)
                    except StreamError:
                        pass  # picked up as stream.closed on the next chunk
                bytes_read += len(chunk)
        finally:
            self._stop_capture()
            if stream is not None:
                stream.finish()

    def _delay(self, failures: int) -> float:
        return self.RETRY_DELAYS[min(failures, len(self.RETRY_DELAYS) - 1)]

    def _read_chunk(self) -> bytes:
        """Read CHUNK_BYTES, or whatever is left when capture ends."""
        assert self.proc is not None and self.proc.stdout is not None
        buf = b""
        while len(buf) < CHUNK_BYTES:
            part = self.proc.stdout.read(CHUNK_BYTES - len(buf))
            if not part:
                break
            buf += part
        # Frames under 20 ms are rejected by the server; drop a short tail.
        return buf if len(buf) >= BYTES_PER_SECOND // 50 else b""

    def _stop_capture(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def interrupt(self) -> None:
        """Unblock run() by ending the capture, so it can flush and exit."""
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass


class LiveTranscriber:
    """Transcribe the recording's legs as they are captured.

    ``on_update()`` fires (from worker threads) whenever the transcript
    changes; call :meth:`lines` for a snapshot. ``on_speech(speaker)``
    fires when a leg recognises words, with that leg's speaker. ``on_status(message,
    severity)`` reports problems worth showing the user.
    """

    def __init__(
        self,
        legs: list[LiveLeg],
        backend: Backend,
        on_update: Callable[[], None] = lambda: None,
        on_status: Callable[[str, str], None] = lambda message, severity: None,
        sidecar: Optional[Path] = None,
        on_speech: Callable[[Optional[str]], None] = lambda speaker: None,
        capture_cmd: Callable[[Optional[str]], Optional[list[str]]] = capture_cmd,
    ):
        self.backend = backend
        self.legs = legs
        self.on_update = on_update
        self.on_status = on_status
        self.on_speech = on_speech
        self.sidecar = sidecar
        self.capture_cmd = capture_cmd
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        # (leg index, connection, turn_order) -> LiveLine
        self._turns: dict[tuple[int, int, int], LiveLine] = {}
        self._discarded = False
        self._workers: list[_LegWorker] = []
        self._reported: set[str] = set()

    def start(self) -> None:
        for i, leg in enumerate(self.legs):
            worker = _LegWorker(self, i, leg)
            self._workers.append(worker)
            worker.thread.start()
        logger.info(f"live: started {len(self._workers)} leg(s)")

    def stop(self, wait: float = 0.0) -> None:
        """Stop capturing. The last turns flush in the background unless ``wait`` > 0."""
        self.stopping.set()
        for worker in self._workers:
            worker.interrupt()
        deadline = time.monotonic() + wait
        for worker in self._workers:
            worker.thread.join(max(0.0, deadline - time.monotonic()))

    def discard(self) -> None:
        """Stop and remove the sidecar; nothing is written afterwards."""
        with self._lock:
            self._discarded = True
        self.stop()
        if self.sidecar is not None:
            try:
                self.sidecar.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(f"live: could not delete {self.sidecar}: {exc}")

    def make_stream(self, leg_index: int, connection: int, offset: float):
        def on_turn(turn_order: int, text: str, start: Optional[float], final: bool) -> None:
            self._upsert(leg_index, connection, turn_order, text, None if start is None else start + offset, final)
        return self.backend(on_turn)

    def report(self, message: str, severity: str = "error") -> None:
        logger.info(f"live: {message}")
        # Reconnect chatter can repeat for every leg; show each message once
        # per burst rather than once per leg per retry.
        if severity != "information" and message in self._reported:
            return
        self._reported.add(message)
        if severity == "information":
            self._reported.clear()
        try:
            self.on_status(message, severity)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"live: status callback failed: {exc}")

    def _upsert(self, leg: int, connection: int, turn: int, text: str,
                start: Optional[float], final: bool) -> None:
        key = (leg, connection, turn)
        with self._lock:
            if self._discarded:
                return
            previous = self._turns.get(key)
            if not text and previous is None:
                return
            if start is None:
                start = previous.start if previous else 0.0
            self._turns[key] = LiveLine(start=start, speaker=self.legs[leg].speaker, text=text, final=final)
            if final:
                self._write_sidecar()
        try:
            if text:
                self.on_speech(self.legs[leg].speaker)
            self.on_update()
        except Exception as exc:  # noqa: BLE001 - never let UI errors kill a leg
            logger.debug(f"live: update callback failed: {exc}")

    def lines(self) -> list[LiveLine]:
        """All non-empty turns in time order."""
        with self._lock:
            return sorted((t for t in self._turns.values() if t.text), key=lambda t: t.start)

    def _write_sidecar(self) -> None:
        """Rewrite the sidecar with the final turns. Called with the lock held."""
        if self.sidecar is None:
            return
        finals = sorted((t for t in self._turns.values() if t.final and t.text), key=lambda t: t.start)
        try:
            self.sidecar.write_text(render_markdown(finals) + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning(f"live: could not write {self.sidecar}: {exc}")


def render_markdown(lines: list[LiveLine]) -> str:
    """Same shape as transcriber.format_segments, so the files read alike."""
    out = []
    for line in lines:
        speaker = f" {line.speaker}:" if line.speaker else ""
        out.append(f"**[{format_timestamp(line.start)}]{speaker}** {line.text}")
    return "\n\n".join(out)
