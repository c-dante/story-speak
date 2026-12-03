import hashlib
import re
import subprocess
import tempfile
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
from story_speak.audio.effects import effect_filters, glide_filters
from story_speak.core.schema import HeardEffect

DENOISE_FILTER = "afftdn=nr=12:nf=-50:tn=1"
TRIM_TOP_DB = 40
MIN_CHARS_PER_SECOND = 7
MAX_CHARS_PER_SECOND = 35
SHORT_LINE_SECONDS = 2.0
MAX_PAUSE_SECONDS = 1.2
TRIMMED_PAUSE_SECONDS = 0.5
_TAG_RE = re.compile(r"\[[^\]]*\]")


def trim(wav: np.ndarray) -> np.ndarray:
    return librosa.effects.trim(wav, top_db=TRIM_TOP_DB)[0]


# The longest silence between sounds inside a take, in seconds; silence before and after the speech doesn't count.
def longest_pause(wav: np.ndarray, sample_rate: int) -> float:
    sounds = librosa.effects.split(wav, top_db=TRIM_TOP_DB)
    gaps = [(sounds[i + 1][0] - sounds[i][1]) / sample_rate for i in range(len(sounds) - 1)]
    return round(max(gaps, default=0.0), 2)


# Shortens every silence inside a take that runs past MAX_PAUSE_SECONDS to TRIMMED_PAUSE_SECONDS, keeping the middle
# of each gap so the speech either side isn't clipped; returns the new audio and the seconds cut.
def shorten_pauses(wav: np.ndarray, sample_rate: int) -> tuple[np.ndarray, float]:
    sounds = librosa.effects.split(wav, top_db=TRIM_TOP_DB)
    keep = int(TRIMMED_PAUSE_SECONDS * sample_rate)
    pieces, cut, start = [], 0, 0
    for (_, end), (next_start, _) in zip(sounds, sounds[1:]):
        if (next_start - end) / sample_rate <= MAX_PAUSE_SECONDS:
            continue
        pieces.append(wav[start : end + keep // 2])
        start = next_start - (keep - keep // 2)
        cut += start - (end + keep // 2)
    pieces.append(wav[start:])
    return np.concatenate(pieces), round(cut / sample_rate, 2)


# Runs an ffmpeg filter chain from source into a float wav at output; what names the step for the error.
def _filter(source: Path, output: Path, filters: str, what: str):
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-af", filters, "-c:a", "pcm_f32le", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg couldn't {what}: {result.stderr.strip()[-300:]}. Check that ffmpeg runs and has the "
                           "filters named there (ffmpeg -filters); rubberband needs an ffmpeg built with librubberband.")


# Rendered audio as it's heard: a copy in folder with the vocoder's static taken off (denoise) and through its voice
# effect, else source itself when neither applies. The copy's name carries a hash of both (the effect's whole chain and
# any glide's schedule, so editing the effect remakes it) and of the source file as it is now, so a new take or trimmed
# pauses make a fresh copy; older copies of the same source are removed.
def treated(source: Path, effect: HeardEffect | None, denoise: bool, folder: Path, overlay: HeardEffect | None = None) -> Path:
    chain, schedule = heard_chain(source, effect, overlay)
    if not chain and not denoise:
        return source
    made_of = f"{chain}|{schedule}|{denoise}|{source.stat().st_mtime_ns}|{source.stat().st_size}"
    output = folder / f"{source.stem}_{hashlib.sha1(made_of.encode()).hexdigest()[:10]}.wav"
    if output.exists():
        return output
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob(f"{source.stem}_*.wav"):
        old.unlink()
    with tempfile.TemporaryDirectory() as scratch:
        commands = Path(scratch) / "glide.txt"
        commands.write_text(schedule, encoding="utf-8")
        steps = [f"asendcmd=f={commands}" if schedule else "", DENOISE_FILTER if denoise else "", chain]
        _filter(source, output, ",".join(step for step in steps if step), f"denoise or apply a voice effect to {source.name}")
    return output


# The effect's chain for source, then the line's overlay after it, and, for a glide, its command schedule across the
# source's length ("" otherwise).
def heard_chain(source: Path, effect: HeardEffect | None, overlay: HeardEffect | None = None) -> tuple[str, str]:
    chain, schedule = "", ""
    if effect is not None and not effect.glides:
        chain = effect_filters(effect.effect, effect.strength)
    elif effect is not None:
        info = sf.info(source)
        chain, schedule = glide_filters(effect.effect, effect.strength, effect.strength_end or 0, info.duration, info.samplerate)
    layered = effect_filters(overlay.effect, overlay.strength, "overlay") if overlay else ""
    return ",".join(part for part in (chain, layered) if part), schedule


def load_trimmed(path: Path) -> np.ndarray:
    wav, _ = sf.read(path, dtype="float32")
    return trim(wav)


def trimmed_seconds(path: Path) -> float:
    return len(load_trimmed(path)) / sf.info(path).samplerate


# What's wrong with audio's length for the text it should speak: "too long" (runaway babble), "too short" (cut off),
# or "" when it fits.
def duration_problem(text: str, seconds: float) -> str:
    chars = len(_TAG_RE.sub("", text).strip())
    if seconds > max(SHORT_LINE_SECONDS, chars / MIN_CHARS_PER_SECOND):
        return "too long"
    return "too short" if seconds < chars / MAX_CHARS_PER_SECOND else ""


def implausible_duration(text: str, seconds: float) -> bool:
    return bool(duration_problem(text, seconds))
