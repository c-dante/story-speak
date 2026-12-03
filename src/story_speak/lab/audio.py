import json
import shutil
import subprocess
import time
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
from story_speak.core.schema import DEFAULT_HISS_DB, LAB_SAMPLE_RATE, PEAKS_PER_SECOND, Cues, Eq, Segment

SPEECH_TOP_DB = 35
PHRASE_GAP_SECONDS = 0.35
REGION_MIN_SECONDS = 6.0
REGION_MAX_SECONDS = 15.0
EDGE_SECONDS = 0.1
FRAME, HOP = 2048, 512
MIN_REFERENCE_SECONDS = 6.0
JOIN_PAUSE_SECONDS = 0.25
TRIM_TOP_DB = 40
TRIM_PAD_SECONDS = 0.05
FADE_SECONDS = 0.01


# Decodes any audio or video file to mono 16-bit wav at the lab's rate, passing on ffmpeg's complaint when it can't.
def decode(original: Path, output: Path):
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(original), "-ac", "1", "-ar", str(LAB_SAMPLE_RATE),
               "-sample_fmt", "s16", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"ffmpeg couldn't decode {original.name}: {result.stderr.strip()[-400:]}")


# The loudest sample in each 1/PEAKS_PER_SECOND s, so the browser can draw a long source without decoding it.
def peaks(wav: np.ndarray, sample_rate: int) -> list[float]:
    size = sample_rate // PEAKS_PER_SECOND
    loudest = np.pad(np.abs(wav), (0, -len(wav) % size)).reshape(-1, size).max(axis=1)
    return np.round(loudest, 3).tolist()


def write_peaks(wav: np.ndarray, sample_rate: int, path: Path):
    path.write_text(json.dumps({"seconds": round(len(wav) / sample_rate, 3), "per_second": PEAKS_PER_SECOND,
                                "peaks": peaks(wav, sample_rate)}))


# Stretches of sound, joined across gaps shorter than a breath.
def phrases(wav: np.ndarray, sample_rate: int) -> list[tuple[float, float]]:
    joined: list[tuple[float, float]] = []
    for start, end in librosa.effects.split(wav, top_db=SPEECH_TOP_DB, frame_length=FRAME, hop_length=HOP) / sample_rate:
        if joined and start - joined[-1][1] < PHRASE_GAP_SECONDS:
            joined[-1] = (joined[-1][0], float(end))
        else:
            joined.append((float(start), float(end)))
    return joined


# Consecutive phrases grouped into 6-15 s stretches that start and end at pauses, so no region cuts a word; a phrase
# that runs past 15 s with no pause is left out.
def group(phrases: list[tuple[float, float]]) -> list[tuple[float, float]]:
    regions, i = [], 0
    while i < len(phrases):
        j = i
        while j + 1 < len(phrases) and phrases[j + 1][1] - phrases[i][0] <= REGION_MAX_SECONDS:
            j += 1
        start, end = phrases[i][0], phrases[j][1]
        if REGION_MIN_SECONDS <= end - start <= REGION_MAX_SECONDS:
            regions.append((start, end))
            i = j + 1
        else:
            i += 1
    return regions


# Loudness, how much it swings, and the voice's pitch and pitch range, over the frames that have sound in them.
def cues(wav: np.ndarray, sample_rate: int) -> Cues:
    db = librosa.amplitude_to_db(librosa.feature.rms(y=wav, frame_length=FRAME, hop_length=HOP)[0], ref=1.0)
    sounding = db > db.max() - SPEECH_TOP_DB
    pitch = librosa.yin(wav, fmin=65, fmax=600, sr=sample_rate, frame_length=FRAME, hop_length=HOP)[: len(db)]
    voiced = pitch[sounding[: len(pitch)]]
    low, high = (np.percentile(voiced, [10, 90]) if len(voiced) else (0.0, 0.0))
    return Cues(
        seconds=round(len(wav) / sample_rate, 2),
        loudness_db=round(float(db[sounding].mean()), 1),
        loudness_swing_db=round(float(np.subtract(*np.percentile(db[sounding], [90, 10]))), 1),
        pitch_hz=round(float(np.median(voiced)), 1) if len(voiced) else None,
        pitch_range_semitones=round(float(12 * np.log2(high / low)), 1) if low > 0 else None,
    )


