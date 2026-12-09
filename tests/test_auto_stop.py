"""Auto-stop on silence: the detector's judgement and trimming the tail."""
import random
import wave

import pytest

from omascribe.auto_stop import SilenceDetector, trim_wav, warning_lead

TICK = 0.1  # the level meters report every ~100 ms


def run(det, leg, levels, start):
    """Feed ``levels`` at meter pace from ``start``; returns the time after the last one."""
    t = start
    for level in levels:
        det.feed(leg, level, t)
        t += TICK
    return t


def noise(seconds, floor, seed=1):
    rnd = random.Random(seed)
    return [floor * rnd.uniform(0.6, 1.4) for _ in range(int(seconds / TICK))]


def speech(seconds, peak=0.15, seed=2):
    """Words: loud chunks with short gaps, like a real voice on a meter."""
    rnd = random.Random(seed)
    return [peak * rnd.uniform(0.5, 1.0) if rnd.random() < 0.7 else 0.02 for _ in range(int(seconds / TICK))]


def test_quiet_mic_room_counts_as_silence_but_speech_does_not():
    # A real quiet mic sits at 1-4% peak (from the app's logs).
    det = SilenceDetector(0.0)
    t = run(det, "mic", noise(30, 0.025), 0.0)
    assert det.silent_for(t) == pytest.approx(t)
    t = run(det, "mic", speech(5), t)
    assert det.silent_for(t) < 0.5
    t2 = run(det, "mic", noise(120, 0.025, seed=3), t)
    assert det.silent_for(t2) == pytest.approx(120, abs=1)


def test_soft_speech_on_a_quiet_mic_is_still_activity():
    """Soft speech peaks only a few percent, inside a fixed threshold's dead zone."""
    det = SilenceDetector(0.0)
    t = run(det, "mic", noise(20, 0.01), 0.0)
    t = run(det, "mic", speech(3, peak=0.045), t)
    assert det.silent_for(t) < 0.5


def test_a_single_click_is_not_activity():
    det = SilenceDetector(0.0)
    t = run(det, "mic", noise(10, 0.02), 0.0)
    t = run(det, "mic", [0.9], t)
    t = run(det, "mic", noise(5, 0.02), t)
    assert det.silent_for(t) == pytest.approx(t)


def test_hum_that_starts_mid_meeting_is_absorbed_within_a_minute():
    det = SilenceDetector(0.0)
    t = run(det, "mic", noise(10, 0.01), 0.0)
    t = run(det, "mic", noise(60, 0.05), t)  # a fan comes on
    hum_end = t
    t = run(det, "mic", noise(60, 0.05, seed=4), t)
    assert det.last_activity < hum_end
    assert det.silent_for(t) >= 60


def test_any_leg_keeps_the_meeting_alive():
    det = SilenceDetector(0.0)
    t = 0.0
    for i in range(300):  # 30 s: silent mic, the other side talking
        det.feed("mic", 0.02, t)
        det.feed("system", 0.2 if i % 3 else 0.0, t)
        t += TICK
    assert det.silent_for(t) < 0.5


def test_after_the_far_end_has_spoken_the_room_does_not_keep_a_call_alive():
    """The call ends; the mic keeps hearing typing and voices in the room."""
    det = SilenceDetector(0.0, far_leg="system")
    t = 0.0
    for i in range(300):  # 30 s of call: both sides talking
        det.feed("mic", 0.15 if i % 3 else 0.02, t)
        det.feed("system", 0.2 if i % 3 else 0.0, t)
        t += TICK
    call_end = t
    for i in range(3000):  # 5 min after the call: room sounds on the mic, nothing on system
        det.feed("mic", 0.15 if i % 50 < 10 else 0.006, t)
        det.feed("system", 0.0, t)
        t += TICK
    det.activity(t, "mic")  # a live transcript turn from the mic
    assert det.last_activity < call_end + 1  # the far end's last words, not the room
    assert det.silent_for(t) == pytest.approx(300, abs=1)
    det.activity(t, "system")  # the other side speaks again
    assert det.silent_for(t) == 0


def test_mic_still_counts_when_the_far_end_never_spoke():
    """An in-person meeting recorded in combined mode: the system leg stays silent."""
    det = SilenceDetector(0.0, far_leg="system")
    t = 0.0
    for i in range(300):
        det.feed("mic", 0.15 if i % 3 else 0.02, t)
        det.feed("system", 0.0, t)
        t += TICK
    assert det.silent_for(t) < 0.5
    det.activity(t + 60, "mic")
    assert det.silent_for(t + 60) == 0


def test_a_key_press_counts_even_after_the_call():
    det = SilenceDetector(0.0, far_leg="system")
    run(det, "system", speech(5), 0.0)
    det.activity(200.0, "mic")
    assert det.silent_for(200.0) > 190
    det.activity(200.0)
    assert det.silent_for(200.0) == 0


def test_digitally_silent_system_leg_stays_silent():
    det = SilenceDetector(0.0)
    t = run(det, "system", [0.0] * 300 + [0.004] * 50, 0.0)  # dither, not sound
    assert det.silent_for(t) == pytest.approx(t)


def test_no_meter_means_never_silent():
    det = SilenceDetector(0.0)
    assert det.silent_for(10_000.0) == 0.0


def test_activity_resets_and_never_moves_backwards():
    det = SilenceDetector(0.0)
    run(det, "mic", noise(1, 0.02), 0.0)
    det.activity(100.0)
    det.activity(50.0)
    assert det.silent_for(130.0) == 30.0


@pytest.mark.parametrize("timeout,lead", [(120, 60), (300, 60), (60, 30)])
def test_warning_lead(timeout, lead):
    assert warning_lead(timeout) == lead


def write_wav(path, seconds, rate=8000, channels=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(range(256)) * (rate * channels * 2 * seconds // 256))


def test_trim_wav_cuts_the_tail_in_place(tmp_path):
    path = tmp_path / "m.wav"
    write_wav(path, 30)
    with wave.open(str(path)) as w:
        head = w.readframes(8000 * 4)
    assert trim_wav(path, 4.0)
    with wave.open(str(path)) as w:
        assert w.getnframes() == 8000 * 4
        assert w.getnchannels() == 2 and w.getframerate() == 8000
        assert w.readframes(w.getnframes()) == head
    assert sorted(p.name for p in tmp_path.iterdir()) == ["m.wav"]


def test_trim_wav_leaves_shorter_recordings_alone(tmp_path):
    path = tmp_path / "m.wav"
    write_wav(path, 3)
    before = path.read_bytes()
    assert not trim_wav(path, 10.0)
    assert path.read_bytes() == before


def test_trim_wav_failure_keeps_the_original(tmp_path):
    path = tmp_path / "m.wav"
    path.write_bytes(b"not a wav")
    assert not trim_wav(path, 1.0)
    assert path.read_bytes() == b"not a wav"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["m.wav"]
