import numpy as np
import pytest
import soundfile as sf

from story_speak.audio.asr import word_mismatches
from story_speak.audio.processing import implausible_duration
from story_speak.audio.render import (
    StoryRenderer, chunk_states, dismiss_mismatches, recheck_takes, format_chunk_numbers, parse_chunk_numbers, parse_sound_alikes, parse_word_pairs,
    trim_chunk_pauses,
)
from story_speak.core.schema import (
    AUDIO, ENGINE_TEXT_PLANS, Cast, Character, ChatterboxTurbo, Chunk, ChunkPart, ChunkPlan, Narrator, Pronunciations, RenderRecord,
    Sampling, SamplingOverride,
)
from story_speak.core.store import Story


class RunawayThenFine:
    """Fake Chatterbox service: the first take runs on for 30 s, the rest are a normal 2 s."""

    def __init__(self):
        self.calls = []

    def synthesize(self, text, voice, continue_from, seed, sampling):
        self.calls.append((text, continue_from, seed, sampling))
        seconds = 30 if len(self.calls) == 1 else 2
        return np.random.default_rng(seed).uniform(-0.5, 0.5, seconds * 24000).astype("float32"), 24000


# Hears the line wrong on the first takes it's given, like Chatterbox saying "knotted" for "noticed".
def mishears(times: int):
    heard = []

    def check(wav, sample_rate, text):
        heard.append(text)
        if len(heard) <= times:
            return text.replace("noticed", "knotted"), word_mismatches(text, text.replace("noticed", "knotted"))
        return text, []

    return check


def chunk(speaker: str, text: str, span_id: str = "p0s0") -> Chunk:
    return Chunk(id=f"{span_id}.0", paragraph=0, speaker=speaker, delivery="neutral", kind="narration",
                 parts=[ChunkPart(span_id=span_id, text=text)], pause_after=0.4)


def test_render_records_what_was_sent_and_each_attempt_beside_the_wav(tmp_path):
    story = Story(tmp_path)
    line = chunk("Holmes", "Hello there, this is a test line.")

    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed")).render(RunawayThenFine(), [line], [None])

    record = story.render_record(path)
    assert record is not None
    assert (record.chunk_id, record.text, record.speaker, record.voice, record.engine.continuity) == (
        "p0s0.0", line.text, "Holmes", None, "fixed"
    )
    assert [a.plausible for a in record.attempts] == [False, True]
    assert [a.continue_from for a in record.attempts] == [None, None]
    assert record.attempts[0].seconds == 30.0
    assert record.kept == 1
    assert story.render_settings() == ChatterboxTurbo(continuity="fixed")


# Catches a take that said a word wrong being kept as if it were fine, or the sampling settings never reaching Chatterbox.
def test_a_take_that_says_a_word_wrong_is_retried_and_the_best_take_kept(tmp_path):
    story = Story(tmp_path)
    line = chunk("Holmes", "I confess I had not noticed the scratches.")
    client = RunawayThenFine()
    settings = ChatterboxTurbo(continuity="fixed", sampling=Sampling(temperature=0.5))

    [path] = StoryRenderer(story, settings, mishears(times=2)).render(client, [line], [None])

    record = story.render_record(path)
    assert record is not None
    assert [(a.plausible, a.mismatches) for a in record.attempts] == [
        (False, ["noticed → knotted"]), (False, ["noticed → knotted"]), (True, []),
    ]
    assert record.kept == 2 and record.attempts[2].heard == line.text
    assert {sampling.temperature for _, _, _, sampling in client.calls} == {0.5}


def test_when_every_take_says_a_word_wrong_the_chunk_shows_as_broken(tmp_path):
    from story_speak.web.views import kept_take

    story = Story(tmp_path)
    line = chunk("Holmes", "I confess I had not noticed the scratches.")

    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), mishears(times=3)).render(RunawayThenFine(), [line], [None])

    record = story.render_record(path)
    take = kept_take(story, path)
    assert record is not None and len(record.attempts) == 3 and record.kept == 1
    assert take is not None and not take.plausible and take.mismatches == ["noticed → knotted"]


# Catches dismissing one misheard word also dismissing its repeats (one click once cleared every "mister → mr"), losing
# what was dismissed, dismissing from a list that changed since the page showed it, or letting a take with a real
# problem left pass.
def test_dismissing_a_misheard_word_clears_one_badge_and_a_take_only_when_nothing_else_is_wrong(tmp_path):
    story = Story(tmp_path)
    line = chunk("Mary","I noticed the knot.")
    check = lambda wav, rate, text: (text, ["noticed → knotted", "noticed → knotted", "knot → not"])
    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), check, retry=False).render(RunawayThenFine(), [line], [None])

    dismiss_mismatches(story, path, 1, "noticed → knotted")
    one = story.render_record(path)
    with pytest.raises(ValueError, match="there any more"):
        dismiss_mismatches(story, path, 1, "noticed → knotted")
    dismiss_mismatches(story, path)
    done = story.render_record(path)

    assert one and done
    assert (one.attempts[0].plausible, one.attempts[0].mismatches) == (False, ["noticed → knotted", "knot → not"])
    assert done.attempts[0].dismissed == ["noticed → knotted", "noticed → knotted", "knot → not"]
    assert done.attempts[0].mismatches == [] and done.attempts[0].plausible is False and done.attempts[0].seconds == 30.0


