import numpy as np
import pytest
import soundfile as sf

from story_speak.lab.audio import JOIN_PAUSE_SECONDS, TRIM_PAD_SECONDS, analyse, decode, equalize, group, join, peaks, save_clip, suggest_eq, tone
from story_speak.core.schema import EQ_PRESETS, LAB_SAMPLE_RATE

RATE = LAB_SAMPLE_RATE


# A voice-like stretch: a gliding tone with a syllable rhythm, so it has pitch and loudness to measure.
def speech(seconds: float, level: float = 0.2, pitch: float = 180.0) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    glide = pitch * (1 + 0.15 * np.sin(2 * np.pi * 0.7 * t))
    syllables = 0.6 + 0.4 * np.abs(np.sin(2 * np.pi * 3 * t))
    return (level * syllables * np.sin(2 * np.pi * np.cumsum(glide) / RATE)).astype(np.float32)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * RATE), dtype=np.float32)


# Catches a region that cuts a word (starts or ends mid-phrase), runs past 15 s, or keeps a phrase too long to cut at a pause.
def test_phrases_group_into_6_to_15_second_regions_that_start_and_end_at_pauses():
    phrases = [(0.0, 3.0), (3.5, 7.0), (7.6, 12.0), (12.5, 14.5), (20.0, 40.0), (41.0, 45.0), (45.5, 49.0)]

    assert group(phrases) == [(0.0, 14.5), (41.0, 49.0)]


# Catches the analysis missing a loud outburst or ranking it with ordinary speech, or a region starting inside a sound.
def test_analysis_finds_regions_at_pauses_and_scores_the_outburst_highest(tmp_path):
    calm = [speech(3.0), silence(0.6)] * 3
    outburst = [speech(3.0, level=0.8, pitch=300), silence(0.6)] * 3
    wav = np.concatenate([silence(1.0), *calm, silence(1.5), *outburst, silence(1.5), *calm])
    audio = tmp_path / "audio.wav"
    sf.write(audio, wav, RATE)

    regions = analyse(audio, "s1")

    assert len(regions) == 3 and [r.id for r in regions] == ["s1r1", "s1r2", "s1r3"]
    assert all(6 <= r.end - r.start <= 15.5 for r in regions)
    assert max(regions, key=lambda r: r.score).id == "s1r2"
    assert regions[1].cues.loudness_db > regions[0].cues.loudness_db + 8
    assert regions[0].start == pytest.approx(0.9, abs=0.1)


# Catches a source in another format or rate being sliced wrong, or the waveform drawn at the wrong length.
def test_any_recording_decodes_to_mono_at_the_lab_rate_with_peaks_for_its_whole_length(tmp_path):
    stereo = np.stack([speech(2.0), speech(2.0)], axis=1)
    sf.write(tmp_path / "take.flac", stereo, 44100)

    decode(tmp_path / "take.flac", tmp_path / "audio.wav")

    info = sf.info(tmp_path / "audio.wav")
    wav, _ = sf.read(tmp_path / "audio.wav", dtype="float32")
    assert (info.channels, info.samplerate) == (1, RATE)
    assert len(peaks(wav, RATE)) == pytest.approx(info.duration * 100, abs=1)
    with pytest.raises(ValueError, match="ffmpeg couldn't decode notes.txt"):
        (tmp_path / "notes.txt").write_text("not audio")
        decode(tmp_path / "notes.txt", tmp_path / "bad.wav")


def band_ratio(path, low_hz=200, high_hz=7000):
    wav, rate = sf.read(path, dtype="float32")
    spec = np.abs(np.fft.rfft(wav)) ** 2
    freqs = np.fft.rfftfreq(len(wav), 1 / rate)
    near = lambda hz: spec[(freqs > hz * 0.9) & (freqs < hz * 1.1)].sum()
    return near(low_hz) / near(high_hz)


