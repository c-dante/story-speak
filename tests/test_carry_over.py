from argparse import Namespace

from story_speak.cast.attribution import speaker_lookup
from story_speak.cast.carry_over import carry_over, carry_script
from story_speak.pipeline import run_carry
from story_speak.cast.reviews import SpanReview
from story_speak.core.schema import AttributedParagraph, Cast, Character, Narrator, SegmentedParagraph, SegmentEdit, VoiceChange
from story_speak.core.store import Story

CAST = Cast(voice_library="", narrator=Narrator(), characters=[Character(name="Irene"), Character(name="Lestrade")])


def line(span_id, kind, text, speaker, **fields) -> dict:
    return {"id": span_id, "kind": kind, "source": text, "text": text, "speaker": speaker, "delivery": "neutral",
            "action": "keep", "needs_review": False, **fields}


def row(paragraph: int, *spans: dict) -> AttributedParagraph:
    return AttributedParagraph.model_validate({"paragraph": paragraph, "spans": list(spans)})


def segment(paragraph: int, *spans: tuple[str, str]) -> SegmentedParagraph:
    return SegmentedParagraph.model_validate({"paragraph": paragraph, "text": "", "spans": [
        {"id": f"p{paragraph}s{n}", "kind": kind, "text": text} for n, (kind, text) in enumerate(spans)]})


def spans_of(rows: list[AttributedParagraph]) -> dict:
    return {span.id: span for row in rows for span in row.spans}


# Catches a typo fix or a paragraph added above losing a line's speaker, delivery, sounds, skip or hand edit, or a line
# that's really new getting a guessed speaker instead of being flagged.
def test_lines_keep_their_review_through_edits_and_renumbering_and_new_lines_are_flagged():
    old = [
        row(0, line("p0s0", "dialogue", "Who is it?", "Irene", delivery="curious", tags=["[gasp]"], end_tags=["[sigh]"], edited=True),
            line("p0s1", "narration", "she asked.", "narrator", action="drop")),
        row(1, line("p1s0", "dialogue", "Just me.", "Lestrade")),
    ]
    new = [
        segment(0, ("dialogue", "Who is that?"), ("narration", "she asked.")),
        segment(1, ("narration", "A bell rang."), ("dialogue", "Hello?")),
        segment(2, ("dialogue", "Just me."), ("narration", "Lestrade said,"), ("dialogue", "It's late.")),
    ]

    carried = carry_over(old, new, {0, 1, 2}, speaker_lookup(CAST))
    spans = spans_of(carried.rows)

    fixed = spans["p0s0"]
    assert (fixed.text, fixed.source, fixed.speaker, fixed.delivery) == ("Who is that?", "Who is that?", "Irene", "curious")
    assert (fixed.tags, fixed.end_tags, fixed.edited) == (["[gasp]"], ["[sigh]"], True)
    assert spans["p0s1"].action == "drop"
    assert (spans["p2s0"].speaker, spans["p2s0"].needs_review) == ("Lestrade", False)
    assert (spans["p1s0"].speaker, spans["p1s0"].action, spans["p1s0"].needs_review) == ("narrator", "keep", False)
    assert (spans["p1s1"].speaker, spans["p1s1"].needs_review) == ("unknown", True)
    assert (spans["p2s1"].action, spans["p2s2"].speaker) == ("drop", "Lestrade")
    assert carried.moved == {"p1s0": "p2s0"}
    assert (carried.exact, carried.close, carried.new) == (2, 1, 4)


# Catches a rewrite outliving the text it was written from, or a line kept for a speaker who's left the cast.
def test_a_rewrite_of_changed_text_and_a_departed_speaker_are_flagged():
    rewritten = {**line("p0s0", "narration", "He walked in, said hi.", "narrator"), "action": "rewrite", "text": "He walked in."}
    old = [row(0, rewritten, line("p0s1", "dialogue", "Hello there.", "Gone"))]
    new = [segment(0, ("narration", "He walked in, then said hi."), ("dialogue", "Hello there.")), ]

    spans = spans_of(carry_over(old, new, {0}, speaker_lookup(CAST)).rows)

    assert (spans["p0s0"].text, spans["p0s0"].action, spans["p0s0"].needs_review) == ("He walked in, then said hi.", "keep", True)
    assert (spans["p0s1"].speaker, spans["p0s1"].needs_review) == ("unknown", True)