class PausesThenFine:
    """Fake Chatterbox service: the first take stops for 2 s in the middle of the line, the rest don't."""

    def __init__(self):
        self.calls = 0

    def synthesize(self, text, voice, continue_from, seed, sampling):
        self.calls += 1
        speech = np.random.default_rng(seed).uniform(-0.5, 0.5, 24000).astype("float32")
        silence = np.zeros(2 * 24000 if self.calls == 1 else 2400, dtype="float32")
        return np.concatenate([speech, silence, speech]), 24000


# Catches a take with dead air in the middle (chunk 6 had two 2 s silences) passing because its average rate looked fine.
def test_a_take_with_a_long_pause_inside_is_retried(tmp_path):
    story = Story(tmp_path)
    line = chunk("narrator", "He glanced over at the window.")

    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed")).render(PausesThenFine(), [line], [None])

    record = story.render_record(path)
    assert record is not None
    first, second = record.attempts
    assert (first.plausible, first.longest_pause > 1.5) == (False, True)
    assert (second.plausible, second.longest_pause < 0.2) == (True, True)
    assert record.kept == 1


# Catches retries still happening with retry off, a later full render redoing the flagged take anyway, and trimming
# leaving the pause, clipping the speech either side, or leaving the take flagged broken once it's fixed.
def test_without_retry_a_take_with_a_pause_is_kept_once_and_trimming_fixes_it(tmp_path):
    story = Story(tmp_path)
    line = chunk("narrator", "He glanced over at the window.")
    tts = PausesThenFine()
    renderer = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), retry=False)

    [path] = renderer.render(tts, [line], [None])
    renderer.render(tts, [line], [None])
    cut = trim_chunk_pauses(story, path)

    record = story.render_record(path)
    assert record is not None and tts.calls == 1 and len(record.attempts) == 1
    assert cut == pytest.approx(1.5, abs=0.1) and record.pauses_trimmed == cut
    assert record.attempts[0].plausible and record.attempts[0].longest_pause == pytest.approx(0.5, abs=0.05)
    assert sf.info(path).duration == pytest.approx(4 - cut, abs=0.01)
    assert trim_chunk_pauses(story, path) == 0.0


# Catches a speaker's own sampling not reaching Chatterbox, not being recorded, or outdating other speakers' chunks.
def test_a_speakers_own_sampling_renders_their_chunks_and_outdates_only_them(tmp_path):
    story = Story(tmp_path)
    settings = ChatterboxTurbo(continuity="fixed")
    narration, line = chunk("narrator", "She turned around.", "p0s0"), chunk("Holmes", "What's wrong?", "p0s1")
    story.write_cast(Cast(voice_library="", narrator=Narrator(), characters=[Character(name="Holmes")]))
    before = [StoryRenderer(story, settings).chunk_key(c, None) for c in (narration, line)]
    story.write_cast(Cast(voice_library="", narrator=Narrator(), characters=[
        Character(name="Holmes", sampling=SamplingOverride(temperature=0.3)),
    ]))
    client = RunawayThenFine()

    renderer = StoryRenderer(story, settings)
    _, path = renderer.render(client, [narration, line], [None, None])

    assert renderer.chunk_key(narration, None) == before[0]
    assert renderer.chunk_key(line, None) != before[1]
    assert {(text, sampling.temperature) for text, _, _, sampling in client.calls} == {
        ("She turned around.", 0.6), ("What's wrong?", 0.3),
    }
    record = story.render_record(path)
    assert record is not None and record.engine.sampling == Sampling(temperature=0.3)


# Catches a part stitched with a gap where a chunk has no audio, or ranges not becoming one file each.
def test_ranges_of_rendered_chunks_stitch_into_one_file_each(tmp_path):
    from story_speak.web.views import parts_of, stitch_parts

    story = Story(tmp_path)
    story.write_cast(Cast(voice_library="", narrator=Narrator()))
    chunks = [chunk("narrator", text, f"p{i}s0") for i, text in enumerate(("One line here.", "Two lines here.", "Three."))]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=chunks))
    StoryRenderer(story, story.render_settings()).render(RunawayThenFine(), chunks[:2], [None, None])

    written = stitch_parts(story, "1; 2")

    assert [p.name for p in written] == [p.name for p in parts_of(story)] == ["story_1.mp3", "story_2.mp3"]
    with pytest.raises(ValueError, match="Chunks 3 have no current audio"):
        stitch_parts(story, "2-3")


