from story_speak.core.schema import AttributedParagraph, TextPlan
from story_speak.text.text_prep import (
    build_chunks, drop_spoken_symbols, expand_units, paragraphs_to_chunk, pluralize_number_words, rechunk,
    repair_quote_punctuation, smooth_stutters, sound_tags,
)

PLAN = TextPlan(normalizer="nemo-en", max_chars=300, sentence_pause=0.4, paragraph_pause=0.9)


def attributed(index, *spans: dict) -> AttributedParagraph:
    return AttributedParagraph.model_validate({"paragraph": index, "spans": [
        {"id": f"p{index}s{n}", "kind": "dialogue" if s["speaker"] != "narrator" else "narration", "source": s["text"],
         "needs_review": False, "action": "keep", "delivery": "neutral", "tags": [], **s}
        for n, s in enumerate(spans)
    ]})


def sentences(text: str) -> list[str]:
    return [text]


# Catches a written sound in dialogue reaching TTS as letters ("asterisk sighs asterisk", "hahaha"), a word that is also
# ordinary speech becoming a tag, narration being tagged, or a tag being matched again inside itself.
def test_sounds_written_into_dialogue_become_event_tags():
    cases = {
        "Hahaha, stop it!": "[laugh] stop it!", "*sighs* Fine.": "[sigh] Fine.", "Heh heh. Got you.": "[chuckle] Got you.",
        "Ahem. Where was I?": "[clear throat] Where was I?", "Shhh! Listen.": "[shush] Listen.", "Ugh, again?": "[groan] again?",
        "(clears her throat) Hello.": "[clear throat] Hello.", "*shush* now": "[shush] now", "Mwahaha!": "[laugh]",
        "Don't shush me, I groan at puns.": "Don't shush me, I groan at puns.", "I said he laughed.": "I said he laughed.",
    }
    paragraph = attributed(0, {"speaker": "Mary", "text": "*laughs* Okay."}, {"speaker": "narrator", "text": "*laughs* she said."})

    [dialogue, narration] = build_chunks([paragraph], sentences, PLAN)

    assert {text: sound_tags(text) for text in cases} == cases
    assert (dialogue.text, narration.text) == ("[laugh] Okay.", "*laughs* she said.")


# Catches a stutter reaching TTS, which stumbles on "H-how", or a hyphenated word that only looks like one losing its
# first part; narration is left as written.
def test_stuttered_words_in_dialogue_are_spoken_whole():
    cases = {
        "H-how did you": "How did you", "I-I don't know.": "I don't know.", "w-w-what is that?": "what is that?",
        "Wh-where are we? Th-there.": "Where are we? There.", "Y-you came.": "You came.", "S-sorry!": "Sorry!",
        "Put on a T-shirt and re-read the no-nonsense X-ray report.": "Put on a T-shirt and re-read the no-nonsense X-ray report.",
        "An A-list e-mail about a U-turn.": "An A-list e-mail about a U-turn.",
        "Pppuh..Puhhh": "Puh.. Puh", "Ssso cold. Ahhh!": "So cold. Ah!",
        "Zzz. Brrr, hmmm. Nooo. Sheesh.": "Zzz. Brrr, hmmm. Nooo. Sheesh.",
    }
    paragraph = attributed(0, {"speaker": "Mara", "text": "N-no."}, {"speaker": "narrator", "text": "N-no, she said."})

    [dialogue, narration] = build_chunks([paragraph], sentences, PLAN)

    assert {text: smooth_stutters(text) for text in cases} == cases
    assert (dialogue.text, narration.text) == ("No.", "N-no, she said.")


# Catches NeMo reading tone and emphasis marks aloud ("Sure tilde", "asterisk really asterisk"), or an approximate
# number losing its "about".
def test_tildes_and_emphasis_marks_are_not_spoken():
    cases = {"Sure~": "Sure.", "Sure~ It's fine.": "Sure. It's fine.", "Hiii~~ there": "Hiii there", "Okay~!": "Okay!",
             "It was *really* singular.": "It was really singular.",
             "It took ~5 minutes.": "It took about 5 minutes.", "~ 20 people": "about 20 people"}

    assert {text: drop_spoken_symbols(text) for text in cases} == cases


def test_chunks_merge_same_voice_skip_dropped_and_switch_on_speaker():
    paragraphs = [
        attributed(
            0,
            {"speaker": "narrator", "text": "The door opened."},
            {"speaker": "Mary", "text": "Who is it?", "delivery": "curious", "tags": ["[gasp]"]},
            {"speaker": "narrator", "text": "she whispered.", "action": "drop"},
            {"speaker": "Mary", "text": "Tom?", "delivery": "curious"},
        ),
        attributed(1, {"speaker": "narrator", "text": "Nobody answered. The wind rose."}),
    ]

    chunks = build_chunks(paragraphs, sentences, PLAN)

    assert [(c.speaker, c.delivery, c.text, c.pause_after) for c in chunks] == [
        ("narrator", "neutral", "The door opened.", 0.4),
        ("Mary", "curious", "[gasp] Who is it? Tom?", 0.9),
        ("narrator", "neutral", "Nobody answered. The wind rose.", 0.9),
    ]
    assert [[p.span_id for p in c.parts] for c in chunks] == [["p0s0"], ["p0s1", "p0s3"], ["p1s0"]]


