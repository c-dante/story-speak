import pytest

from story_speak.cast.attribution import describe_cast
from story_speak.cast.cast_edits import add_character, copy_cast, fold_into_narrator, merge_into, parse_sampling, remove_character, update_speaker
from story_speak.core.schema import AttributedParagraph, Cast, Character, Narrator, SamplingOverride
from story_speak.cast.script_edits import rename_speaker

CAST = Cast.model_validate({
    "voice_library": "../../voices",
    "narrator": {"names": [], "voice": "warm-narrator"},
    "characters": [
        {"name": "Watson", "aliases": ["John Watson"], "description": "the narrator", "voice": None},
        {"name": "Irene", "aliases": [], "description": "an old acquaintance", "voice": "bright-alto"},
    ],
})


# Catches a character folded into the narrator losing their description (the narrator is that character, and the Lab
# and every prompt describing the cast need to know who they are), or replacing one the narrator already has.
def test_folding_a_character_into_the_narrator_keeps_names_description_and_narrator_voice():
    cast = fold_into_narrator(CAST, "Watson")

    assert cast.narrator == Narrator(names=["Watson", "John Watson"], voice="warm-narrator", description="the narrator")
    assert [c.name for c in cast.characters] == ["Irene"]
    assert [c.name for c in CAST.characters] == ["Watson", "Irene"]
    described = CAST.model_copy(update={"narrator": Narrator(description="an army doctor")})
    assert fold_into_narrator(described, "Watson").narrator.description == "an army doctor"
    assert '- narrator: the first-person narrator ("I"), also called Watson, John Watson: the narrator' in describe_cast(cast)


def test_updating_speakers_sets_voice_and_names_without_duplicating_the_name():
    steadier = parse_sampling({"temperature": " 0.4 ", "top_p": "", "top_k": "200", "repetition_penalty": ""})
    cast = update_speaker(CAST, "Irene", voice=None, aliases="Adler, Irene, , Miss A", description=" an old acquaintance ", sampling=steadier)
    cast = update_speaker(cast, "narrator", voice="calm-baritone", aliases="Watson", description=" an army doctor ", sampling=parse_sampling({}))

    irene = cast.characters[1]
    assert (irene.voice, irene.aliases, irene.description) == (None, ["Adler", "Miss A"], "an old acquaintance")
    assert irene.sampling == SamplingOverride(temperature=0.4, top_k=200)
    assert cast.narrator == Narrator(names=["Watson"], voice="calm-baritone", description="an army doctor")
    assert [c.name for c in remove_character(cast, "Watson").characters] == ["Irene"]


# Catches a merge losing the merged character's names, keeping the wrong entry, or leaving their lines with no cast member.
def test_merging_a_character_keeps_the_target_and_moves_names_and_lines():
    cast = CAST.model_copy(update={"characters": [*CAST.characters, Character(name="The Woman", aliases=["the lady", "Irene"])]})
    script = [
        AttributedParagraph.model_validate({"paragraph": index, "spans": [{
            "id": f"p{index}s0", "kind": kind, "source": "Hi.", "text": "Hi.", "speaker": speaker, "delivery": "neutral",
            "action": "keep", "needs_review": False,
        }]})
        for index, (kind, speaker) in enumerate([("dialogue", "The Woman"), ("narration", "narrator")])
    ]

    merged = merge_into(cast, "The Woman", "Irene")
    moved = rename_speaker(script, "The Woman", "Irene")

    assert [(c.name, c.aliases, c.voice) for c in merged.characters] == [
        ("Watson", ["John Watson"], None), ("Irene", ["The Woman", "the lady"], "bright-alto"),
    ]
    assert [(row.paragraph, row.spans[0].speaker) for row in moved] == [(0, "Irene")]
    assert script[0].spans[0].speaker == "The Woman"
    with pytest.raises(ValueError, match="Pick another character"):
        merge_into(cast, "Irene", "Irene")


# Catches a missed character not being addable, or an added one taking a name someone already goes by.
def test_adding_a_character_refuses_names_already_in_use():
    cast = add_character(CAST, " The  Woman ", "the lady, The Woman", " in the doorway ", voice=None)

    assert (cast.characters[-1].name, cast.characters[-1].aliases, cast.characters[-1].description) == (
        "The Woman", ["the lady"], "in the doorway",
    )
    with pytest.raises(ValueError, match="Watson already goes by"):
        add_character(CAST, "Dr. Watson", "john watson", "", voice=None)
    with pytest.raises(ValueError, match="narrator already goes by"):
        add_character(CAST, "Narrator", "", "", voice=None)
    with pytest.raises(ValueError, match="Type the character's name"):
        add_character(CAST, "  ", "", "", voice=None)


# Catches an out-of-range or mistyped value being saved, or the error not saying what the field takes.
def test_a_bad_sampling_value_names_the_field_and_its_range():
    with pytest.raises(ValueError, match="top p must be above 0, at most 1"):
        parse_sampling({"top_p": "1.5"})
    with pytest.raises(ValueError, match="top k must be a whole number"):
        parse_sampling({"top_k": "lots"})


# Catches part two losing its own characters or its script's speaker names when part one's cast is copied over it:
# matches keep part two's name and take part one's voice and settings, the rest of part one is added without part one's
# paragraph numbers.
def test_copying_a_cast_matches_by_any_name_keeps_unmatched_and_adds_the_rest():
    part_one = CAST.model_copy(update={"characters": [
        *CAST.characters,
        Character(name="Mrs. Hudson", description="the landlady", voice="gravel", sampling=SamplingOverride(temperature=0.6),
                  found_in=12),
    ]})
    part_two = Cast.model_validate({
        "voice_library": "../voices",
        "narrator": {"names": ["Watson"], "description": ""},
        "characters": [
            {"name": "Adler", "aliases": ["Irene"], "description": "", "voice": None},
            {"name": "Lestrade", "description": "the inspector", "voice": "soft"},
        ],
    })

    cast = copy_cast(part_two, part_one, "../../voices")

    assert cast.voice_library == "../../voices"
    assert cast.narrator.voice == "warm-narrator" and cast.narrator.names == ["Watson"]
    adler, lestrade, hudson = cast.characters
    assert (adler.name, adler.aliases, adler.voice, adler.description) == ("Adler", ["Irene"], "bright-alto", "an old acquaintance")
    assert lestrade.voice == "soft"
    assert (hudson.name, hudson.voice, hudson.sampling.temperature, hudson.found_in) == ("Mrs. Hudson", "gravel", 0.6, None)
    assert "Watson" not in [c.name for c in cast.characters]
    fresh = copy_cast(None, part_one, "x").characters
    assert [c.model_copy(update={"found_in": None}) for c in part_one.characters] == fresh
