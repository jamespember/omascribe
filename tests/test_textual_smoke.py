"""Headless Textual smoke tests using App.run_test().

These are intentionally minimal — full UI flows are slow and brittle.
We just want to catch:
  - The app actually starts without raising
  - The settings screen opens
  - Switching providers in settings doesn't crash with the duplicate-ID
    error (the bug PR #9 fixed; this is a regression guard)

Whisper is imported lazily by the transcriber, so these UI tests remain
lightweight and run in CI without torch. To run locally:

    pip install -e ".[all,dev]"
    pytest tests/test_textual_smoke.py
"""
import pytest

# Skip cleanly for contributors who only installed non-UI test dependencies.
pytest.importorskip("textual", reason="run `pip install -e .[all,dev]` to enable Textual smoke tests")

from omascribe.app import OmascribeApp, NoteViewer, RecordingView  # noqa: E402  (deliberate import-after-skip)
from omascribe.session import RecordingSession  # noqa: E402
from omascribe.settings import SettingsScreen  # noqa: E402
from textual.widgets import Input, ListView  # noqa: E402


@pytest.mark.asyncio
async def test_app_starts_and_exits_cleanly(tmp_path, monkeypatch):
    """The app should mount cleanly in headless mode and respond to ctrl+c-equivalent."""
    # Sandbox config & data dirs so the test doesn't touch real ones
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test() as pilot:
        # Just let the app stabilise. If anything raises during mount,
        # we'd see it here.
        await pilot.pause()
        assert app.is_running
        # Quit cleanly
        app.exit()


@pytest.mark.asyncio
async def test_settings_screen_opens(tmp_path, monkeypatch):
    """Pressing ',' should open the settings screen without error."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(",")
        await pilot.pause()
        # SettingsScreen should now be on the screen stack.
        # (We don't import it for an isinstance check — its exact import
        # path isn't load-bearing; just confirm the stack changed.)
        assert len(app.screen_stack) >= 2, "settings screen should have been pushed"
        app.exit()


@pytest.mark.asyncio
async def test_switching_providers_does_not_duplicate_widget_ids(tmp_path, monkeypatch):
    """Regression test for issue #11 / PR #9.

    Switching AI providers used to crash with `DuplicateIds: provider-openai`
    because remove_children() wasn't awaited before mount(). This test
    rapidly clicks between providers and asserts no exception.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(",")  # open settings
        await pilot.pause()

        # Click each provider button in turn.  If remove_children isn't
        # awaited, the second mount of any provider button will raise
        # DuplicateIds.
        provider_ids = ["provider-openai", "provider-anthropic",
                        "provider-openrouter", "provider-anthropic"]
        for pid in provider_ids:
            try:
                await pilot.click(f"#{pid}")
                await pilot.pause()
            except Exception as e:
                # Surface DuplicateIds clearly if it ever comes back
                if "Duplicate" in type(e).__name__ or "already exists" in str(e):
                    pytest.fail(f"PR #9 regressed — DuplicateIds when clicking {pid}: {e}")
                # Other failures (e.g. button not found because layout
                # changed) shouldn't fail this specific regression test
                # — re-raise to fail loudly so the test gets updated.
                raise

        app.exit()


@pytest.mark.asyncio
async def test_compact_layout_and_settings_draft_survive_navigation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.has_class("compact")

        await pilot.press("2")
        await pilot.pause()
        assert app.query_one("#note-viewer", NoteViewer).has_focus
        await pilot.press("1")
        await pilot.pause()
        assert app.query_one("#meetings", ListView).has_focus

        await pilot.press(",")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        assert screen.has_class("compact")

        await pilot.press("3")
        await pilot.pause()
        assert screen.current_section == "audio"
        await pilot.press("1")
        await pilot.pause()
        assert screen.current_section == "ai"

        await pilot.click("#section-dirs")
        await pilot.pause()
        notes_input = screen.query_one("#notes-dir-input", Input)
        notes_input.value = str(tmp_path / "new-notes")
        await pilot.pause()
        await pilot.click("#section-ai")
        await pilot.pause()

        assert screen.config["notes_dir"] == str(tmp_path / "new-notes")
        app.exit()


