"""What the desktop window reads (real meeting notes) and writes (drafts)."""
from types import SimpleNamespace

import pytest

from omascribe.gui.library import Library, parse_transcript, snippet, split_frontmatter, split_note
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
