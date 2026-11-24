from pathlib import Path

from story_speak.cast.cast_edits import merge_into
from story_speak.text.cleanup import cleanup_problems, quote_dialogue
from story_speak.cast.reviews import REVIEWS, CleanReview, NarratorReview, SpanReview, StoryFiles, settle_questions
from story_speak.core.schema import Answer, AttributedParagraph, Cast, Character, CleanedParagraph, Narrator, SpanQuestion
from story_speak.cast.script_edits import edit_span, reassign_lines
from story_speak.core.store import Story


def test_answering_a_speaker_question_relabels_only_that_span():
    row = AttributedParagraph.model_validate({
        "paragraph": 2,
        "spans": [
            {"id": "p2s0", "kind": "dialogue", "text": "Quite so!", "source": "Quite so!", "speaker": "unknown",
             "delivery": "amused", "tags": [], "action": "keep", "needs_review": True},
            {"id": "p2s1", "kind": "narration", "text": "Holmes replied.", "source": "Holmes replied.", "speaker": "narrator",
             "delivery": "neutral", "tags": [], "action": "drop", "needs_review": False},
        ],
    })
    review = SpanReview()

    question = review.question(row, "p2s0", ["narrator", "unknown", "Holmes"], previous="")
    updated = review.resolve(row, question, Answer(choice="3"))

    assert question.default == "2"
    assert (updated.spans[0].speaker, updated.spans[0].needs_review) == ("Holmes", False)
    assert updated.spans[1] == row.spans[1]
    assert row.spans[0].speaker == "unknown"


# Catches an unanswered question letting a flagged rewrite into the story: one that lost its quotes, or one cut down to
# its first sentence (a story whose quotes came through as "?" was once cut that way and kept by default).
def test_a_flagged_rewrite_defaults_to_the_original_with_its_quotes_repaired():
    review = CleanReview()
    rows = {
        "'Hush,' she said.": "Hush, she said.",
        "?You can?t see the mark from over there,? she complained. Then she had an idea and we tried it.": "You can't see",
        "He read out sixteen lines of the letter and every postscript, then held the last page to the lamp for ten seconds.": "He read out sixteen lines.",
    }

    kept = []
    for original, cleaned in rows.items():
        row = CleanedParagraph(paragraph=0, original=original, cleaned=[cleaned],
                               problems=cleanup_problems(quote_dialogue(original), [cleaned]))
        kept.append(review.resolve(row, Answer(choice=review.question(row).default)).cleaned)

    assert kept == [['"Hush," she said.'],
                    ["\"You can't see the mark from over there,\" she complained. Then she had an idea and we tried it."],
                    ["He read out sixteen lines of the letter and every postscript, then held the last page to the lamp for ten seconds."]]


def story_with_line(tmp_path: Path, speaker: str, needs_review: bool) -> Story:
    story = Story(tmp_path)
    story.write_cast(Cast(voice_library="", narrator=Narrator(), characters=[Character(name=n) for n in ("Holmes", "Sherlock", "Lestrade")]))
    story.save_attributed(AttributedParagraph.model_validate({"paragraph": 0, "spans": [
        {"id": "p0s0", "kind": "dialogue", "text": "Hi.", "source": "Hi.", "speaker": speaker, "delivery": "neutral",
         "tags": [], "action": "keep", "needs_review": needs_review},
    ]}))
    return story


# Catches a speaker question still offering a merged name and losing its score.
def test_merging_moves_the_merged_speakers_score_in_an_open_speaker_question(tmp_path: Path):
    story = story_with_line(tmp_path, "Sherlock", needs_review=True)
    [row] = story.attributed()
    scores = {"narrator": 0.1, "Holmes": 0.3, "Sherlock": 0.4, "Lestrade": 0.2}
    asked = SpanReview().question(row, "p0s0", ["narrator", "unknown", "Holmes", "Sherlock", "Lestrade"], "", scores)
    story.record_question(asked, "open")

    story.write_cast(merge_into(story.cast(), "Sherlock", "Holmes"))
    reassign_lines(story, "Sherlock", "Holmes")

    assert [o.label for o in asked.options][:2] == ["Sherlock · 40%", "Holmes · 30%"]
    settle_questions(story)
    [now] = story.open_questions()
    assert isinstance(now, SpanQuestion)
    assert now.data.speakers == ["narrator", "unknown", "Holmes", "Lestrade"]
    assert (now.options[0].label, now.default) == ("Holmes · 70%", "3")


# Catches settling close every question that took its default, since taking the default already cleared needs_review.
def test_a_defaulted_speaker_question_stays_open_until_its_line_is_edited(tmp_path: Path):
    story = story_with_line(tmp_path, "Lestrade", needs_review=False)
    [row] = story.attributed()
    story.record_question(SpanReview().question(row, "p0s0", ["narrator", "unknown", "Holmes", "Sherlock", "Lestrade"], ""), "open")

    assert settle_questions(story) == 0
    story.save_attributed(edit_span(row, "p0s0", speaker="Holmes", delivery="neutral", skip=False))
    assert settle_questions(story) == 1 and story.open_questions() == []


# Catches a question placed by its segment number instead of the original paragraph once clean has split an earlier
# paragraph, which would file it under the wrong chapter, and a kind with an option whose effect isn't described.
def test_every_question_names_its_original_paragraph_and_each_options_effect(tmp_path: Path):
    story = story_with_line(tmp_path, "Sherlock", needs_review=True)
    story.save_cleaned(CleanedParagraph(paragraph=0, original="A. B.", cleaned=["A.", "B."]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="C.", cleaned=["C."], problems=["length changed"]))
    row = AttributedParagraph.model_validate({**story.attributed()[0].model_dump(), "paragraph": 2})
    files = StoryFiles(story)
    questions = [
        CleanReview().question(story.cleaned()[1]),
        SpanReview().question(row, "p0s0", files.speakers, ""),
        NarratorReview().question(story.cast(), [("Holmes", 2)], 3),
    ]

    placed = [REVIEWS[q.kind].paragraph(files, q) for q in questions]
    effects = [REVIEWS[q.kind].effects(files, q) for q in questions]

    assert placed == [1, 1, None]
    assert all(set(e) == {o.key for o in q.options} and all(e.values()) for q, e in zip(questions, effects))
