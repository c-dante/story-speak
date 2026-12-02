import json
import os
from pathlib import Path

import pytest
from story_speak.core import record_db
from story_speak.cast.reviews import NarratorReview
from story_speak.core.schema import (
    CLEANED, AttributedParagraph, Cast, ChatterboxTurbo, CleanedParagraph, CleanOptions, DeliveryPreview, Narrator, QuestionRecord,
    RenderRecord, Segment, SegmentedParagraph, Span,
)
from story_speak.core.store import Story, StoryError, VoiceLab
from story_speak.runtime.story_jobs import pass_step


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    now = [100.0]
    monkeypatch.setattr(record_db, "_now", lambda: now[0])
    return now


# Catches a full run that redoes finished work, never finishes a stopped attribute pass, rebuilds a hand-edited cast, or
# starts attribute over when segments change, which once deleted a whole script and its reviews over one edited paragraph;
# and attribute shown out of date for good once segment re-saves the same paragraphs (with nothing to redo, attribute
# never saves, so the script's time never catches up).
def test_a_full_run_resumes_unfinished_passes_and_keeps_the_script_and_cast_when_stale(tmp_path: Path, clock):
    story = Story(tmp_path)
    segments = [SegmentedParagraph(paragraph=i, text="x", spans=[]) for i in range(2)]
    story.write_segments(segments)
    clock[0] = 200
    story.write_cast(Cast(voice_library="", narrator=Narrator()))
    story.save_attributed(AttributedParagraph(paragraph=0, spans=[]))

    assert (story.next_action("segment"), story.next_action("chunk")) == ("skip", "run")
    assert story.next_action("attribute") == "run"

    story.save_attributed(AttributedParagraph(paragraph=1, spans=[]))
    assert story.next_action("attribute") == "skip"

    clock[0] = 300
    story.write_segments(segments)
    assert (story.status("attribute"), story.next_action("cast")) == ("current", "skip")
    story.write_segments([segments[0], SegmentedParagraph(paragraph=1, text="y", spans=[Span(id="p1s0", kind="narration", text="y")])])
    assert (story.next_action("attribute"), story.unattributed()) == ("run", [1])
    assert "--fresh" not in pass_step(story, "attribute", {}, stale_only=True).prepare()


# Catches a story from before the database losing work on the way in: a row's latest revision, a question's place, what
# was out of date, or the old files left where they'd be read as current.
def test_a_story_folder_from_before_the_database_is_taken_in_once(tmp_path: Path):
    cleaned = [CleanedParagraph(paragraph=p, original="a", cleaned=[text]) for p, text in [(1, "B"), (0, "A"), (1, "B2")]]
    (tmp_path / CLEANED).write_text("".join(row.model_dump_json() + "\n" for row in cleaned))
    (tmp_path / "segments.jsonl").write_text(SegmentedParagraph(paragraph=0, text="A", spans=[]).model_dump_json() + "\n")
    (tmp_path / "attributed.jsonl").write_text(AttributedParagraph(paragraph=0, spans=[]).model_dump_json() + "\n")
    os.utime(tmp_path / "attributed.jsonl", (1000, 1000))
    os.utime(tmp_path / "segments.jsonl", (2000, 2000))
    (tmp_path / "original.txt").write_text("a")

    story = Story(tmp_path)

    assert [row.cleaned for row in story.cleaned()] == [["A"], ["B2"]]
    assert (story.changed_at("segments.jsonl"), story.changed_at("attributed.jsonl")) == (2000, 1000)
    assert story.original() == "a"
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["original.txt", "story.db", "story.db-shm", "story.db-wal"]
    assert (tmp_path / "pre-sqlite" / CLEANED).is_file()
    assert [row.cleaned for row in Story(tmp_path).cleaned()] == [["A"], ["B2"]]


