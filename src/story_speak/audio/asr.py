import re
from difflib import SequenceMatcher
from functools import cache

import numpy as np
from story_speak.core.util import cached_model

WHISPER_MODEL = "small.en"
WHISPER_RATE = 16000
MIN_SIMILARITY = 0.75
MIN_LETTERS = 3
EXTRA_WORDS = 3
_WORD_RE = re.compile(r"[a-z0-9']+")
_TAG_RE = re.compile(r"\[[^\]]*\]")
# Whisper writes these abbreviated where the chunk (spelled out by NeMo) has the word: "Mr." for "mister".
_SPELLED_OUT = {"mr": "mister", "mrs": "missus", "ms": "miz", "dr": "doctor", "jr": "junior", "sr": "senior", "ok": "okay",
                "vs": "versus", "prof": "professor"}


# Spoken reductions either side may use for the full words: "wanna" for "want to".
_REDUCED = {"wanna": "want to", "gonna": "going to", "gotta": "got to", "hafta": "have to", "kinda": "kind of",
            "sorta": "sort of", "outta": "out of", "lotta": "lot of", "lemme": "let me", "gimme": "give me",
            "dunno": "don't know", "'em": "them", "'cause": "because", "cuz": "because", "ya": "you", "y'know": "you know"}
# Phonemes an accent or a recognizer swaps freely, as one sound: voiced and unvoiced pairs.
_SAME_SOUND = {"Z": "S", "D": "T", "B": "P", "G": "K", "V": "F", "DH": "TH", "ZH": "SH", "JH": "CH"}
_VOWELS = {"AA", "AE", "AH", "AO", "AW", "AY", "EH", "ER", "EY", "IH", "IY", "OW", "OY", "UH", "UW"}


def _words(text: str) -> list[str]:
    words = _WORD_RE.findall(_TAG_RE.sub(" ", text.lower().replace("’", "'")))
    return [part for w in words for part in (_SPELLED_OUT.get(w) or _REDUCED.get(w) or w).split()]


@cache
def _pronunciations() -> dict[str, list[list[str]]]:
    import cmudict

    return cmudict.dict()


# How words sound, as phonemes without stress and with voiced pairs merged; None when the dictionary lacks one (a name).
def _sounds(words: str) -> list[str] | None:
    sounds = []
    for word in words.split():
        known = _pronunciations().get(word)
        if not known:
            return None
        sounds += [_SAME_SOUND.get(p.rstrip("012"), p.rstrip("012")) for p in known[0]]
    return sounds


# Whether a misheard stretch sounds like the words it should be ("raise" heard as "race"), as an accent can blur them:
# the same sounds in the same order, where only vowels may differ.
def _sound_alike(want: str, have: str) -> bool:
    said, heard = _sounds(want), _sounds(have)
    if not said or not heard or len(said) != len(heard):
        return False
    return all(a == b or (a in _VOWELS and b in _VOWELS) for a, b in zip(said, heard))


# The words with each listed one ("jaybez", or several words like "les trahd") read as the word it's the same as.
def _read_as(text: str, same_words: dict[str, str]) -> list[str]:
    text = " ".join(_words(text))
    for alike, word in same_words.items():
        text = re.sub(rf"(?<![\w']){re.escape(' '.join(_words(alike)))}(?![\w'])", " ".join(_words(word)), text)
    return text.split()


# The flags left once respellings and sound-alikes are applied: an "expected → heard" with a listed word on either side
# is checked again with them; every other flag stays as it was.
def forgiven(mismatches: list[str], same_words: dict[str, str]) -> list[str]:
    left = []
    for mismatch in mismatches:
        want, _, have = mismatch.partition(" → ")
        listed = "(" not in want + have and any(_read_as(side, same_words) != _words(side) for side in (want, have))
        left += word_mismatches(want, have, same_words) if listed else [mismatch]
    return left


def _letters(words: str) -> str:
    return re.sub(r"[^a-z]", "", words)


# Words the audio got wrong, as "expected → heard". Tolerates what recognition varies on by itself: short words, numbers
# heard as digits, contractions, spoken reductions, near-spellings of names and words that sound alike. Flags a word heard as a different word, a missing word,
# and a run of extra words.
def word_mismatches(expected: str, heard: str, same_words: dict[str, str] | None = None) -> list[str]:
    said, got = _read_as(expected, same_words or {}), _read_as(heard, same_words or {})
    mismatches = []
    for op, i1, i2, j1, j2 in SequenceMatcher(a=said, b=got, autojunk=False).get_opcodes():
        want, have = " ".join(said[i1:i2]), " ".join(got[j1:j2])
        if op == "equal" or any(c.isdigit() for c in want + have):
            continue
        if op == "insert":
            if j2 - j1 >= EXTRA_WORDS:
                mismatches.append(f"(extra) → {have}")
        elif len(_letters(want)) < MIN_LETTERS:
            continue
        elif op == "delete":
            mismatches.append(f"{want} → (missing)")
        elif SequenceMatcher(a=_letters(want), b=_letters(have)).ratio() < MIN_SIMILARITY and not _sound_alike(want, have):
            mismatches.append(f"{want} → {have}")
    return mismatches


# Transcribes a take with Whisper on the CPU, so it doesn't compete with Chatterbox for the GPU, and compares it with the
# text it should say. The model loads on first use.
class WhisperChecker:
    def __init__(self, model: str = WHISPER_MODEL):
        self.model_name = model
        self.model = None

    def __call__(self, wav: np.ndarray, sample_rate: int, text: str) -> tuple[str, list[str]]:
        heard = self.hear(wav, sample_rate)
        return heard, word_mismatches(text, heard)

    # What Whisper hears in a clip.
    def hear(self, wav: np.ndarray, sample_rate: int) -> str:
        import librosa
        from faster_whisper import WhisperModel

        if self.model is None:
            cached = cached_model(f"Systran/faster-whisper-{self.model_name}")
            print(f"Loading Whisper {self.model_name} " + ("from the cache" if cached else "(downloading it once, about 480 MB)"), flush=True)
            self.model = WhisperModel(cached or self.model_name, device="cpu", compute_type="int8")
        audio = wav if sample_rate == WHISPER_RATE else librosa.resample(wav, orig_sr=sample_rate, target_sr=WHISPER_RATE)
        segments, _ = self.model.transcribe(audio.astype(np.float32), language="en", condition_on_previous_text=False)
        return " ".join(segment.text.strip() for segment in segments)