# Catches a respelling leaking into the script or the word check, or not making the chunks that use it re-render.
def test_respellings_change_only_what_is_sent_to_tts_and_outdate_the_chunk(tmp_path):
    story = Story(tmp_path)
    line = chunk("narrator", "Lestrade came in. LESTRADE sat down.")
    renderer = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"))
    before = renderer.chunk_key(line, None)
    story.write_pronunciations(Pronunciations(respellings=parse_word_pairs("\nLestrade = Les-trahd\n")))
    client = RunawayThenFine()
    heard = []

    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), lambda w, r, text: heard.append(text) or (text, [])).render(client, [line], [None])

    assert client.calls[0][0] == "Les-trahd came in. Les-trahd sat down."
    assert heard and set(heard) == {line.text}
    assert StoryRenderer(story, ChatterboxTurbo(continuity="fixed")).chunk_key(line, None) != before
    record = story.render_record(path)
    assert record is not None and record.text == "Les-trahd came in. Les-trahd sat down."
    with pytest.raises(ValueError, match="Line 2"):
        parse_word_pairs("Lestrade = Les-trahd\nTom")


# Catches a respelled name ("Jabez = Jaybez") or a listed sound-alike flagged as misheard, in a new take or one
# flagged before the list said so, while a real slip in the same take stays flagged.
def test_a_respelling_or_sound_alike_is_heard_as_the_word_in_new_and_old_takes(tmp_path):
    from story_speak.web.views import kept_take

    story = Story(tmp_path)
    hear = lambda text: text.replace("Jabez", "Jaybez").replace("met", "fed").replace("Ryder", "Rider")
    misheard = lambda wav, rate, text: (hear(text), word_mismatches(text, hear(text)))
    lines = {span_id: chunk("Mary", f"Jabez met Ryder {when}.", span_id) for span_id, when in
             [("p0s0", "today"), ("p1s0", "again"), ("p2s0", "once")]}
    render = lambda span_id: StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), misheard, retry=False).render(
        RunawayThenFine(), [lines[span_id]], [None])[0]
    old, dismissed = render("p0s0"), render("p2s0")
    flagged = kept_take(story, old).mismatches
    dismiss_mismatches(story, dismissed)
    story.write_pronunciations(Pronunciations(respellings={"Jabez": "Jaybez"}, sounds_like=[["Ryder", "Rider"]]))

    changed = recheck_takes(story, [(lines["p0s0"], old), (lines["p2s0"], dismissed)])
    new = render("p1s0")

    assert flagged == ["jabez met ryder → jaybez fed rider"]
    assert changed == 1 and kept_take(story, old).mismatches == ["met → fed"] and kept_take(story, dismissed).mismatches == []
    assert kept_take(story, new).mismatches == ["met → fed"]


# Catches a re-check that lets through a take whose length or pause is still wrong once its words are cleared.
def test_rechecking_a_take_clears_its_words_but_keeps_its_other_problems(tmp_path):
    from story_speak.web.views import kept_take

    story = Story(tmp_path)
    line = chunk("Mary","I noticed the knot.")
    flagged = lambda wav, rate, text: ("I noticed the knot.", ["noticed → knotted"])
    [path] = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"), flagged, retry=False).render(RunawayThenFine(), [line], [None])

    changed = recheck_takes(story, [(line, path)])

    take = kept_take(story, path)
    assert changed == 1 and take is not None and take.mismatches == [] and take.seconds == 30.0 and not take.plausible


def test_word_check_flags_wrong_and_missing_words_but_not_what_recognition_varies_on():
    assert word_mismatches("I confess I had not noticed the scratches.", "I confess I had not knotted the scratches.") == ["noticed → knotted"]
    assert word_mismatches("She left the doorway quickly.", "She left the quickly.") == ["doorway → (missing)"]
    assert word_mismatches("[gasp] I'm fifteen, Hosmer said.", "I am 15, Hosmar said.") == []
    assert word_mismatches("Put it on a table.", "Put it on the table.") == []
    assert word_mismatches("Thank you, mister Smith and doctor Jones.", "Thank you, Mr. Smith and Dr. Jones.") == []