def test_append_log_keeps_the_last_revision_of_each_paragraph(tmp_path: Path):
    story = Story(tmp_path)
    story.save_cleaned(CleanedParagraph(paragraph=1, original="b", cleaned=["B"]))
    story.save_cleaned(CleanedParagraph(paragraph=0, original="a", cleaned=["A"]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="b", cleaned=["B2"]))
    assert [row.cleaned for row in story.cleaned()] == [["A"], ["B2"]]


# Catches one stale or broken line taking down every page that reads the file, or being dropped without a word.
def test_a_line_off_schema_is_skipped_and_reported_and_a_bad_file_names_its_fix(tmp_path: Path):
    (tmp_path / CLEANED).write_text(
        '{"paragraph": 0, "original": "a", "cleaned": ["A"]}\n{"paragraph": 1}\n{"paragraph": 2, "original": "c", "cleaned": ["C"]}\n'
    )
    (tmp_path / "cast.json").write_text('{"narrator": {}}')
    story = Story(tmp_path)

    assert [row.paragraph for row in story.cleaned()] == [0, 2]
    assert len(story.skipped) == 1 and "cleaned.jsonl record 1" in story.skipped[0] and "original" in story.skipped[0]
    with pytest.raises(StoryError, match=r"cast.json doesn't match Cast.*Rerun `cast`"):
        story.cast()


# Catches a segment's change landing in the wrong source's file, or a new segment reusing an id from another source.
def test_lab_segments_are_found_by_id_across_sources(tmp_path: Path):
    lab = VoiceLab(tmp_path / "alto")
    lab.write_segments("s1", [Segment(id="s1r1", source="s1", start=0, end=7), Segment(id="s1r4", source="s1", start=8, end=15)])
    lab.write_segments("s12", [Segment(id="s12r1", source="s12", start=1, end=9)])

    lab.update_segment(lab.segment("s12r1").model_copy(update={"name": "soft laugh"}).with_membership("tender", {}))

    found = VoiceLab(tmp_path / "alto").segments("s12")
    assert [(s.id, s.label, [m.delivery for m in s.deliveries]) for s in found] == [("s12r1", "soft laugh", ["tender"])]
    assert [s.label for s in lab.segments("s1")] == ["s1r1", "s1r4"]
    assert (lab.next_segment_id("s1"), lab.next_segment_id("s12")) == ("s1r5", "s12r2")


# Catches a voice lab brought over from chatterbox losing every segment its speaker search found or scored, along with
# the deliveries filed under them.
def test_segments_from_the_retired_speaker_search_still_read(tmp_path: Path):
    lab = VoiceLab(tmp_path / "alto")
    source = tmp_path / "alto" / "lab" / "sources" / "s1"
    source.mkdir(parents=True)
    rows = [
        {"id": "s1r1", "source": "s1", "start": 0, "end": 7, "matched": "voice", "match_score": 0.81},
        {"id": "s1r2", "source": "s1", "start": 8, "end": 12, "origin": "matched", "matched": "tender", "match_score": 0.7,
         "deliveries": [{"delivery": "tender", "enabled": True, "order": 0}]},
        {"id": "s1r3", "source": "s1", "start": 13, "end": 15, "matched": None, "match_score": None},
    ]
    (source / "segments.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    found = lab.segments("s1")

    assert [(s.id, s.origin, [m.delivery for m in s.deliveries]) for s in found] == [
        ("s1r1", "suggested", []), ("s1r2", "suggested", ["tender"]), ("s1r3", "suggested", []),
    ]
    assert lab.skipped == []


# Catches a dropped delivery (whisper, shout, …) making every older script line that used it unreadable.
def test_retired_deliveries_read_as_their_nearest_kept_one(tmp_path: Path):
    spans = [{"id": f"p0s{n}", "kind": "dialogue", "source": "Hi.", "text": "Hi.", "speaker": "Holmes", "delivery": old,
              "action": "keep", "needs_review": False} for n, old in enumerate(["whisper", "shout", "scared", "amused"])]
    (tmp_path / "attributed.jsonl").write_text(json.dumps({"paragraph": 0, "spans": spans}) + "\n")
    story = Story(tmp_path)

    assert [s.delivery for s in story.attributed()[0].spans] == ["tender", "angry", "neutral", "amused"]
    assert story.skipped == []


# Catches created moving when the oldest work is rewritten, updated missing an edit or counting logs, audio, the database
# file or the kept creation time itself, or a voice's lab work not counting as an update.
def test_created_is_kept_once_and_updated_follows_the_folders_own_work(tmp_path: Path, clock):
    story = Story(tmp_path / "story")
    assert (story.created(), story.updated()) == (None, None)
    (tmp_path / "story" / "audio").mkdir(parents=True)
    original = story.path("original.txt")
    original.write_text("a")
    os.utime(original, (1000, 1000))
    clock[0] = 2000
    story.write_clean_options(CleanOptions())

    clock[0] = 9000
    created = story.created()
    os.utime(original, (3000, 3000))
    story.path("audio/0001.wav").write_text("x")
    updated = story.updated()

    assert created == 1000 and story.created() == 1000
    assert updated == 3000 and story.updated() == 3000

    voice = VoiceLab(tmp_path / "voice")
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "default.wav").write_text("x")
    os.utime(voice.path("default.wav"), (1000, 1000))
    clock[0] = 5000
    voice.add_source("take.wav", b"x")

    assert (voice.created(), voice.updated()) == (1000, 5000)


