"""What the desktop window reads (real meeting notes) and writes (drafts)."""
from types import SimpleNamespace

import pytest

from omascribe.gui.library import Conflict, Library, _cut, edit_note, parse_transcript, resolve_dir, snippet, split_frontmatter, split_note
from omascribe.note_maker import NoteMaker


@pytest.fixture
def library(tmp_path):
    return Library(tmp_path / "notes", tmp_path / "transcripts", tmp_path / "drafts")


def write_meeting(library, title="Planning", user_notes="- my point\n\n## My heading"):
    """Through the real NoteMaker, so a format change there breaks these tests."""
    maker = NoteMaker(str(library.notes_dir), str(library.transcripts_dir), "none")
    maker.ai_provider = "claude-code"
    maker.summarizer = SimpleNamespace(summarize=lambda *a, **k: SimpleNamespace(
        title="", overview="We agreed on **twelve** stores.", key_points=["One"], action_items=[],
        decisions=[], participants=["You"], discussion="#### Topic\nDetails."))
    maker.create_note("hello there", "**[00:01] You:** Hello\n\n**[01:02:03]** There", 3120.0,
                      title=title, user_notes=user_notes)


def test_meeting_is_split_into_your_notes_and_the_ai_notes(library):
    write_meeting(library, title='Catch-up with "Sam"')
    [item] = library.list()
    assert item["title"] == 'Catch-up with "Sam"'
    assert item["duration"] == 3120 and item["tags"] == []
    assert item["snippet"] == "We agreed on twelve stores."

    note = library.get("meeting", item["id"])
    assert note["mine"] == "- my point\n\n## My heading"
    assert note["ai"].startswith("We agreed on") and note["ai"].endswith("Details.")
    assert note["transcript"] == [
        {"time": "00:01", "speaker": "You", "text": "Hello"},
        {"time": "01:02:03", "speaker": "", "text": "There"},
    ]


def test_meeting_without_user_notes_is_all_ai(library):
    write_meeting(library, user_notes="")
    note = library.get("meeting", library.list()[0]["id"])
    assert note["mine"] == "" and "Key Points" in note["ai"]


def test_handwritten_note_is_all_yours():
    fields, body = split_frontmatter("# Title\n\nJust text\n\n---\n\nmore")
    assert fields == {}
    assert split_note(body) == ("Just text\n\n---\n\nmore", "")


def test_search_matches_every_word_anywhere(library):
    write_meeting(library)
    assert library.list("PLANNING twelve")
    assert not library.list("planning thirteen")


def test_transcript_outside_its_folder_is_not_read(library, tmp_path):
    write_meeting(library)
    (tmp_path / "secret.txt").write_text("**[00:00]** secret")
    path = next(library.notes_dir.glob("*.md"))
    fields, _ = split_frontmatter(path.read_text())
    path.write_text(path.read_text().replace(fields["transcript_file"], "../secret.txt"))
    assert library.get("meeting", path.stem)["transcript"] == []


def test_transcript_wrapped_lines_join_their_segment():
    assert parse_transcript("Meeting: x\n\n**[00:01]** one\ntwo") == [{"time": "00:01", "speaker": "", "text": "one two"}]


def test_snippet_skips_headings_and_marks():
    assert snippet("## Plan\n\n- [ ] call **Tom** at [site](http://x)") == "call Tom at site"
    assert len(snippet("word " * 100)) <= 140


def test_draft_round_trip_keeps_its_created_time(library):
    first = library.save_draft(None, 'A "quoted"\ntitle', "text\n\n---\n\nafter")
    path = library.drafts_dir / f"{first['id']}.md"
    path.write_text(path.read_text().replace(first["when"], "2026-01-02T03:04:05"))
    second = library.save_draft(first["id"], 'A "quoted" title', "changed\n\n---\n\nafter")
    assert second == {"id": first["id"], "when": "2026-01-02T03:04:05"}
    note = library.get("draft", first["id"])
    assert (note["title"], note["mine"]) == ('A "quoted" title', "changed\n\n---\n\nafter")
    assert [p.name for p in library.drafts_dir.iterdir()] == [path.name]
    library.delete_draft(first["id"])
    assert library.list() == []


@pytest.mark.parametrize("kind,note_id", [
    ("draft", "../notes/x"), ("draft", ""), ("meeting", "../drafts/x"), ("meeting", ""), ("meeting", ".."), ("other", "x"),
])
def test_ids_cannot_leave_their_folder(library, kind, note_id):
    with pytest.raises((ValueError, FileNotFoundError)):
        library.get(kind, note_id)


def test_drafts_cannot_overwrite_meetings(library):
    write_meeting(library)
    with pytest.raises(ValueError):
        library.save_draft(library.list()[0]["id"], "x", "x")
    with pytest.raises(ValueError):
        library.delete_draft(library.list()[0]["id"])


# -- editing saved meetings ---------------------------------------------------

def only_meeting(library):
    return library.get("meeting", library.list()[0]["id"])


def test_cut_reassembles_the_exact_file(library):
    write_meeting(library)
    text = next(library.notes_dir.glob("*.md")).read_text()
    for sample in (text, "", "just text", "# T\n\nx", "---\na: b\n---", text.replace("## AI Summary", "## Summary"),
                   text + "\n## Full Transcript\n\nold"):
        assert str(_cut(sample)) == sample


