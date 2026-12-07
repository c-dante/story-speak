import librosa
import numpy as np
import pytest
import soundfile as sf

from story_speak.audio.effects import (
    BUILT_IN, delete_effect, effect_filters, effect_named, heard_effect, load_library, save_effect, save_library, scaled, step,
    strength_problem,
)
from story_speak.audio.processing import treated, trim
from story_speak.audio.voice_changes import base_change, projected_effects
from story_speak.core.glides import ended_glides
from story_speak.core.schema import EffectLibrary, HeardEffect, VoiceChange, VoiceEffect

RATE = 24000
LIBRARY = EffectLibrary(effects=BUILT_IN)


def built_in(name: str) -> VoiceEffect:
    found = effect_named(LIBRARY, name)
    assert found is not None
    return found


def tone(path, *hz: float, seconds: float = 2.0):
    t = np.arange(int(seconds * RATE)) / RATE
    sf.write(path, sum(0.3 * np.sin(2 * np.pi * f * t) for f in hz).astype(np.float32), RATE)
    return path


def pitch_hz(wav: np.ndarray) -> float:
    f0, voiced, _ = librosa.pyin(wav, fmin=100, fmax=1000, sr=RATE)
    return float(np.nanmedian(f0[voiced]))


def band_db(wav: np.ndarray, low: float, high: float) -> float:
    spectrum = np.abs(np.fft.rfft(wav)) ** 2
    freqs = np.fft.rfftfreq(len(wav), 1 / RATE)
    return float(10 * np.log10(spectrum[(freqs >= low) & (freqs < high)].sum() + 1e-12))


def heard(source, effect: VoiceEffect, strength: float, folder) -> np.ndarray:
    return sf.read(treated(source, HeardEffect(effect=effect, strength=strength), False, folder), dtype="float32")[0]


# Catches strength not scaling a step from its neutral value (linearly, or on a log scale for a frequency), a setting
# like a corner frequency being scaled too, a signed effect's negative strength not mirroring, a value escaping its
# range, and a strength of 0 still treating the audio.
def test_strength_scales_each_setting_from_neutral_and_mirrors_for_a_signed_effect():
    shelf, cutoff, room = step("low_shelf", hz=250, gain_db=9), step("lowpass", hz=500), step("reverb", room_ms=40, amount=0.3)

    assert scaled(shelf, 0.5) == {"hz": 250, "gain_db": 4.5} and scaled(shelf, -1) == {"hz": 250, "gain_db": -9}
    assert scaled(cutoff, 0.5)["hz"] == pytest.approx((20000 * 500) ** 0.5)
    assert scaled(room, -1)["amount"] == 0
    assert effect_filters(built_in("size"), 0) == "" and "aecho" not in effect_filters(built_in("size"), -1)
    assert effect_filters(built_in("size"), 1).endswith("alimiter=limit=0.9:level=disabled")


# Catches a strength past 1 being refused for an effect whose max allows it, or allowed past the max (or below 0 for an
# effect that only runs one way), and a setting pushed past its built value escaping its transform's range.
def test_a_strength_past_1_carries_each_setting_on_up_to_the_effects_max():
    muffled = built_in("muffled").model_copy(update={"max_strength": 2.5})
    size = built_in("size").model_copy(update={"max_strength": 2})

    assert strength_problem(muffled, 2.5) == "" and strength_problem(built_in("muffled"), 1.5) != ""
    assert "from 0 to 2.5, not 3" in strength_problem(muffled, 3) and "from -2 to 2" in strength_problem(size, -2.5)
    assert scaled(step("volume", db=-5), 2) == {"db": -10}
    assert scaled(step("pitch", semitones=-12), 2) == {"semitones": -12}
    assert scaled(step("lowpass", hz=500), 2.5)["hz"] == 200