# Catches a hand edit on the Segments tab not reaching the script through the pass, or the review of a line it left
# alone being lost when a quote is put back into the narration around it.
def test_a_segment_edit_carries_into_the_script(tmp_path):
    story = Story(tmp_path)
    story.write_cast(CAST)
    original = segment(0, ("dialogue", "Hello there."), ("narration", "It was the"), ("dialogue", "old mill"))
    story.write_segments([original])
    story.save_attributed(row(0, line("p0s0", "dialogue", "Hello there.", "Irene", delivery="amused"),
                                line("p0s1", "narration", "It was the", "narrator"), line("p0s2", "dialogue", "old mill", "Lestrade")))
    edited = segment(0, ("dialogue", "Hello there."), ("narration", 'It was the "old mill"'))
    story.save_segment_edit(SegmentEdit(paragraph=0, based_on=original.text, spans=edited.spans))

    assert story.unattributed() == [0]
    run_carry(Namespace(work=tmp_path))

    spans = spans_of(story.attributed())
    assert story.unattributed() == [] and list(spans) == ["p0s0", "p0s1"]
    assert (spans["p0s0"].speaker, spans["p0s0"].delivery) == ("Irene", "amused")
    assert spans["p0s1"].text == 'It was the "old mill"'


# Catches two quotes merged by a clean edit losing their speaker and sound, the speech tag between them surviving, or
# carrying one paragraph touching another that also changed.
def test_carrying_one_paragraph_keeps_its_review_through_merged_quotes_and_leaves_the_rest(tmp_path):
    story = Story(tmp_path)
    story.write_cast(CAST)
    merged = row(0, line("p0s0", "narration", "Irene laughed softly.", "narrator"),
                 line("p0s1", "dialogue", "That you underestimate a woman's... WIT!", "Irene", delivery="amused", tags=["[chuckle]"]),
                 line("p0s2", "narration", "she replied.", "narrator", action="drop"),
                 line("p0s3", "dialogue", "Ta da!", "Irene", delivery="amused"),
                 line("p0s4", "narration", "And she drew the photograph from behind the panel.", "narrator"))
    other = row(1, line("p1s0", "dialogue", "Nice try.", "Lestrade"))
    for attributed in (merged, other):
        story.save_attributed(attributed)
    story.write_segments([
        segment(0, ("narration", "Irene laughed softly."), ("dialogue", "That you underestimate a woman's... wit! Tada!"),
                ("narration", "And she drew the photograph from behind the panel.")),
        segment(1, ("dialogue", "Nice try, you.")),
    ])

    summary = carry_script(story, {0})

    [first, second] = story.attributed()
    assert [s.id for s in first.spans] == ["p0s0", "p0s1", "p0s2"] and story.unattributed() == [1]
    spoken = first.spans[1]
    assert (spoken.text, spoken.speaker, spoken.delivery, spoken.tags) == (
        "That you underestimate a woman's... wit! Tada!", "Irene", "amused", ["[chuckle]"])
    assert second == other and "1 paragraph" in summary


# Catches the pass reaching for a model, leaving a paragraph that no longer exists in the script, losing the old script,
# or leaving a voice change or open speaker question pointing at a line id that moved.
def test_the_carry_pass_moves_voice_changes_and_questions_with_their_lines(tmp_path):
    story = Story(tmp_path)
    story.write_cast(CAST)
    first, second = row(0, line("p0s0", "dialogue", "Who is it?", "Irene")), row(1, line("p1s0", "dialogue", "Just me.", "Lestrade"))
    gone = row(2, line("p2s0", "narration", "The end.", "narrator"))
    for attributed in (first, second, gone):
        story.save_attributed(attributed)
    story.write_voice_changes([VoiceChange(paragraph=1, span_id="p1s0", speaker="Lestrade", effect="telephone", strength=1)])
    scores = {"Irene": 0.3, "Lestrade": 0.6}
    story.record_question(SpanReview().question(second, "p1s0", ["narrator", "unknown", "Irene", "Lestrade"], "", scores), "open")
    story.write_segments([segment(0, ("narration", "A bell rang.")), segment(1, ("dialogue", "Who is it?")),
                          segment(2, ("dialogue", "Just me."))])

    run_carry(Namespace(work=tmp_path))

    assert [(r.paragraph, [s.id for s in r.spans]) for r in story.attributed()] == [(0, ["p0s0"]), (1, ["p1s0"]), (2, ["p2s0"])]
    assert spans_of(story.attributed())["p2s0"].speaker == "Lestrade" and story.unattributed() == []
    [change] = story.voice_changes()
    assert (change.span_id, change.paragraph) == ("p2s0", 2)
    [question] = story.open_questions()
    assert (question.id, question.data.span, question.data.paragraph, question.data.scores) == ("span:p2s0", "p2s0", 2, scores)
    assert "The end." in [s.text for kept in story.attributed_copy("before-carry") for s in kept.spans]