# Catches records of a question kind the pipeline stopped asking (voice, merge) warning on every page until deleted by
# hand, or a question still asked being dropped with them.
# Catches records outliving a file deleted by hand (a take's wav, a lab preview), or clearing taking records whose file
# is still there.
def test_records_naming_a_deleted_file_are_found_and_cleared_and_the_rest_kept(tmp_path: Path):
    story, lab = Story(tmp_path / "story"), VoiceLab(tmp_path / "voice")
    record = RenderRecord(chunk_id="c0", position=0, speaker="Holmes", delivery="neutral", text="Yes.", voice=None,
                          engine=ChatterboxTurbo(), take=1, attempts=[], kept=0, rendered_at="")
    kept, deleted = story.path("audio/0001_kept.wav"), story.path("audio/0002_deleted.wav")
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"wav")
    story.write_render_record(kept, record)
    story.write_render_record(deleted, record)
    (lab.path("lab/previews")).mkdir(parents=True)
    lab.path("lab/previews/here.wav").write_bytes(b"wav")
    for file in ("here.wav", "gone.wav"):
        lab.save_preview(DeliveryPreview(delivery="neutral", line="Hi.", file=file, prompt="p", made_at="2026-11-12"))

    found = [(o.collection, o.key, o.missing) for o in story.orphans() + lab.orphans()]
    cleared = story.clear_orphans() + lab.clear_orphans()

    assert found == [("audio/0002_deleted.json", None, "audio/0002_deleted.wav"),
                     ("lab/previews.jsonl", "gone.wav", "lab/previews/gone.wav")]
    assert cleared == 2 and story.orphans() == [] and lab.orphans() == []
    assert story.render_record(kept) is not None and [p.file for p in lab.previews("neutral")] == ["here.wav"]


def test_retired_question_kinds_are_dropped_without_a_warning(tmp_path: Path):
    narrator = NarratorReview().question(Cast(voice_library="", narrator=Narrator()), [("Watson", 2)], 3)
    voice = '{"status": "open", "question": {"kind": "voice", "id": "voice:Watson", "title": "", "context": "", "options": [], "default": "b", "data": {"speaker": "Watson", "voices": []}}}'
    merge = '{"status": "open", "question": {"kind": "merge", "id": "merge:Watson|John", "title": "", "context": "", "options": [], "default": "s", "data": {"first": "Watson", "second": "John"}}}'
    kept = QuestionRecord(status="open", question=narrator).model_dump_json()
    (tmp_path / "questions.jsonl").write_text("\n".join([voice, merge, kept]) + "\n")
    story = Story(tmp_path)

    assert [r.question.id for r in story.questions()] == ["narrator"]
    assert story.skipped == []