# Catches a pitch effect going the wrong way or the wrong distance, or a pitched take coming out a different length
# (the stitch's pauses would drift).
def test_the_pitch_effect_moves_the_whole_take_by_its_strength(tmp_path):
    source = tone(tmp_path / "0001_holmes_abc.wav", 220)

    up = heard(source, built_in("pitch"), 1, tmp_path / "up")
    down = heard(source, built_in("pitch"), -0.5, tmp_path / "down")

    assert len(trim(up)) == pytest.approx(2 * RATE, abs=0.1 * RATE) and len(trim(down)) == pytest.approx(2 * RATE, abs=0.1 * RATE)
    assert pitch_hz(up) == pytest.approx(220 * 2 ** (6 / 12), rel=0.03)
    assert pitch_hz(down) == pytest.approx(220 * 2 ** (-3 / 12), rel=0.03)


# Catches a big voice (size at 1) not booming, slowing or echoing, a small one (-1) not thinning or quickening, the boost
# clipping, or the pitch effect picking up any of it. Shifting moves both tones inside their bands, so only the bass
# shelf moves the low end against the highs; the echo is measured by the tail it leaves.
def test_size_booms_and_slows_going_big_and_thins_and_quickens_going_small(tmp_path):
    source = tmp_path / "0001_giant_abc.wav"
    t = np.arange(2 * RATE) / RATE
    wav = (0.45 * np.sin(2 * np.pi * 150 * t) + 0.45 * np.sin(2 * np.pi * 2000 * t)).astype(np.float32)
    sf.write(source, wav, RATE)
    tilt = lambda audio: band_db(audio, 60, 250) - band_db(audio, 1000, 3000)
    size = built_in("size")
    dry = size.model_copy(update={"steps": [s for s in size.steps if s.transform != "reverb"]})

    big = heard(source, dry, 0.5, tmp_path / "big")
    echoing = heard(source, size, 0.5, tmp_path / "echoing")
    small = heard(source, dry, -0.5, tmp_path / "small")
    deeper = heard(source, built_in("pitch"), -0.5, tmp_path / "deeper")

    assert tilt(big) - tilt(wav) > 2.5 and tilt(small) - tilt(wav) < -2.5
    assert len(trim(big)) > 1.04 * len(wav) and len(trim(small)) < 0.97 * len(wav)
    assert len(trim(deeper)) == pytest.approx(len(wav), abs=0.1 * RATE)
    assert len(echoing) > len(big) + 0.1 * RATE
    assert np.abs(big).max() < 1.0 and np.abs(echoing).max() < 1.0


# Catches the telephone effect letting through the lows and highs a phone line cuts, or robotize (built in a labelled
# side chain) failing to run or changing the take's length.
def test_telephone_cuts_to_the_voice_band_and_robotic_runs(tmp_path):
    source = tone(tmp_path / "0001_holmes_abc.wav", 120, 1000, 6000)

    phone = heard(source, built_in("telephone"), 1, tmp_path / "phone")
    robot = heard(source, VoiceEffect(name="robotize", steps=[step("robotize", amount=0.7)]), 1, tmp_path / "robot")
    assert np.abs(heard(source, built_in("robotic"), 1, tmp_path / "robotic")).max() > 0.01

    original = sf.read(source, dtype="float32")[0]
    voice_band = lambda audio: band_db(audio, 900, 1100)
    assert band_db(phone, 100, 140) - voice_band(phone) < band_db(original, 100, 140) - voice_band(original) - 10
    assert band_db(phone, 5800, 6200) - voice_band(phone) < band_db(original, 5800, 6200) - voice_band(original) - 10
    assert len(robot) == len(original) and np.abs(robot).max() > 0.01