# How far each region's cues stand out from the rest of its source: the mean distance from typical, in spreads.
def scores(all_cues: list[Cues]) -> list[float]:
    def column(name: str) -> np.ndarray:
        values = np.array([getattr(c, name) or 0.0 for c in all_cues], dtype=float)
        spread = values.std() or 1.0
        return np.abs(values - values.mean()) / spread

    if not all_cues:
        return []
    names = ["loudness_db", "loudness_swing_db", "pitch_hz", "pitch_range_semitones"]
    return np.round(np.mean([column(name) for name in names], axis=0), 2).tolist()


def read(path: Path, start: float = 0.0, end: float | None = None) -> tuple[np.ndarray, int]:
    sample_rate = sf.info(path).samplerate
    stop = None if end is None else int(end * sample_rate)
    wav, sample_rate = sf.read(path, start=int(start * sample_rate), stop=stop, dtype="float32")
    return wav, sample_rate


# The segments of a decoded source worth hearing, each padded a little so the first and last sounds aren't clipped.
def analyse(audio: Path, source_id: str, on_region=lambda n, total: None) -> list[Segment]:
    wav, sample_rate = read(audio)
    total = len(wav) / sample_rate
    spans = [(max(0.0, s - EDGE_SECONDS), min(total, e + EDGE_SECONDS)) for s, e in group(phrases(wav, sample_rate))]
    measured = []
    for n, (start, end) in enumerate(spans, 1):
        on_region(n, len(spans))
        measured.append(cues(wav[int(start * sample_rate):int(end * sample_rate)], sample_rate))
    return [
        Segment(id=f"{source_id}r{n}", source=source_id, start=round(start, 2), end=round(end, 2), cues=c, score=score)
        for n, ((start, end), c, score) in enumerate(zip(spans, measured, scores(measured)), 1)
    ]


# Joins stretches of audio files (file, start, end) in order with a short pause between: a delivery's segments make its
# bundle. A faint noise floor at hiss_db (None for none) runs under all of it, since Turbo copies a reference's dead
# digital silence (a gated recording's gaps) as a robotic wobble in the voice; with trim, each stretch's silences are
# tightened first, which helps some recordings (long pauses and hard edits) and not others.
def join(pieces: list[tuple[Path, float, float | None]], output: Path, trim: bool = False,
         hiss_db: float | None = DEFAULT_HISS_DB) -> Cues:
    waves = [read(audio, start, end) for audio, start, end in pieces]
    sample_rate = waves[0][1]
    pause = np.zeros(int(JOIN_PAUSE_SECONDS * sample_rate), dtype=np.float32)
    tight = [tightened(wav, sample_rate) if trim else wav for wav, _ in waves]
    joined = np.concatenate([part for i, wav in enumerate(tight) for part in ([pause, wav] if i else [wav])])
    if hiss_db is not None:
        joined = joined + noise_floor(len(joined), hiss_db)
    output.parent.mkdir(parents=True, exist_ok=True)
    sf.write(output, joined, sample_rate)
    return cues(joined, sample_rate)


# A stretch of speech with its silent ends cut to TRIM_PAD_SECONDS and each pause inside capped at JOIN_PAUSE_SECONDS,
# keeping both edges of a pause so word tails and breaths survive; every cut fades in or out.
def tightened(wav: np.ndarray, sample_rate: int) -> np.ndarray:
    spans = librosa.effects.split(wav, top_db=TRIM_TOP_DB, frame_length=1024, hop_length=256)
    if not len(spans):
        return wav
    pad, keep = int(TRIM_PAD_SECONDS * sample_rate), int(JOIN_PAUSE_SECONDS * sample_rate / 2)
    pieces, start = [], max(spans[0][0] - pad, 0)
    for (_, end), (next_start, _) in zip(spans[:-1], spans[1:]):
        if next_start - end > 2 * keep:
            pieces.append(faded(wav[start:end + keep], sample_rate))
            start = next_start - keep
    pieces.append(faded(wav[start:min(spans[-1][1] + pad, len(wav))], sample_rate))
    return np.concatenate(pieces)