# Catches an accent or a spoken reduction failing a take that said the line: words that sound alike pass, and so do
# "wanna" and the like either way round, while a wrong consonant is still flagged, alone or among words that match.
def test_word_check_accepts_sound_alikes_and_reductions_but_not_other_words():
    assert word_mismatches("Raise your hand if you want to go.", "Race your hand if you wanna go.") == []
    assert word_mismatches("I'm gonna find them.", "I'm going to find 'em.") == []
    assert word_mismatches("The bread was stale.", "The bridge was stale.") == ["bread → bridge"]
    assert word_mismatches("Jabez met Ryder today.", "Jaybez fed Rider today.") == ["jabez met ryder → jaybez fed rider"]


# Catches sound-alikes read as a one-way mapping: any word of a group heard as any other passes, whichever the text
# has, lines sharing a word join into one group, and a story saved with the old "word = heard" pairs still loads.
def test_sound_alikes_are_sets_of_the_same_word():
    groups = parse_sound_alikes("uh ~ uhhh\n\nah ~ Uh")
    same = Pronunciations(sounds_like=groups).same_words()

    assert groups == [["uh", "uhhh", "ah"]]
    assert word_mismatches("Uhhh, I forgot the bread.", "Ah, I forgot the bread.", same) == []
    assert word_mismatches("Ah, I forgot the bread.", "Uhhh, I forgot the bread.", same) == []
    assert word_mismatches("Uhhh, I forgot the bread.", "Ah, I forgot the bridge.", same) == ["bread → bridge"]
    assert Pronunciations.model_validate({"sounds_like": {"Ryder": "Rider"}}).sounds_like == [["Ryder", "Rider"]]
    with pytest.raises(ValueError, match="Line 2"):
        parse_sound_alikes("uh ~ ah\nuhhh")


def test_chunk_numbers_parse_ranges_and_round_trip():
    assert parse_chunk_numbers("5, 7-9,12", total=20) == {4, 6, 7, 8, 11}
    assert format_chunk_numbers({4, 6, 7, 8, 11}) == "5, 7-9, 12"
    with pytest.raises(ValueError, match="1-20"):
        parse_chunk_numbers("19-21", total=20)
    with pytest.raises(ValueError, match="chunk numbers"):
        parse_chunk_numbers("five", total=20)


def test_each_chunk_is_current_outdated_or_missing_against_its_text_and_voice(tmp_path):
    story = Story(tmp_path)
    audio = story.path(AUDIO)
    audio.mkdir()
    settings = ChatterboxTurbo()
    chunks = [chunk("narrator", text, f"p{i}s0") for i, text in enumerate(("One.", "Two, now edited.", "Three."))]
    first = StoryRenderer(story, settings).chunk_key(chunks[0], None)
    (audio / f"0001_narrator_{first}.wav").write_bytes(b"")
    (audio / "0002_narrator_0123456789ab.wav").write_bytes(b"")
    (audio / "0003_narrator_ffffffffffff.partial.wav").write_bytes(b"")

    states = chunk_states(story, chunks, [None, None, None], settings)

    assert [(state, path.name if path else None) for state, path in states] == [
        ("current", f"0001_narrator_{first}.wav"),
        ("outdated", "0002_narrator_0123456789ab.wav"),
        ("missing", None),
    ]


def test_runaway_and_truncated_audio_is_caught_from_the_speech_rate():
    assert implausible_duration("She smirked and said,", 26.6)
    assert implausible_duration("Holmes wanted to know where the letter was from, and I said it came by the last post." * 2, 0.9)
    assert not implausible_duration("What's wrong?", 1.1)
    assert not implausible_duration("[shush] I AM the man you seek! I knew you would come, but not this soon.", 3.9)


# Also catches a reused take losing its render record (its attempts and word check) on the way to its new name.
def test_chunks_get_readable_names_and_reuse_audio_after_shifting(tmp_path):
    story = Story(tmp_path)
    renderer = StoryRenderer(story, ChatterboxTurbo(continuity="fixed"))
    renderer.audio_dir.mkdir()
    yes = chunk("Holmes", "Yes.")
    key = renderer.chunk_key(yes, None)
    first = renderer.audio_dir / f"0001_holmes_{key}.wav"
    first.write_bytes(b"rendered")
    record = RenderRecord(chunk_id="c0", position=0, speaker="Holmes", delivery="neutral", text="Yes.", voice=None,
                          engine=ChatterboxTurbo(), take=1, attempts=[], kept=0, rendered_at="")
    story.write_render_record(first, record)

    shifted = renderer.chunk_path(4, yes, key, claimed=set())
    repeated = renderer.chunk_path(6, yes, key, claimed={shifted})

    assert shifted.name == f"0005_holmes_{key}.wav"
    assert repeated.name == f"0007_holmes_{key}.wav"
    assert shifted.read_bytes() == repeated.read_bytes() == b"rendered"
    assert not first.exists() and story.render_record(first) is None
    assert story.render_record(shifted) == story.render_record(repeated) == record
