from story_speak.cast.attribution import CAST_STYLES, apply_labels, cast_prompt, build_cast, merge_cast, narrator_candidates, speaker_lookup, speaking_characters
from story_speak.cast.reviews import NarratorReview
from story_speak.core.schema import Answer, AttributedParagraph, Cast, Character, Narrator, SegmentedParagraph, TextPlan
from story_speak.text.segment import split_spans
from story_speak.text.text_prep import build_chunks


def cast_of(*characters: tuple[str, list[str]]) -> Cast:
    return Cast(voice_library="", narrator=Narrator(), characters=[Character(name=n, aliases=a) for n, a in characters])


CAST = cast_of(("Irene Adler", ["Irene"]))
HOLMES_CAST = cast_of(("Holmes", []))


def paragraph(index, *spans: tuple[str, str]) -> SegmentedParagraph:
    return SegmentedParagraph.model_validate({
        "paragraph": index, "text": "",
        "spans": [{"id": f"p{index}s{n}", "kind": kind, "text": text} for n, (kind, text) in enumerate(spans)],
    })


def label(span_id, speaker="narrator", delivery="neutral", action="keep", rewrite="", tags=()):
    return {"id": span_id, "speaker": speaker, "delivery": delivery, "tags": list(tags), "action": action, "rewrite": rewrite}


# Catches the model silently cutting or rewording story narration: only a short speech tag drops without asking.
def test_models_narration_edits_wait_as_suggestions_unless_dropping_a_speech_tag():
    scene = paragraph(0, ("dialogue", "Fire!"), ("narration", "Irene cried, pulling him toward the door."),
                      ("narration", "Smoke rolled across the room where they had stood a moment before."),
                      ("dialogue", "Stay low."), ("narration", "whispered Godfrey softly."))
    labels = [
        label("p0s0", speaker="irene", delivery="commanding", tags=["[gasp]"]),
        label("p0s1", action="rewrite", rewrite="She pulled him  toward the door."),
        label("p0s2", action="drop"),
        label("p0s3", speaker="irene"),
        label("p0s4", action="drop"),
    ]

    spans = apply_labels(scene, labels, speaker_lookup(CAST)).spans

    assert [(s.speaker, s.action, s.text, s.suggested, s.needs_review) for s in spans] == [
        ("Irene Adler", "keep", "Fire!", None, False),
        ("narrator", "keep", "Irene cried, pulling him toward the door.", "She pulled him toward the door.", True),
        ("narrator", "keep", "Smoke rolled across the room where they had stood a moment before.", "", True),
        ("Irene Adler", "keep", "Stay low.", None, False),
        ("narrator", "drop", "whispered Godfrey softly.", None, False),
    ]
    assert spans[0].tags == ["[gasp]"]


def two_spans(index, narration, dialogue, narration_first=True):
    spans = [("narration", narration), ("dialogue", dialogue)]
    return paragraph(index, *(spans if narration_first else spans[::-1]))


def resolved(segmented, labels, cast=HOLMES_CAST):
    return [(s.speaker, s.action, s.text, s.needs_review) for s in apply_labels(segmented, labels, speaker_lookup(cast)).spans]


def test_explicit_attribution_in_the_text_overrides_the_models_guess():
    i_said = two_spans(2, "I said,", "My dear Holmes, this is too much. You would certainly have been burned!")
    he_asked = two_spans(1, "He asked me,", "What's wrong?")
    smiled = two_spans(6, "He smiled and said,", "You know my methods, Watson.")
    replied = two_spans(9, "Holmes replied.", "Quite so!", narration_first=False)

    assert resolved(i_said, [label("p2s0", action="drop"), label("p2s1", speaker="Holmes", delivery="amused")]) == [
        ("narrator", "drop", "I said,", False),
        ("narrator", "keep", "My dear Holmes, this is too much. You would certainly have been burned!", False),
    ]
    assert resolved(he_asked, [label("p1s0", action="keep"), label("p1s1", speaker="narrator")]) == [
        ("narrator", "drop", "He asked me,", False),
        ("Holmes", "keep", "What's wrong?", False),
    ]
    assert resolved(smiled, [label("p6s0", action="rewrite", rewrite="He smiled and said,"), label("p6s1", speaker="Holmes")]) == [
        ("narrator", "rewrite", "He smiled.", False),
        ("Holmes", "keep", "You know my methods, Watson.", False),
    ]
    assert resolved(replied, [label("p9s0", speaker="narrator"), label("p9s1", action="keep")]) == [
        ("Holmes", "keep", "Quite so!", False),
        ("narrator", "drop", "Holmes replied.", False),
    ]