# Catches a profile that doesn't move the tone the way its name says (warm must lift lows against highs, clear the
# reverse), "none" changing the clip, or a thin, muffled or harsh reference getting the wrong suggestion.
def test_eq_profiles_shape_the_tone_their_names_promise_and_tone_suggests_the_fix(tmp_path):
    t = np.arange(int(3.0 * RATE)) / RATE
    two_tones = (0.2 * np.sin(2 * np.pi * 200 * t) + 0.2 * np.sin(2 * np.pi * 7000 * t)).astype(np.float32)
    sf.write(tmp_path / "joined.wav", two_tones, RATE)
    shaped = {name: tmp_path / f"{name}.wav" for name in ("none", "warm", "clear")}
    for name, path in shaped.items():
        equalize(tmp_path / "joined.wav", path, EQ_PRESETS[name])

    before = band_ratio(tmp_path / "joined.wav")
    assert band_ratio(shaped["none"]) == pytest.approx(before, rel=0.01)
    assert band_ratio(shaped["warm"]) > before * 2
    assert band_ratio(shaped["clear"]) < before / 2
    voice = (0.2 * (2 * ((t * 180) % 1) - 1)).astype(np.float32)
    hiss = np.random.default_rng(0).normal(0, 0.1, len(voice)).astype(np.float32)
    assert suggest_eq(tone(voice, RATE)) == "none"
    assert suggest_eq(tone(band_pass(voice, above=400), RATE)) == "warm"
    assert suggest_eq(tone(band_pass(voice, below=2500), RATE)) == "clear"
    assert suggest_eq(tone(voice + hiss, RATE)) == "soften"


def band_pass(wav, above=0.0, below=RATE / 2):
    spec = np.fft.rfft(wav)
    freqs = np.fft.rfftfreq(len(wav), 1 / RATE)
    spec[(freqs < above) | (freqs > below)] = 0
    return np.fft.irfft(spec, len(wav)).astype(np.float32)


# Catches pieces joined without the pause between them (or the wrong lengths), trim leaving silent ends or long pauses
# inside a piece (or trimming when it's off), any stretch of a joined clip left as dead digital silence (Turbo copies
# these as a robotic wobble), a hiss level that isn't honoured (or can't be turned off), or saving a clip silently
# overwriting the voice's existing one.
def test_pieces_join_with_a_pause_and_saving_moves_the_old_clip_aside(tmp_path):
    sf.write(tmp_path / "audio.wav", np.concatenate([speech(9.0), silence(1.0), speech(2.0)]), RATE)
    join([(tmp_path / "audio.wav", 1.0, 4.0), (tmp_path / "audio.wav", 5.0, 9.0)], tmp_path / "bundle.wav")
    join([(tmp_path / "audio.wav", 7.0, 12.0)], tmp_path / "untrimmed.wav")
    join([(tmp_path / "audio.wav", 8.0, 10.0)], tmp_path / "gated.wav", trim=True)
    join([(tmp_path / "audio.wav", 7.0, 12.0)], tmp_path / "paused.wav", trim=True)
    assert sf.info(tmp_path / "untrimmed.wav").duration == pytest.approx(5.0, abs=0.01)
    assert sf.info(tmp_path / "gated.wav").duration == pytest.approx(1.0 + TRIM_PAD_SECONDS, abs=0.06)
    assert sf.info(tmp_path / "paused.wav").duration == pytest.approx(2.0 + JOIN_PAUSE_SECONDS + 2.0, abs=0.06)
    for joined in ("bundle.wav", "untrimmed.wav", "gated.wav", "paused.wav"):
        wav, _ = sf.read(tmp_path / joined)
        frames = wav[: len(wav) // 240 * 240].reshape(-1, 240)
        assert 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)).min()) > -70
    join([(tmp_path / "audio.wav", 9.0, 10.0)], tmp_path / "quiet.wav", hiss_db=-80)
    join([(tmp_path / "audio.wav", 9.0, 10.0)], tmp_path / "bare.wav", hiss_db=None)
    level = lambda name: 20 * np.log10(np.sqrt((sf.read(tmp_path / name)[0] ** 2).mean()) + 1e-12)
    assert level("quiet.wav") == pytest.approx(-80, abs=1.5) and level("bare.wav") < -120
    voice = tmp_path / "alto"
    voice.mkdir()
    sf.write(voice / "tender.wav", speech(6.0), RATE)

    save_clip(tmp_path / "bundle.wav", voice / "tender.wav", tmp_path / "replaced")

    assert sf.info(voice / "tender.wav").duration == pytest.approx(3.0 + JOIN_PAUSE_SECONDS + 4.0, abs=0.01)
    assert [p.name.split("-")[0] for p in (tmp_path / "replaced").iterdir()] == ["tender"]
