from story_speak.core.schema import Cast, VoiceProfile
from story_speak.core.store import VoiceLab
from story_speak.audio.voices import library_voices, missing_voices, resolve_voice


def make_library(root, voices):
    for name, deliveries in voices.items():
        (root / name).mkdir(parents=True)
        for delivery in deliveries:
            (root / name / f"{delivery}.wav").write_bytes(b"")
    (root / "notes-only").mkdir()
    (root / "notes-only" / "notes.md").write_text("no clip yet")
    (root.parent / "work").mkdir()


def cast_with(holmes_voice, narrator_voice=None) -> Cast:
    return Cast.model_validate({
        "voice_library": "../voices",
        "narrator": {"names": [], "voice": narrator_voice},
        "characters": [{"name": "Holmes", "voice": holmes_voice}, {"name": "Tom", "voice": None}],
    })


def test_missing_delivery_falls_back_to_nearest_clip_in_the_voice_folder(tmp_path):
    make_library(tmp_path / "voices", {"alto": ["default", "tender", "angry"]})
    work = tmp_path / "work"
    cast = cast_with("alto")

    resolved = [resolve_voice(cast, work, "Holmes", delivery, "dialogue") for delivery in ("flirty", "commanding", "amused")]

    assert [(r.used, r.clip.name if r.clip else None) for r in resolved] == [
        ("tender", "tender.wav"),
        ("angry", "angry.wav"),
        ("default", "default.wav"),
    ]


# Catches a delivery disabled in the voice's lab still being rendered from its clip on disk, or disabling it skipping
# past its nearest neighbour.
def test_a_disabled_delivery_renders_from_its_nearest_neighbour_even_with_a_clip(tmp_path):
    make_library(tmp_path / "voices", {"alto": ["default", "tender", "angry", "flirty"]})
    VoiceLab(tmp_path / "voices" / "alto").save_profile(VoiceProfile(disabled=["flirty", "angry"]))
    cast = cast_with("alto")

    resolved = [resolve_voice(cast, tmp_path / "work", "Holmes", d, "dialogue") for d in ("flirty", "commanding", "tender")]

    assert [r.used for r in resolved] == ["tender", "default", "tender"]


def test_unassigned_speakers_use_built_in_voice_and_unknown_speaks_as_narrator(tmp_path):
    make_library(tmp_path / "voices", {"alto": ["default"]})
    cast = cast_with("alto")

    tom = resolve_voice(cast, tmp_path / "work", "Tom", "angry", "dialogue")
    stranger = resolve_voice(cast, tmp_path / "work", "unknown", "neutral", "dialogue")

    assert (tom.used, tom.clip) == ("built-in", None)
    assert (stranger.speaker, stranger.clip) == ("narrator", None)


# Catches a first-person narrator's quoted lines being read in the narration voice, or an unknown speaker taking the
# narrator's speaking voice.
def test_the_narrators_own_quoted_lines_use_their_speaking_voice(tmp_path):
    make_library(tmp_path / "voices", {"alto": ["default"], "baritone": ["default", "tender"]})
    cast = cast_with(None, narrator_voice="alto")
    cast.narrator.dialogue_voice = "baritone"
    work = tmp_path / "work"

    narration = resolve_voice(cast, work, "narrator", "tender", "narration")
    speaking = resolve_voice(cast, work, "narrator", "tender", "dialogue")
    stranger = resolve_voice(cast, work, "unknown", "neutral", "dialogue")

    assert [r.clip.parent.name if r.clip else None for r in (narration, speaking, stranger)] == ["alto", "baritone", "alto"]
    assert speaking.used == "tender"
    cast.narrator.dialogue_voice = "notes-only"
    assert missing_voices(cast, work) == ["narrator speaking -> notes-only (no default.wav)"]


def test_library_lists_only_voices_with_a_default_clip_and_flags_missing_ones(tmp_path):
    make_library(tmp_path / "voices", {"alto": ["default"], "baritone": ["default", "tender"]})

    assert library_voices(tmp_path / "voices") == ["alto", "baritone"]
    assert missing_voices(cast_with("alto", narrator_voice="notes-only"), tmp_path / "work") == [
        "narrator -> notes-only (no default.wav)"
    ]