# Catches a story that writes "Then Holmes said:" on its own line keeping the tag in the narration, and its quote losing
# the speaker the tag names; a lead-in not followed by a quote stays as written.
def test_a_lead_in_tag_before_a_quote_is_dropped_and_names_its_speaker_across_paragraphs():
    lookup = speaker_lookup(HOLMES_CAST)
    joined = two_spans(0, "Then Holmes said:", "You have been in Afghanistan.")
    lead, quote = paragraph(1, ("narration", "He sat down. Then Holmes said:")), paragraph(2, ("dialogue", "I perceive it."))
    mine, reply = paragraph(3, ("narration", "And so I said:")), paragraph(4, ("dialogue", "How?"))
    no_quote = paragraph(5, ("narration", "Holmes said:"))
    after = paragraph(6, ("narration", "Nothing more."))

    def row(p, before=None, following=None):
        labels = [label(s.id) for s in p.spans]
        return [(s.speaker, s.action, s.text) for s in apply_labels(p, labels, lookup, before, following).spans]

    assert row(joined) == [("narrator", "drop", "Then Holmes said:"), ("Holmes", "keep", "You have been in Afghanistan.")]
    assert row(lead, following=quote) == [("narrator", "rewrite", "He sat down.")]
    assert row(quote, before=lead) == [("Holmes", "keep", "I perceive it.")]
    assert row(mine, following=reply) == [("narrator", "drop", "And so I said:")]
    assert row(reply, before=mine) == [("narrator", "keep", "How?")]
    assert row(no_quote, following=after) == [("narrator", "keep", "Holmes said:")]


# Catches colon-led tags inside a paragraph being read aloud: an opening word ("Instead,"), a manner phrase before the
# colon ("in a low, dry voice:") or a verb like "interrupted" hiding the tag, or ordinary narration after a quote being cut.
def test_colon_led_tags_with_openers_and_manner_phrases_are_dropped():
    lookup = speaker_lookup(HOLMES_CAST)
    texts = [
        'Instead, Holmes whispered: "Not a word to the landlady." And I was glad to be out of the cold.',
        'Then he spoke in a low, dry voice: "You have been in Afghanistan, I perceive." Then I interrupted: '
        '"How on earth did you know that?" Then he continued, "Never mind."',
    ]

    def row(text):
        segmented = SegmentedParagraph(paragraph=0, text=text, spans=split_spans(text, 0))
        labels = [label(s.id) for s in segmented.spans]
        return [(s.speaker, s.action, s.text) for s in apply_labels(segmented, labels, lookup).spans]

    assert row(texts[0]) == [
        ("narrator", "drop", "Instead, Holmes whispered:"), ("Holmes", "keep", "Not a word to the landlady."),
        ("narrator", "keep", "And I was glad to be out of the cold."),
    ]
    assert row(texts[1]) == [
        ("narrator", "drop", "Then he spoke in a low, dry voice:"), ("Holmes", "keep", "You have been in Afghanistan, I perceive."),
        ("narrator", "drop", "Then I interrupted:"), ("narrator", "keep", "How on earth did you know that?"),
        ("narrator", "drop", "Then he continued,"), ("Holmes", "keep", "Never mind."),
    ]


def test_pronoun_speaker_with_several_characters_is_flagged_instead_of_given_to_the_narrator():
    he_asked = two_spans(1, "He asked,", "What's wrong?")

    assert resolved(he_asked, [label("p1s0", action="drop"), label("p1s1", speaker="narrator")], cast_of(("Holmes", []), ("Lestrade", []))) == [
        ("narrator", "drop", "He asked,", False),
        ("unknown", "keep", "What's wrong?", True),
    ]


def test_bad_or_missing_labels_fall_back_safely_and_are_flagged():
    unclear = paragraph(4, ("dialogue", "Who's there?"), ("narration", "Nobody answered."), ("narration", "The wind rose."))
    labels = [
        label("p4s0", speaker="Moriarty", action="drop", delivery="furious", tags=["[yodel]"]),
        label("p4s1", speaker="Irene", action="rewrite", rewrite=" "),
    ]

    spans = apply_labels(unclear, labels, speaker_lookup(CAST)).spans

    assert [(s.speaker, s.delivery, s.action, s.text, s.needs_review) for s in spans] == [
        ("unknown", "neutral", "keep", "Who's there?", True),
        ("narrator", "neutral", "keep", "Nobody answered.", True),
        ("narrator", "neutral", "keep", "The wind rose.", True),
    ]
    assert spans[0].tags == []