@pytest.mark.asyncio
async def test_stop_failure_restores_library_view(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class FailingRecorder:
        last_temp_files = [tmp_path / "temp-mic.wav"]

        def is_recording(self):
            return False

        def stop_recording(self):
            raise RuntimeError("mix failed")

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app.session = RecordingSession(app.config, FailingRecorder())
        app.is_recording = True
        app.recording_start_time = 1.0
        app.query_one("#main-panels").display = False
        await app.mount(RecordingView())
        await pilot.pause()

        app.action_stop_recording()
        await pilot.pause()

        assert not app.is_recording
        assert app.recording_start_time is None
        assert app.query_one("#main-panels").display
        assert not app.query(RecordingView)
        app.exit()


@pytest.mark.asyncio
async def test_import_recording_with_empty_dir_notifies(tmp_path, monkeypatch):
    """action_import_recording should not open the modal when there are no
    audio files — it should notify and no-op. Guards @vVasile29's #14 port."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()

        notifications = []
        original_notify = app.notify
        app.notify = lambda msg, **kw: notifications.append((msg, kw))
        try:
            app.action_import_recording()
            await pilot.pause()
        finally:
            app.notify = original_notify

        assert len(app.screen_stack) == 1, "modal should not open when recordings dir is empty"
        assert any("No audio files" in msg for msg, _ in notifications), notifications
        app.exit()


@pytest.mark.asyncio
async def test_import_recording_opens_picker_and_hands_file_to_pipeline(tmp_path, monkeypatch):
    """When files exist, the picker mounts, Enter selects the newest file,
    and it flows into process_recording (which we stub so we don't actually
    load Whisper / call cloud APIs)."""
    from pathlib import Path
    import time as _time
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    # Two files, different mtimes; newest should be selected first.
    older = recordings_dir / "older.wav"
    older.write_bytes(b"RIFF")
    _time.sleep(0.01)
    newer = recordings_dir / "newer.wav"
    newer.write_bytes(b"RIFF")

    app = OmascribeApp()
    app.config.recordings_dir = str(recordings_dir)

    handoffs = []
    app.process_recording = lambda path, meeting_title=None, user_notes="", **_: handoffs.append(path)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_import_recording()
        await pilot.pause()
        assert len(app.screen_stack) == 2, "import picker should be pushed"

        await pilot.press("enter")
        await pilot.pause()

        assert handoffs == [str(newer)], f"expected newest-first selection, got {handoffs}"
        app.exit()


@pytest.mark.asyncio
async def test_recording_and_import_allowed_while_processing(tmp_path, monkeypatch):
    """Processing queues up, so recording and importing stay available while a
    pipeline runs; only a running recording hides them."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.check_action("import_recording", ()) is True
        app._processing = 1
        assert app.check_action("import_recording", ()) is True
        assert app.check_action("start_recording", ()) is True
        app._processing = 0
        app.is_recording = True
        assert app.check_action("import_recording", ()) is False
        assert app.check_action("start_recording", ()) is False
        app.exit()


@pytest.mark.asyncio
async def test_assemblyai_provider_and_transcriber_switching(tmp_path, monkeypatch):
    """The AssemblyAI key input is shared by the summariser and transcriber
    sections; whichever combination is selected, it must mount exactly once."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test(size=(120, 60)) as pilot:
        await pilot.pause()
        await pilot.press(",")
        await pilot.pause()
        screen = app.screen
        for button in ["provider-assemblyai", "transcriber-assemblyai", "provider-anthropic",
                       "transcriber-whisper", "transcriber-assemblyai", "provider-deepinfra",
                       "aimodel-opus", "provider-assemblyai"]:
            screen.query_one(f"#{button}").press()
            await pilot.pause()
            assert len(screen.query("#assemblyai-key-input")) <= 1
        assert screen.config["ai_provider"] == "assemblyai"
        assert screen.config["transcriber"] == "assemblyai"
        assert screen.config["ai_model"] == "sonnet"
        app.exit()



@pytest.mark.asyncio
async def test_unfinished_transcriptions_listed_and_dismissable(tmp_path, monkeypatch):
    """Running and interrupted transcriptions appear above notes; interrupted ones can be dismissed."""
    import json
    from omascribe import jobs
    from omascribe.app import JobListItem

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)

    running = jobs.create_job(str(tmp_path / "live.wav"), "Live meeting")
    stale = jobs.create_job(str(tmp_path / "old.wav"), "Old meeting")
    path = jobs.jobs_dir() / f"{stale}.json"
    payload = json.loads(path.read_text())
    payload["start_time"] = "dead"
    path.write_text(json.dumps(payload))

    app = OmascribeApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        items = list(app.query(JobListItem))
        states = {i.full_title: i.job["state"] for i in items}
        assert states == {"Live meeting": jobs.RUNNING, "Old meeting": jobs.INTERRUPTED}

        meetings = app.query_one("#meetings", ListView)
        meetings.index = next(n for n, i in enumerate(meetings.children)
                              if isinstance(i, JobListItem) and i.job_id == stale)
        await pilot.pause()
        assert app.check_action("retry_job", ()) is True
        await pilot.press("d")
        await pilot.pause()
        assert [i.job_id for i in app.query(JobListItem)] == [running]

        # Running jobs can't be retried or dismissed.
        meetings.index = 0
        await pilot.pause()
        assert app.check_action("retry_job", ()) is False
        await pilot.press("d")
        await pilot.pause()
        assert [j["id"] for j in jobs.list_jobs()] == [running]
        app.exit()


@pytest.mark.asyncio
async def test_live_transcript_panel_renders_turns(tmp_path, monkeypatch):
    """Turns from the live transcriber show up in the recording view, partials included."""
    import json
    from textual.widgets import Static
    from omascribe.live_transcriber import LiveLeg, LiveTranscriber, assemblyai_backend

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.query_one("#main-panels").display = False
        await app.mount(RecordingView(live=True))
        await pilot.pause()

        app.session = RecordingSession(app.config, None, on_live_change=app._mark_live_dirty)
        app.session.live = live = LiveTranscriber(
            [LiveLeg("You", None), LiveLeg("Them", None)], assemblyai_backend("k"),
            on_update=app.session.live_changed)
        them = live.make_stream(1, 1, offset=0.0)
        them.handle_message({"type": "Turn", "turn_order": 0, "transcript": "Can you [hear] me?",
                             "end_of_turn": True, "words": [{"start": 61000, "end": 62000}]})
        you = live.make_stream(0, 1, offset=0.0)
        you.handle_message({"type": "Turn", "turn_order": 0, "transcript": "Yes I",
                            "end_of_turn": False, "words": [{"start": 63000, "end": 63500}]})
        app._render_live_transcript()
        await pilot.pause()

        text = str(app.query_one("#live-transcript", Static).render())
        assert "01:01 Them: Can you [hear] me?" in text
        assert "01:03 You: Yes I" in text

        app.session.stop_monitors()
        assert app.session.live is None
        app.exit()


@pytest.mark.asyncio
async def test_live_transcription_settings(tmp_path, monkeypatch):
    """Local is the default engine and needs no key; AssemblyAI shows the key input exactly once."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    app = OmascribeApp()
    async with app.run_test(size=(120, 60)) as pilot:
        await pilot.pause()
        await pilot.press(",")
        await pilot.pause()
        screen = app.screen
        screen.query_one("#transcriber-whisper").press()
        await pilot.pause()
        assert not screen.query("#assemblyai-key-input")
        screen.query_one("#live-transcription-toggle").press()
        await pilot.pause()
        assert screen.config["live_transcription"] is True
        assert screen.config.get("live_engine", "local") == "local"
        assert not screen.query("#assemblyai-key-input")
        screen.query_one("#live-model-large").press()
        await pilot.pause()
        assert screen.config["live_local_model"] == "large"
        screen.query_one("#live-engine-assemblyai").press()
        await pilot.pause()
        assert screen.config["live_engine"] == "assemblyai"
        assert len(screen.query("#assemblyai-key-input")) == 1
        screen.query_one("#transcriber-assemblyai").press()
        await pilot.pause()
        assert len(screen.query("#assemblyai-key-input")) == 1
        app.exit()


@pytest.mark.asyncio
async def test_auto_stop_warns_then_stops_and_trims(tmp_path, monkeypatch):
    """After the warning, K resets the countdown; left alone, the recording stops
    and is processed with its trailing silence trimmed."""
    import time
    from textual.widgets import Static
    from omascribe.auto_stop import SilenceDetector

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class Recorder:
        last_system_silent = False
        last_mic_silent = False

        def is_recording(self):
            return True

        def is_healthy(self):
            return True

        def stop_recording(self):
            return str(tmp_path / "meeting.wav")

    app = OmascribeApp()
    processed = []
    monkeypatch.setattr(app, "process_recording", lambda *a, **kw: processed.append((a, kw)))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.config.auto_stop_minutes = 1
        app.session = session = RecordingSession(app.config, Recorder())
        app.is_recording = True
        now = time.time()
        session.started_at = now - 600
        app.recording_start_time = now - 600
        app.query_one("#main-panels").display = False
        await app.mount(RecordingView(auto_stop=True))
        await pilot.pause()

        # 40 s of silence against a 60 s timeout: inside the 30 s warning.
        session.silence = SilenceDetector(now - 40)
        session.silence.feed("mic", 0.01, now - 40)
        app._check_auto_stop()
        banner = app.query_one("#auto-stop-warning", Static)
        assert banner.display and "Stopping in 2" in str(banner.render())  # ~20 s left
        assert app.is_recording

        await pilot.press("k")
        await pilot.pause()
        assert not banner.display
        assert session.silence.silent_for(time.time()) < 2

        # Now 61 s of silence, last sound 300 s into the recording.
        session.silence = SilenceDetector(now - 300)
        session.silence.feed("mic", 0.01, now - 300)
        session.silence.activity(now - 300)
        app._check_auto_stop()
        await pilot.pause()

        assert not app.is_recording
        assert len(processed) == 1
        args, kwargs = processed[0]
        assert args[0] == str(tmp_path / "meeting.wav")
        assert kwargs["trim_after"] == pytest.approx(300 + 10, abs=1)
        app.exit()


@pytest.mark.asyncio
async def test_k_types_into_notes_instead_of_resetting(tmp_path, monkeypatch):
    from textual.widgets import TextArea

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    app = OmascribeApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.is_recording = True
        called = []
        monkeypatch.setattr(app, "action_keep_recording", lambda: called.append(1))
        app.query_one("#main-panels").display = False
        await app.mount(RecordingView(auto_stop=True))
        await pilot.pause()
        notes = app.query_one("#user-notes-input", TextArea)
        notes.focus()
        await pilot.press("k")
        await pilot.pause()
        assert notes.text == "k"
        assert not called
        app.is_recording = False
        app.exit()
