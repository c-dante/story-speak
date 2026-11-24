import pytest

from story_speak.cast.reviews import SpanReview, answer_question
from story_speak.core.schema import AttributedParagraph, SegmentedParagraph, Span
from story_speak.cast.script_edits import edit_span, not_speech, resplit
from story_speak.core.store import Story


def span(span_id, kind, text, speaker, action="keep", source=None):
    return {"id": span_id, "kind": kind, "source": source or text, "text": text, "speaker": speaker,
            "delivery": "neutral", "tags": [], "action": action, "needs_review": True}


ROW = AttributedParagraph.model_validate({"paragraph": 7, "spans": [
    span("p7s0", "dialogue", "Data! I cannot make bricks without clay.", "Holmes"),
    span("p7s1", "narration", "He smiled.", "narrator", action="rewrite", source="He smiled and said,"),
]})


def test_editing_a_line_changes_speaker_or_skips_it_and_marks_it_settled():
    edited = edit_span(ROW, "p7s0", speaker="narrator", delivery="amused", skip=False)
    skipped = edit_span(ROW, "p7s1", speaker="narrator", delivery="neutral", skip=True)
    restored = edit_span(skipped, "p7s1", speaker="narrator", delivery="neutral", skip=False)

    line = edited.spans[0]
    assert (line.speaker, line.delivery, line.action, line.needs_review, line.edited) == ("narrator", "amused", "keep", False, True)
    assert skipped.spans[1].action == "drop"
    assert restored.spans[1].action == "rewrite"
    assert ROW.spans[0].speaker == "Holmes"
    with pytest.raises(ValueError, match="narrator"):
        edit_span(ROW, "p7s1", speaker="Holmes", delivery="neutral", skip=False)
    with pytest.raises(ValueError, match="Delivery"):
        edit_span(ROW, "p7s0", speaker="Holmes", delivery="furious", skip=False)


# Catches a quoted term split out as dialogue that can't be put back into the sentence around it in one step.
def test_not_speech_joins_a_dialogue_span_into_the_narration_around_it():
    row = SegmentedParagraph(paragraph=2, text='The so-called "league" disbanded. "Run," she said.', spans=[
        Span(id="p2s0", kind="narration", text="The so-called"), Span(id="p2s1", kind="dialogue", text="league"),
        Span(id="p2s2", kind="narration", text="disbanded."), Span(id="p2s3", kind="dialogue", text="Run,"),
        Span(id="p2s4", kind="narration", text="she said.")])

    edit = not_speech(row, None, "p2s1")

    assert [(s.id, s.kind, s.text) for s in edit.spans] == [
        ("p2s0", "narration", 'The so-called "league" disbanded.'),
        ("p2s3", "dialogue", "Run,"),
        ("p2s4", "narration", "she said."),
    ]
    with pytest.raises(ValueError, match="already narration"):
        not_speech(row, edit, "p2s0")

    assert [(s.kind, s.text) for s in resplit(row).spans] == [
        ("narration", 'The so-called "league" disbanded.'), ("dialogue", "Run,"), ("narration", "she said.")]


def test_answering_a_question_in_the_ui_updates_the_script_and_closes_it(tmp_path):
    story = Story(tmp_path)
    story.save_attributed(ROW)
    review = SpanReview()
    speaker_question = review.question(ROW, "p7s0", ["narrator", "unknown", "Holmes"], previous="")
    narration_question = review.question(ROW, "p7s1", ["narrator", "unknown", "Holmes"], previous="")
    story.record_question(speaker_question, "open")
    story.record_question(narration_question, "open")

    answer_question(story, speaker_question, choice="1", text="")
    with pytest.raises(ValueError, match="empty"):
        answer_question(story, narration_question, choice="e", text="  ")

    assert story.attributed()[0].spans[0].speaker == "narrator"
    assert [q.id for q in story.open_questions()] == ["span:p7s1"]