# Catches stories saved while dramatize existed failing to load: their spans all carry a "generated" field.
def test_spans_saved_with_the_retired_generated_field_still_load_and_attribute():
    saved = SegmentedParagraph.model_validate({"paragraph": 1, "text": "", "spans": [
        {"id": "p1s0", "kind": "dialogue", "text": "What do you mean?", "generated": False},
        {"id": "p1s1", "kind": "narration", "text": "he asked.", "generated": True},
    ]})

    row = apply_labels(saved, [label("p1s0", speaker="narrator"), label("p1s1")], speaker_lookup(HOLMES_CAST))
    reloaded = AttributedParagraph.model_validate_json(row.model_dump_json().replace('"edited":false', '"edited":false,"generated":true'))

    assert [(s.speaker, s.action) for s in reloaded.spans] == [("Holmes", "keep"), ("narrator", "drop")]


# Catches a tag on narration ("…and she gasped" tagged [gasp]) reaching TTS mid-chunk, where Turbo renders it as dead air.
def test_event_tags_are_kept_for_dialogue_and_dropped_from_narration():
    gasped = paragraph(3, ("dialogue", "You must hide the photograph!"), ("narration", "I told her. She turned around and she gasped."))

    spans = apply_labels(gasped, [label("p3s0", tags=["[sigh]"]), label("p3s1", tags=["[gasp]"])], speaker_lookup(HOLMES_CAST)).spans

    assert [s.tags for s in spans] == [["[sigh]"], []]


# Catches a sound the narration gives a speaker ("Mary giggled.") being dropped with the tag, or spoken as narration,
# instead of becoming an event tag at the side of the line it sits on.
def test_a_sound_beside_a_line_becomes_its_event_tag():
    mary = cast_of(("Mary", []))
    giggled = paragraph(4, ("narration", "Mary giggled."), ("dialogue", "No need to worry about that!"),
                        ("narration", "she said."), ("dialogue", "Hosmer will write to me again."))
    sighed = paragraph(5, ("dialogue", "Fine,"), ("narration", "Mary sighed,"), ("dialogue", "you win."),
                       ("dialogue", "Stop it!"), ("narration", "Mary laughed."))
    labels = [label(f"p{p}s{n}", speaker="Mary") for p in (4, 5) for n in range(5)]

    rows = [apply_labels(p, labels, speaker_lookup(mary)) for p in (giggled, sighed)]
    chunks = build_chunks(rows, lambda text: [text], TextPlan(normalizer="nemo-en", max_chars=300, sentence_pause=0.4,
                                                              paragraph_pause=0.9))

    assert [s.action for row in rows for s in row.spans if s.kind == "narration"] == ["drop"] * 4
    assert [c.text for c in chunks] == [
        "[chuckle] No need to worry about that! Hosmer will write to me again.",
        "Fine, [sigh] you win. Stop it! [laugh]",
    ]


# Catches the narrator absorbing characters on a guess: it's asked, defaults to unnamed, and naming it folds in one person.
def test_the_narrator_is_asked_and_naming_it_folds_in_only_that_character():
    found = [
        {"name": "Watson", "aliases": ["Dr. Watson"], "description": "the narrator"},
        {"name": "Irene", "aliases": ["Adler"], "description": "the woman"},
        {"name": "The Narrator", "aliases": ["Doctor"], "description": ""},
    ]
    cast = build_cast(found, voice_library="../voices")
    candidates = narrator_candidates(["", "Watson", "watson", "Irene", "I", "narrator"])
    review = NarratorReview()
    question = review.question(cast, candidates, excerpts=6)

    assert cast.narrator.names == [] and [c.name for c in cast.characters] == ["Watson", "Irene"]
    assert candidates == [("Watson", 2), ("Irene", 1)]
    assert question.default == "u" and review.resolve(cast, question, Answer(choice="u")) == cast
    named = review.resolve(cast, question, Answer(choice="1"))
    assert named.narrator.names == ["Watson", "Dr. Watson"]
    assert [c.name for c in named.characters] == ["Irene"]
    assert (speaker_lookup(named)["watson"], speaker_lookup(named)["adler"]) == ("narrator", "Irene")