def faded(wav: np.ndarray, sample_rate: int) -> np.ndarray:
    n = min(int(FADE_SECONDS * sample_rate), len(wav) // 2)
    ramp = np.linspace(0, 1, n, dtype=np.float32)
    wav = wav.copy()
    wav[:n] *= ramp
    wav[len(wav) - n:] *= ramp[::-1]
    return wav


# Soft hiss at level_db, about a quiet room's tone at -62; seeded, so the same segments always join to the same clip.
def noise_floor(samples: int, level_db: float) -> np.ndarray:
    noise = np.convolve(np.random.default_rng(0).standard_normal(samples), np.ones(8) / 8, mode="same")
    return (noise / (np.sqrt(np.mean(noise ** 2)) + 1e-12) * 10 ** (level_db / 20)).astype(np.float32)


# The ffmpeg filter chain for an EQ: one filter per band that has gain.
def eq_filters(eq: Eq) -> str:
    bands = [
        f"lowshelf=f={eq.low_hz:g}:g={eq.low_db:g}" if eq.low_db else "",
        f"equalizer=f={eq.mid_hz:g}:t=o:w={eq.mid_octaves:g}:g={eq.mid_db:g}" if eq.mid_db else "",
        f"highshelf=f={eq.high_hz:g}:g={eq.high_db:g}" if eq.high_db else "",
    ]
    return ",".join(band for band in bands if band)


THIN_LOW_SHARE = 0.03
DULL_ROLLOFF_HZ = 5000
HARSH_HIGH_SHARE = 0.2


# Where a clip's energy sits: the share below 300 Hz (a voice's fundamental and body), the share above 4 kHz
# (sibilance, air, hiss), and the frequency below which 99% of it lies.
def tone(wav: np.ndarray, sample_rate: int) -> dict[str, float]:
    spec = np.abs(np.fft.rfft(wav)) ** 2
    freqs = np.fft.rfftfreq(len(wav), 1 / sample_rate)
    total = spec.sum() or 1.0
    rolloff = float(freqs[min(np.searchsorted(np.cumsum(spec) / total, 0.99), len(freqs) - 1)])
    return {"low": float(spec[freqs < 300].sum() / total), "high": float(spec[freqs > 4000].sum() / total), "rolloff": rolloff}


# The preset a clip's tone calls for: thin before muffled before harsh, since a missing low end is what makes a voice
# sound tinny.
def suggest_eq(measured: dict[str, float]) -> str:
    if measured["low"] < THIN_LOW_SHARE:
        return "warm"
    if measured["rolloff"] < DULL_ROLLOFF_HZ:
        return "clear"
    if measured["high"] > HARSH_HIGH_SHARE:
        return "soften"
    return "none"


# Writes source through an EQ to output, at the same rate.
def equalize(source: Path, output: Path, eq: Eq):
    output.parent.mkdir(parents=True, exist_ok=True)
    filters = eq_filters(eq)
    if not filters:
        shutil.copyfile(source, output)
        return
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-af", filters, "-ar", str(sf.info(source).samplerate),
               "-sample_fmt", "s16", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"ffmpeg couldn't apply the {eq.tag} EQ to {source.name}: {result.stderr.strip()[-400:]}")


# Copies a delivery's bundle into the voice folder as its clip, moving any clip it replaces into replaced/ with the
# time, so nothing is lost.
def save_clip(bundle: Path, target: Path, replaced: Path):
    if target.exists():
        replaced.mkdir(parents=True, exist_ok=True)
        shutil.move(target, replaced / f"{target.stem}-{time.strftime('%Y%m%d-%H%M%S')}.wav")
    shutil.copyfile(bundle, target)