def test_editing_one_part_leaves_every_other_line_alone(library):
    write_meeting(library)
    path = next(library.notes_dir.glob("*.md"))
    path.chmod(0o640)
    before = path.read_text()
    note = only_meeting(library)

    saved = library.save_meeting(note["id"], note["version"], ai=note["ai"].replace("twelve", "ten"))
    assert path.read_text() == before.replace("twelve", "ten")
    saved = library.save_meeting(note["id"], saved["version"], mine="- changed")
    assert path.read_text() == before.replace("twelve", "ten").replace("- my point\n\n## My heading", "- changed")
    library.save_meeting(note["id"], saved["version"], title='New "name"')
    after = only_meeting(library)
    assert (after["title"], after["mine"]) == ('New "name"', "- changed")
    assert '# New "name"\n\n**Date:**' in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o640
    assert (library.originals_dir / path.name).read_text() == before  # the very first version


def test_your_notes_can_be_added_and_removed(library):
    write_meeting(library, user_notes="")
    path = next(library.notes_dir.glob("*.md"))
    before = path.read_text()
    note = only_meeting(library)
    saved = library.save_meeting(note["id"], note["version"], mine="hello")
    assert "## User Notes\n\nhello\n\n## AI Summary" in path.read_text()
    library.save_meeting(note["id"], saved["version"], mine="")
    assert path.read_text() == before


def test_a_note_changed_elsewhere_is_not_overwritten(library):
    write_meeting(library)
    note = only_meeting(library)
    path = next(library.notes_dir.glob("*.md"))
    path.write_text(path.read_text() + "\nfrom obsidian")
    changed = path.read_text()
    with pytest.raises(Conflict):
        library.save_meeting(note["id"], note["version"], mine="x")
    assert path.read_text() == changed and not library.originals_dir.exists()


def test_text_that_would_move_the_sections_is_refused(library):
    write_meeting(library)
    note = only_meeting(library)
    with pytest.raises(ValueError):
        library.save_meeting(note["id"], note["version"], mine="a\n\n## AI Summary\n\nb")
    assert only_meeting(library)["mine"] == note["mine"]


def test_handwritten_notes_stay_plain():
    assert edit_note("# T\n\nold\n", mine="new") == "# T\n\nnew\n"
    assert edit_note("old\n", title="T") == '---\ntitle: "T"\n---\nold\n'


# -- a draft becoming a meeting -------------------------------------------------

def test_saving_a_draft_keeps_its_recording(library):
    note_id = library.save_draft(None, "T", "a")["id"]
    library.set_draft_audio(note_id, "/rec/x.wav")
    library.save_draft(note_id, "T2", "b")
    assert library.get("draft", note_id)["audio"] == "/rec/x.wav"


def test_finishing_a_draft_carries_over_late_typing(library):
    draft = library.save_draft(None, "", "first")["id"]
    write_meeting(library, title="AI title", user_notes="first")
    meeting = library.list()[-1]["id"] if library.list()[0]["kind"] == "draft" else library.list()[0]["id"]
    library.save_draft(draft, "", "first\n\nsecond")
    library.finish_draft(draft, meeting, None, "first")
    [item] = library.list()
    assert item["title"] == "AI title" and only_meeting(library)["mine"] == "first\n\nsecond"
    # A save that was in flight when the draft was retired.
    library.save_draft(draft, "My title", "third")
    [item] = library.list()
    assert item["title"] == "My title" and only_meeting(library)["mine"] == "third"


# -- deleting -------------------------------------------------------------------

def test_deleting_a_meeting_takes_its_transcript_and_original(library):
    write_meeting(library)
    write_meeting(library, title="Other")
    note = next(n for n in library.list() if n["title"] == "Planning")
    library.save_meeting(note["id"], library.get("meeting", note["id"])["version"], mine="x")
    library.delete_meeting(note["id"])
    [left] = library.list()
    assert left["title"] == "Other" and library.get("meeting", left["id"])["transcript"]
    assert len(list(library.transcripts_dir.iterdir())) == 1
    assert list(library.originals_dir.iterdir()) == []


def test_nothing_is_deleted_when_the_trash_refuses(library):
    write_meeting(library)

    def refuse(_path):
        raise OSError("no trash here")

    library._trash = refuse
    with pytest.raises(OSError):
        library.delete_meeting(library.list()[0]["id"])
    assert only_meeting(library)["transcript"]


def test_deleting_never_reaches_outside_the_transcripts_folder(library, tmp_path):
    write_meeting(library)
    (tmp_path / "keep.txt").write_text("mine")
    path = next(library.notes_dir.glob("*.md"))
    fields, _ = split_frontmatter(path.read_text())
    path.write_text(path.read_text().replace(fields["transcript_file"], "../keep.txt"))
    library.delete_meeting(path.stem)
    assert (tmp_path / "keep.txt").exists() and library.list() == []


def test_folders_resolve_to_full_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "work" / "here").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "work")
    assert resolve_dir("here") == tmp_path / "work" / "here"
    assert resolve_dir("elsewhere") == tmp_path / "elsewhere"
    assert resolve_dir("~/x") == tmp_path / "x"