# Catches places and people only talked about joining the cast: a character must quote a line the excerpt has them say.
# Also catches a character losing the paragraph they were found in, or a later window's paragraph replacing an earlier one.
def test_cast_keeps_only_characters_whose_quoted_line_is_in_the_excerpt():
    window = [SegmentedParagraph(paragraph=4, text="", spans=split_spans("“Like Sisyphus,” Steve said, “I’m back in the basement.” A guy waved.", 4)),
              SegmentedParagraph(paragraph=5, text="", spans=split_spans("“Dinner’s ready!” Mom called.", 5))]
    found = [
        {"name": "Steve", "aliases": [], "description": "", "line": "I'm back in the  basement"},
        {"name": "Mom", "aliases": [], "description": "", "line": "dinner's ready"},
        {"name": "A basement", "aliases": ["A basement"], "description": "Steve's lab", "line": ""},
        {"name": "Sisyphus", "aliases": [], "description": "", "line": "Steve said"},
        {"name": "A guy", "aliases": [], "description": "", "line": "A guy waved."},
    ]
    speaking = speaking_characters(found, window)
    later = {"name": "Steve", "aliases": ["Stevie"], "description": "", "line": "", "paragraph": 9}

    assert [(c["name"], c["paragraph"]) for c in speaking] == [("Steve", 4), ("Mom", 5)]
    assert [(c.name, c.found_in) for c in merge_cast([*speaking, later])] == [("Steve", 4), ("Mom", 5)]


# Catches a later window renaming someone found earlier: it's shown who's known and reusing the name merges the aliases.
def test_later_windows_see_the_cast_so_far_and_reusing_a_name_adds_aliases():
    first = [{"name": "Steven Harlan", "aliases": ["Steve"], "description": "Lanky. Curious.", "line": ""}]
    later = [{"name": "Steven Harlan", "aliases": ["Mr. Harlan"], "description": "", "line": ""}]

    prompt = cast_prompt("“Hi,” said Mr. Harlan.", merge_cast(first))

    assert "Steven Harlan (also Steve): Lanky. Curious." in prompt and prompt.endswith("Excerpt:\n\n“Hi,” said Mr. Harlan.")
    assert cast_prompt("text", []) == "Excerpt:\n\ntext"
    assert [(c.name, c.aliases) for c in merge_cast(first + later)] == [("Steven Harlan", ["Steve", "Mr. Harlan"])]


# Catches "Steve and the chemistry set" style entries becoming characters of their own.
def test_joined_names_keep_only_the_first_person():
    found = [
        {"name": "Steve and the chemistry set", "aliases": ["Steve & Mom", "Stevie"], "description": "", "line": ""},
        {"name": "Steve", "aliases": ["Steven Harlan"], "description": "Lanky.", "line": ""},
    ]

    assert [(c.name, c.aliases, c.description) for c in merge_cast(found)] == [("Steve", ["Stevie", "Steven Harlan"], "Lanky.")]


# Catches characters being merged on a shared alias (chains of "the doctor" or "the girl" swallowed whole casts).
def test_windows_merge_only_on_the_same_name():
    windows = [
        {"name": "Mary", "aliases": [], "description": "a typist"},
        {"name": "Hosmer", "aliases": ["Mr. Angel"], "description": "her fiancé"},
        {"name": "Mary Sutherland", "aliases": ["Mary", "Miss Sutherland"], "description": "a young woman"},
        {"name": "mary", "aliases": ["Molly"], "description": ""},
        {"name": "Al", "aliases": ["the boy"], "description": ""},
        {"name": "Jo", "aliases": ["the boy"], "description": ""},
    ]

    cast = merge_cast(windows)

    assert [(c.name, c.aliases) for c in cast] == [
        ("Mary", ["Molly"]), ("Hosmer", ["Mr. Angel"]), ("Mary Sutherland", ["Mary", "Miss Sutherland"]),
        ("Al", ["the boy"]), ("Jo", ["the boy"]),
    ]


# Catches paragraph-sized aliases and one-off pet names reaching speaker lookup, or the strict rules leaking into loose.
def test_strict_cast_style_keeps_short_aliases_the_story_repeats_and_loose_keeps_all():
    aliases = ["dearest", "Moll", "Molly", "she who typed the letters at night", "Mol"]
    found = [{"name": "Mary", "aliases": aliases, "description": ""}]
    story_text = "Molly ran. MOLLY stopped.\n\n“Hello, dearest,” Moll said. Moll and Moll waved. Mollyanne and Mollie left."

    strict = build_cast(found, "../voices", CAST_STYLES["strict"], story_text)
    loose = build_cast(found, "../voices", CAST_STYLES["loose"], story_text)

    assert strict.characters[0].aliases == ["Moll", "Molly"]
    assert loose.characters[0].aliases == aliases