# Catches a treated copy surviving a change to its chunk's audio (a new take, trimmed pauses) or to its effect's chain
# (an edit on the Effects page), old copies piling up, denoise alone not making a copy, or audio with nothing to do
# being copied anyway.
def test_a_treated_copy_is_remade_when_the_audio_or_the_effect_changes(tmp_path):
    source = tone(tmp_path / "0001_holmes_abc.wav", 220)
    first = treated(source, None, True, tmp_path / "heard")
    tone(source, 300, seconds=1.0)
    second = treated(source, None, True, tmp_path / "heard")
    assert second != first and not first.exists() and second != source
    assert sf.info(second).duration == pytest.approx(1.0)
    muffled = built_in("muffled")
    before = treated(source, HeardEffect(effect=muffled, strength=1), False, tmp_path / "heard")
    edited = muffled.model_copy(update={"steps": [step("lowpass", hz=900)]})

    after = treated(source, HeardEffect(effect=edited, strength=1), False, tmp_path / "heard")

    assert after != before and not before.exists()
    assert treated(source, None, False, tmp_path / "heard") == source
    assert treated(source, HeardEffect(effect=muffled, strength=0), False, tmp_path / "heard") == source


# Catches a base effect adding to a later change instead of being replaced by it, no effect going back to the base
# instead of the voice as rendered, a base missing from lines before the first change, one reaching narration or
# another speaker, and an effect gone from the library still being applied.
def test_a_base_effect_holds_from_the_start_until_a_change_replaces_it():
    order = ["p1s0", "p1s1", "p1s2", "p2s0", "p3s0", "p4s0"]
    lines = [("p1s0", "amy", "dialogue"), ("p1s1", "narrator", "narration"), ("p1s2", "jim", "dialogue"),
             ("p2s0", "amy", "dialogue"), ("p3s0", "amy", "dialogue"), ("p4s0", "amy", "dialogue")]
    changes = [VoiceChange(paragraph=2, span_id="p2s0", speaker="amy", effect="telephone", strength=0.5),
               VoiceChange(paragraph=3, span_id="p3s0", speaker="amy"),
               VoiceChange(paragraph=4, span_id="p4s0", speaker="amy", effect="deleted", strength=1)]
    bases = {"amy": base_change("amy", "aged", 1), "narrator": base_change("narrator", "size", 1)}

    effects = projected_effects(order, lines, changes, LIBRARY, bases)

    assert [(e.effect.name, e.strength) if e else None for e in effects] == [
        ("aged", 1), None, None, ("telephone", 0.5), None, None]


# Catches a narrator's voice change reaching their narration: it's for what they say aloud, so narration stays as
# rendered while their quoted lines change, and a change set on a line of narration still counts from there.
def test_a_narrators_voice_change_reaches_their_spoken_lines_but_not_their_narration():
    order = ["p1s0", "p1s1", "p2s0", "p2s1"]
    lines = [("p1s0", "narrator", "narration"), ("p1s1", "narrator", "dialogue"), ("p2s0", "narrator", "narration"),
             ("p2s1", "narrator", "dialogue")]
    changes = [VoiceChange(paragraph=1, span_id="p1s0", speaker="narrator", effect="inner", strength=1)]

    effects = projected_effects(order, lines, changes, LIBRARY)

    assert [e.effect.name if e else None for e in effects] == [None, "inner", None, "inner"]


# Catches a change applying before its moment, to another speaker, or only to its own line instead of holding until the
# speaker's next change; a change set on someone else's line (narration saying he picked up the telephone) not
# counting; and a change on a line no longer in the script still applying.
def test_a_voice_change_holds_for_its_speaker_from_its_line_until_their_next_change():
    order = ["p1s0", "p1s1", "p2s0", "p2s1", "p3s0", "p4s0"]
    lines = [(span_id, speaker, "dialogue") for span_id, speaker in [
        ("p1s0", "amy"), ("p1s1", "jim"), ("p2s0", "amy"), ("p2s1", "amy"), ("p3s0", "amy"), ("p4s0", "amy")]]
    changes = [
        VoiceChange(paragraph=1, span_id="p1s1", speaker="amy", effect="distant", strength=0.8),
        VoiceChange(paragraph=3, span_id="p3s0", speaker="amy"),
        VoiceChange(paragraph=9, span_id="p9s0", speaker="jim", effect="hall", strength=1),
    ]

    effects = projected_effects(order, lines, changes, LIBRARY)

    assert [e.strength if e else None for e in effects] == [None, None, 0.8, 0.8, None, None]