# Catches a speaker change on one line rechunking the whole story, or a stale or removed paragraph keeping its old chunks.
def test_rechunking_redoes_only_paragraphs_whose_script_changed():
    paragraphs = [
        attributed(0, {"speaker": "narrator", "text": "The door opened."}),
        attributed(1, {"speaker": "Mary", "text": "Who is it?"}),
        attributed(2, {"speaker": "narrator", "text": "Nobody answered."}),
    ]
    first = rechunk(None, paragraphs, paragraphs_to_chunk(None, paragraphs, PLAN), lambda: sentences, PLAN)
    edited = [paragraphs[0], attributed(1, {"speaker": "Tom", "text": "Who is it?"})]

    normalized = []
    redo = paragraphs_to_chunk(first, edited, PLAN)
    second = rechunk(first, edited, redo, lambda: lambda text: normalized.append(text) or [text], PLAN)

    assert redo == [1, 2] and normalized == ["Who is it?"]
    assert [(c.paragraph, c.speaker) for c in second.chunks] == [(0, "narrator"), (1, "Tom")]
    assert second.chunks[0] is first.chunks[0]
    assert paragraphs_to_chunk(second, edited, PLAN) == []
    assert paragraphs_to_chunk(second, edited, PLAN.model_copy(update={"max_chars": 100})) == [0, 1]


# Catches a first-person narrator's quoted line merging into their narration, where it couldn't get the speaking voice.
def test_the_narrators_quoted_lines_get_their_own_chunk():
    paragraphs = [attributed(0,
        {"speaker": "narrator", "text": "I looked up."},
        {"speaker": "narrator", "kind": "dialogue", "text": "My dear Holmes!"},
        {"speaker": "narrator", "text": "He only smiled."},
    )]

    chunks = build_chunks(paragraphs, sentences, PLAN)

    assert [(c.kind, c.text) for c in chunks] == [
        ("narration", "I looked up."), ("dialogue", "My dear Holmes!"), ("narration", "He only smiled."),
    ]


def test_chunks_never_end_mid_sentence_so_tts_knows_when_to_stop():
    paragraphs = [attributed(0, {"speaker": "narrator", "text": "He smiled and said,"}, {"speaker": "Holmes", "text": "seventeen steps,"})]

    chunks = build_chunks(paragraphs, sentences, PLAN)

    assert [c.text for c in chunks] == ["He smiled and said.", "seventeen steps."]


# Catches a long span losing text when it is split, or chunks no longer saying which part of the span they hold.
def test_a_span_too_long_for_one_call_is_split_into_parts_that_rebuild_it():
    run_on = ", ".join(f"clause number {i} goes on and on" for i in range(40)) + "."
    paragraphs = [attributed(3, {"speaker": "narrator", "text": "Short."}, {"speaker": "narrator", "text": run_on})]

    chunks = build_chunks(paragraphs, sentences, PLAN.model_copy(update={"max_chars": 120}))

    assert len(chunks) > 2
    assert all(len(c.text) <= 120 for c in chunks)
    assert chunks[0].parts[0].span_id == "p3s0" and chunks[0].parts[-1].span_id == "p3s1"
    rebuilt = " ".join(p.text for c in chunks for p in c.parts if p.span_id == "p3s1")
    assert [w.strip(",.") for w in rebuilt.split()] == [w.strip(",.") for w in run_on.split()]
    assert [c.id for c in chunks][:3] == ["p3s0.0", "p3s1.0", "p3s1.1"]


def test_question_mark_moved_outside_quote_is_put_back():
    assert repair_quote_punctuation('"Do you hear that"? he whispered. "No"! she said.') == (
        '"Do you hear that?" he whispered. "No!" she said.'
    )


def test_feet_and_inches_marks_are_spelled_out():
    assert expand_units("The man was 6'2\" and the wall was 12' high.") == (
        "The man was 6 feet 2 inches and the wall was 12 feet high."
    )
    assert expand_units("A 1' gap") == "A 1 foot gap"
    assert expand_units("Back in the 1990's") == "Back in the 1990's"
    assert expand_units("It weighed 12g and ran 5 m in 3 s") == (
        "It weighed 12 grams and ran 5 meters in 3 seconds"
    )


def test_numbers_with_a_plural_s_are_plural_numbers_not_seconds():
    assert expand_units("His 20s, the 1880s, rolling 6's, in 3 s") == "His 20's, the 1880's, rolling 6's, in 3 seconds"
    assert pluralize_number_words("His twenty's, the eighteen eighty's, in his thirty's, rolling six's, one's own.") == (
        "His twenties, the eighteen eighties, in his thirties, rolling sixes, one's own."
    )


def test_metric_units_keep_the_whole_number_and_agree_in_number():
    assert expand_units("The rope is 1.5m long, the gap 1m, the drop 11m.") == (
        "The rope is 1.5 meters long, the gap 1 meter, the drop 11 meters."
    )
