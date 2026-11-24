from dataclasses import dataclass
from pathlib import Path

from story_speak.core.schema import NARRATOR, Cast, Character, Narrator, Sampling, SpanKind
from story_speak.core.store import VoiceLab

DEFAULT_CLIP = "default"
DELIVERY_FALLBACKS = {
    "neutral": [],
    "amused": ["excited", "flirty"],
    "excited": ["amused"],
    "curious": ["amused"],
    "tender": ["flirty"],
    "angry": ["commanding"],
    "flirty": ["tender", "amused"],
    "commanding": ["angry"],
}


@dataclass
class ResolvedVoice:
    speaker: str
    delivery: str
    used: str
    clip: Path | None


# Voice names in a library: folders that hold a default.wav.
def library_voices(library: Path) -> list[str]:
    return sorted(p.parent.name for p in library.glob(f"*/{DEFAULT_CLIP}.wav"))


# The cast entry that voices a speaker: their character, or the narrator for the narrator, unknown and anyone else.
def voice_owner(cast: Cast, speaker: str) -> tuple[str, Character | Narrator]:
    character = next((c for c in cast.characters if c.name == speaker), None)
    return (speaker, character) if character else (NARRATOR, cast.narrator)


# The sampling a speaker renders with: the story's, with the owning cast entry's own values over it.
def speaker_sampling(cast: Cast | None, speaker: str, default: Sampling) -> Sampling:
    return voice_owner(cast, speaker)[1].sampling.over(default) if cast else default


# The library voice named after a speaker (folder "holmes" for Holmes), or None for the built-in voice.
def voice_named_for(speaker: str, voices: list[str]) -> str | None:
    return speaker.lower() if speaker.lower() in voices else None


def voice_library(cast: Cast, work: Path) -> Path:
    return work / cast.voice_library


# The library voice a speaker's line is read in: the narrator's own quoted lines use their dialogue voice when one is set.
def voice_name(cast: Cast, speaker: str, kind: SpanKind) -> str | None:
    entry = voice_owner(cast, speaker)[1]
    if isinstance(entry, Narrator) and speaker == NARRATOR and kind == "dialogue" and entry.dialogue_voice:
        return entry.dialogue_voice
    return entry.voice


# Speakers whose assigned voice has no default.wav, so rendering would fail.
def missing_voices(cast: Cast, work: Path) -> list[str]:
    assigned = [(NARRATOR, cast.narrator.voice), (f"{NARRATOR} speaking", cast.narrator.dialogue_voice),
                *((c.name, c.voice) for c in cast.characters)]
    return [
        f"{speaker} -> {voice} (no {DEFAULT_CLIP}.wav)"
        for speaker, voice in assigned
        if voice and not (voice_library(cast, work) / voice / f"{DEFAULT_CLIP}.wav").is_file()
    ]


# Picks a line's clip for a delivery: the exact one, its nearest recorded neighbor, the voice's default, then the built-in voice.
def resolve_voice(cast: Cast, work: Path, speaker: str, delivery: str, kind: SpanKind) -> ResolvedVoice:
    owner, voice = voice_owner(cast, speaker)[0], voice_name(cast, speaker, kind)
    if not voice:
        return ResolvedVoice(owner, delivery, "built-in", None)
    used, clip = delivery_clip(voice_library(cast, work) / voice, delivery)
    return ResolvedVoice(owner, delivery, used, clip)


# A voice folder's clip for a delivery and which delivery it is: the exact one, its nearest recorded neighbor, then the
# default, skipping deliveries the voice's lab disabled; ("built-in", None) when it has none of them.
def delivery_clip(folder: Path, delivery: str) -> tuple[str, Path | None]:
    disabled = set(VoiceLab(folder).profile().disabled)
    for candidate in [delivery, *DELIVERY_FALLBACKS.get(delivery, []), DEFAULT_CLIP]:
        clip = folder / f"{candidate}.wav"
        if candidate not in disabled and clip.is_file():
            return candidate, clip
    return "built-in", None