# Catches a glide jumping instead of moving through the line, being shared across lines by count instead of by length,
# not starting from the strength before it (0 on a new effect), its ending line not gliding into the end's strength, a
# glide to none not fading the effect before it out, a glide started on someone else's line never happening, a glide
# reaching past its line or its end, and a glide nothing ends yet doing anything but hold the strength before it.
def test_a_glide_moves_from_the_strength_before_it_across_its_reach():
    order = ["p0s0", "p1s0", "p2s0", "p3s0", "p4s0", "p5s0"]
    lines = [(f"p{n}s0", "Watson" if n == 1 else "Holmes", "dialogue") for n in range(6)]
    weights = [1, 1, 1, 3, 1, 1]
    changes = [VoiceChange(paragraph=1, span_id="p1s0", speaker="Holmes", glide="start"),
               VoiceChange(paragraph=4, span_id="p4s0", speaker="Holmes", effect="size", strength=1),
               VoiceChange(paragraph=5, span_id="p5s0", speaker="Holmes", glide="line")]
    held = [VoiceChange(paragraph=2, span_id="p2s0", speaker="Holmes", effect="pitch", strength=1, glide="line")]
    unended = [VoiceChange(paragraph=2, span_id="p2s0", speaker="Holmes", glide="start")]
    base = {"Holmes": base_change("Holmes", "pitch", 0.5)}

    growing = projected_effects(order, lines, changes, LIBRARY, weights=weights)
    rising = projected_effects(order, lines, held, LIBRARY, base, weights)
    waiting = projected_effects(order, lines, unended, LIBRARY, base, weights)

    ends = lambda effects: [(e.effect.name, e.strength, e.strength_end) if e else None for e in effects]
    assert ends(growing) == [None, None, ("size", 0, 0.2), ("size", 0.2, 0.8), ("size", 0.8, 1), ("size", 1, 0)]
    assert ends(rising) == [("pitch", 0.5, None), None, ("pitch", 0.5, 1), ("pitch", 1, None), ("pitch", 1, None), ("pitch", 1, None)]
    assert ends(waiting) == [("pitch", 0.5, None), None, *[("pitch", 0.5, None)] * 4]


# Catches an old until-the-next-change glide losing its strength or its reach when it becomes a start and an end: the
# end landing on the next change's line instead of the last line before it, one reaching a single line not gliding over
# it, or one on a line that's gone staying a glide.
def test_old_glides_become_a_start_and_an_end_on_their_last_line():
    lines = [(n, f"p{n}s0", "Watson" if n == 1 else "Holmes", "dialogue") for n in range(6)]
    old = [VoiceChange(paragraph=1, span_id="p1s0", speaker="Holmes", effect="size", strength=0.8, glide="next"),
           VoiceChange(paragraph=4, span_id="p4s0", speaker="Holmes", effect="pitch", strength=1, glide="next"),
           VoiceChange(paragraph=5, span_id="p5s0", speaker="Holmes"),
           VoiceChange(paragraph=9, span_id="p9s0", speaker="Holmes", effect="size", strength=1, glide="next")]

    upgraded = ended_glides(old, lines)

    assert [(c.span_id, c.effect, c.strength, c.glide) for c in upgraded] == [
        ("p1s0", "", 0, "start"), ("p3s0", "size", 0.8, ""), ("p4s0", "pitch", 1, "line"), ("p5s0", "", 0, ""),
        ("p9s0", "size", 1, "")]


# Catches a glide rendering as a jump or not at all, its schedule running in the output's time instead of the source's
# (a tempo glide would stretch by the wrong amount), and a step that can't take commands (size's room) breaking the
# render instead of blending in. Size glides without its pitch step, whose ring past a tone's end would blur its length.
def test_a_glide_renders_smoothly_in_one_pass(tmp_path):
    source = tone(tmp_path / "a.wav", 220)

    def glide(effect: VoiceEffect) -> np.ndarray:
        heard = HeardEffect(effect=effect, strength=0, strength_end=1)
        return sf.read(treated(source, heard, False, tmp_path / effect.name), dtype="float32")[0]

    size = built_in("size")
    unpitched = size.model_copy(update={"steps": [s for s in size.steps if not s.transform.startswith("pitch")]})
    rising, growing = glide(built_in("pitch")), glide(unpitched)

    quarter = len(rising) // 4
    assert pitch_hz(rising[:quarter]) == pytest.approx(220 * 2 ** (0.75 / 12), rel=0.05)
    assert pitch_hz(rising[-quarter:]) == pytest.approx(220 * 2 ** (5.25 / 12), rel=0.05)
    assert len(trim(rising)) == pytest.approx(len(sf.read(source)[0]), abs=RATE * 0.05)
    assert len(trim(growing)) / RATE == pytest.approx(-2 * np.log(0.88) / 0.12, abs=0.08)


# Catches an overlay replacing the voice effect instead of following it, two branching effects (robotize under robotize)
# clashing over their filtergraph labels, or an overlay not layering on a gliding effect.
def test_an_overlay_is_heard_after_the_voice_effect_even_when_both_branch(tmp_path):
    source = tone(tmp_path / "a.wav", 330, 6000)
    robot = VoiceEffect(name="robotize", steps=[step("robotize", amount=0.7)])
    pitch = HeardEffect(effect=built_in("pitch"), strength=1)

    def through(effect, overlay, name):
        return sf.read(treated(source, effect, False, tmp_path / name, overlay), dtype="float32")[0]

    layered = through(pitch, HeardEffect(effect=built_in("telephone"), strength=1), "layered")
    twice = through(HeardEffect(effect=robot, strength=1), HeardEffect(effect=robot, strength=1), "twice")
    gliding = through(HeardEffect(effect=built_in("pitch"), strength=0, strength_end=1), HeardEffect(effect=robot, strength=1), "glide")

    assert pitch_hz(layered) == pytest.approx(330 * 2 ** (6 / 12), rel=0.05)
    assert band_db(layered, 8300, 8700) < band_db(through(pitch, None, "plain"), 8300, 8700) - 10
    assert np.abs(twice).max() > 0.01 and np.abs(gliding).max() > 0.01


# Catches the library starting empty instead of with the built-in effects, a saved effect not being kept, a name taken
# twice, a setting out of its transform's range being saved, and a deleted effect still heard.
def test_the_library_starts_with_the_built_ins_and_refuses_bad_effects(tmp_path):
    path = tmp_path / "effects.json"
    library = load_library(path)
    walkie = VoiceEffect(name="walkie-talkie", steps=[step("highpass", hz=500), step("lowpass", hz=2800), step("overdrive", drive=0.6)])

    save_library(save_effect(library, walkie), path)
    saved = load_library(path)

    assert [e.name for e in library.effects] == [e.name for e in BUILT_IN]
    assert effect_named(saved, "walkie-talkie") == walkie
    with pytest.raises(ValueError, match="already an effect called telephone"):
        save_effect(saved, walkie.model_copy(update={"name": "telephone"}), "walkie-talkie")
    with pytest.raises(ValueError, match="Cutoff goes from 200 to 20000 Hz, not 50"):
        save_effect(saved, VoiceEffect(name="broken", steps=[step("lowpass", hz=50)]))
    assert heard_effect(delete_effect(saved, "walkie-talkie"), "walkie-talkie", 1) is None
