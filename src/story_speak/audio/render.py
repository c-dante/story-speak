import hashlib
import io
import random
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np
import soundfile as sf
from story_speak.audio.asr import forgiven, word_mismatches
from story_speak.audio.processing import MAX_PAUSE_SECONDS, implausible_duration, load_trimmed, treated, longest_pause, shorten_pauses, trim, trimmed_seconds
from story_speak.core.util import format_numbers, parse_numbers, progress, timer
from story_speak.audio.voice_changes import chunk_effects, chunk_overlays
from story_speak.core.schema import AUDIO, CAST, HEARD, Chunk, EngineSettings, RenderAttempt, RenderRecord, Sampling, merge_sound_alikes
from story_speak.core.store import Story, slug
from story_speak.audio.voices import speaker_sampling

MIN_ROLL_SECONDS = 3
RENDER_ATTEMPTS = 3
SYNTHESIZE_TIMEOUT_SECONDS = 600

# Hears a take and compares it with the text it should say: what it heard, and the words it got wrong.
WordCheck = Callable[[np.ndarray, int, str], tuple[str, list[str]]]


# The text sent to TTS: the chunk's text with your respellings swapped in, whole words only, any case.
def respell(text: str, respellings: dict[str, str]) -> str:
    for word, spelling in respellings.items():
        text = re.sub(rf"\b{re.escape(word)}\b", spelling, text, flags=re.IGNORECASE)
    return text


# Reads "word = respelling" lines (blank lines skipped) into pairs, naming the line that doesn't fit.
def parse_word_pairs(text: str) -> dict[str, str]:
    pairs = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        word, equals, other = line.partition("=")
        if not equals or not word.strip() or not other.strip():
            raise ValueError(f"Line {number} (“{line.strip()}”) needs a word, then =, then the other word, like: Lestrade = Les-trahd")
        pairs[word.strip()] = other.strip()
    return pairs


def format_word_pairs(pairs: dict[str, str]) -> str:
    return "\n".join(f"{word} = {other}" for word, other in pairs.items())


# Reads "uh ~ uhhh ~ ah" lines (blank lines skipped) into sound-alike groups, joining lines that share a word, and
# naming the line that doesn't fit.
def parse_sound_alikes(text: str) -> list[list[str]]:
    groups: list[list[str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        words = [word.strip() for word in line.split("~")]
        if len(words) < 2 or not all(words):
            raise ValueError(f"Line {number} (“{line.strip()}”) needs two or more words with ~ between them, like: Ryder ~ Rider ~ Rydor")
        groups = merge_sound_alikes(groups, words)
    return groups


def format_sound_alikes(groups: list[list[str]]) -> str:
    return "\n".join(" ~ ".join(group) for group in groups)


# Turns "5, 7-9" into zero-based chunk indexes, rejecting numbers outside 1..total.
def parse_chunk_numbers(spec: str, total: int) -> set[int]:
    return {number - 1 for number in parse_numbers(spec, 1, total, "chunk")}


def format_chunk_numbers(indexes: set[int]) -> str:
    return format_numbers({i + 1 for i in indexes})


def _rendered(paths) -> list[Path]:
    return sorted(p for p in paths if not p.name.endswith(".partial.wav"))


# Each chunk's audio against its current text and voice: current, outdated (audio made from older text or voice), or missing.
def chunk_states(
    story: Story, chunks: list[Chunk], clips: list[Path | None], settings: EngineSettings
) -> list[tuple[str, Path | None]]:
    renderer = StoryRenderer(story, settings)
    audio_dir = renderer.audio_dir
    states = []
    for index, (chunk, clip) in enumerate(zip(chunks, clips)):
        matching = _rendered(audio_dir.glob(f"*_{renderer.chunk_key(chunk, clip)}.wav"))
        if matching:
            states.append(("current", matching[0]))
            continue
        older = _rendered(audio_dir.glob(f"{index + 1:04d}_*.wav"))
        states.append(("outdated", older[0]) if older else ("missing", None))
    return states


class Synthesizer(Protocol):
    def synthesize(
        self, text: str, voice: Path | None, continue_from: Path | None, seed: int, sampling: Sampling
    ) -> tuple[np.ndarray, int]: ...


# Calls the Chatterbox service; paths are sent as-is because the service runs on this machine.
class TtsClient:
    def __init__(self, url: str):
        self.url = url.rstrip("/") + "/synthesize"

    def synthesize(
        self, text: str, voice: Path | None, continue_from: Path | None, seed: int, sampling: Sampling
    ) -> tuple[np.ndarray, int]:
        payload = {
            "text": text,
            "voice": str(voice.resolve()) if voice else None,
            "continue_from": str(continue_from.resolve()) if continue_from else None,
            "seed": seed,
            **sampling.model_dump(),
        }
        try:
            response = httpx.post(self.url, json=payload, timeout=SYNTHESIZE_TIMEOUT_SECONDS)
        except httpx.ConnectError:
            raise RuntimeError(f"No Chatterbox service at {self.url}. Start it from the viewer's Services tab.")
        if response.status_code != 200:
            raise RuntimeError(f"Chatterbox returned {response.status_code}: {response.text[:300]}")
        wav, sample_rate = sf.read(io.BytesIO(response.content), dtype="float32")
        return wav, sample_rate


# Ad-hoc TTS for the viewer's speak boxes: one line in the voice of a reference clip, cached under folder by what made it
# (reference, text, sampling), so asking again replays instead of rendering again.
def speak(tts_url: str, text: str, reference: Path | None, sampling: Sampling, folder: Path, stem: str,
          seed: int | None = None) -> Path:
    text = " ".join(text.split())
    if not text:
        raise ValueError("Type a line to speak.")
    path, seed = spoken_take(text, reference, sampling, folder, stem, seed)
    if not path.exists():
        wav, sample_rate = TtsClient(tts_url).synthesize(text, reference, None, seed, sampling)
        folder.mkdir(parents=True, exist_ok=True)
        sf.write(path, wav, sample_rate)
    return path


# Where speak keeps a take and the seed it speaks with, both following from what made it; without a seed of its own, a
# take's seed comes from its key, so the same line from the same clip always sounds the same.
def spoken_take(text: str, reference: Path | None, sampling: Sampling, folder: Path, stem: str,
                seed: int | None = None) -> tuple[Path, int]:
    made_of = f"{reference}|{' '.join(text.split())}|{sampling.model_dump_json()}" + ("" if seed is None else f"|{seed}")
    key = hashlib.sha1(made_of.encode()).hexdigest()[:12]
    return folder / f"{stem}_{key}.wav", int(key[:8], 16) if seed is None else seed


# Starts every chunk from the voice's reference clip.
class FixedPrompt:
    def continue_from(self, previous: Path | None) -> Path | None:
        return None


# Starts a chunk from the end of the voice's previous chunk when that gives enough audio to condition on.
class RollingPrompt:
    def continue_from(self, previous: Path | None) -> Path | None:
        return previous if previous and trimmed_seconds(previous) >= MIN_ROLL_SECONDS else None


PROMPT_STRATEGIES = {"fixed": FixedPrompt, "rolling": RollingPrompt}


# Renders chunks to wavs named by content hash, so edited chunks re-render and unchanged ones are reused. With a word
# check, each take is heard back and a take that says a word wrong is retried like one with an implausible length.
# Without retry, a take with a problem is kept and flagged broken, and later full renders leave it alone.
class StoryRenderer:
    def __init__(self, story: Story, settings: EngineSettings, check: WordCheck | None = None, retry: bool = True):
        self.story = story
        self.audio_dir = story.path(AUDIO)
        self.settings = settings
        self.check = check
        self.retry = retry
        self.respellings = story.pronunciations().respellings
        self.same_words = story.pronunciations().same_words()
        self.cast = story.cast() if story.has(CAST) else None
        self.prompt = PROMPT_STRATEGIES[settings.continuity]()

    def spoken(self, chunk: Chunk) -> str:
        return respell(chunk.text, self.respellings)

    def sampling(self, chunk: Chunk) -> Sampling:
        return speaker_sampling(self.cast, chunk.speaker, self.settings.sampling)

    def chunk_key(self, chunk: Chunk, clip: Path | None) -> str:
        settings = self.settings
        key = f"{clip}|{self.spoken(chunk)}|{settings.seed}|{settings.continuity}|{self.sampling(chunk).model_dump_json()}"
        return hashlib.sha1(key.encode()).hexdigest()[:12]

    # Names a chunk by position and speaker, reusing an earlier render with the same content key wherever it sits.
    def chunk_path(self, index: int, chunk: Chunk, key: str, claimed: set[Path]) -> Path:
        path = self.audio_dir / f"{index + 1:04d}_{slug(chunk.speaker)}_{key}.wav"
        if path.exists():
            return path
        earlier = next((p for p in sorted(self.audio_dir.glob(f"*_{key}.wav")) if p != path), None)
        if earlier is None:
            return path
        keep = earlier in claimed
        if keep:
            shutil.copyfile(earlier, path)
        else:
            earlier.replace(path)
        self.story.move_render_record(earlier, path, keep_source=keep)
        return path

    # The chunks render would generate: with `only`, just those; else those with no audio for what they say now, and with
    # retry, those whose audio is an implausible length. The rest keep their audio, so an empty list needs no model.
    def to_generate(self, chunks: list[Chunk], clips: list[Path | None], only: set[int] | None = None) -> list[int]:
        if only is not None:
            return sorted(only)
        pending = []
        for index, (chunk, clip) in enumerate(zip(chunks, clips)):
            audio = _rendered(self.audio_dir.glob(f"*_{self.chunk_key(chunk, clip)}.wav"))
            if not audio or (self.retry and implausible_duration(chunk.text, trimmed_seconds(audio[0]))):
                pending.append(index)
        return pending

    # Renders the chunks to_generate lists, moving the audio of the rest to their current positions.
    def render(self, client: Synthesizer, chunks: list[Chunk], clips: list[Path | None], only: set[int] | None = None) -> list[Path]:
        pending = set(self.to_generate(chunks, clips, only))
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.story.write_render_settings(self.settings)
        previous_by_clip: dict[Path | None, Path] = {}
        paths = []

        for index, (chunk, clip) in enumerate(zip(chunks, clips)):
            key = self.chunk_key(chunk, clip)
            path = self.chunk_path(index, chunk, key, set(paths))
            previous = previous_by_clip.get(clip)
            previous_by_clip[clip] = path
            paths.append(path)
            if index not in pending:
                continue

            progress("Chunk", index + 1, len(chunks))
            label = f"Chunk {index + 1}/{len(chunks)} [{chunk.speaker}, {chunk.delivery}]"
            take = random.randrange(1, 1_000_000) if only is not None else 0
            previous = previous if previous and previous.exists() else None
            wav, sample_rate, attempts, kept = self._generate(client, chunk, clip, key, previous, label, take)
            partial = path.with_suffix(".partial.wav")
            sf.write(partial, wav, sample_rate)
            partial.replace(path)
            record = RenderRecord(
                chunk_id=chunk.id, position=index + 1, speaker=chunk.speaker, delivery=chunk.delivery, text=self.spoken(chunk),
                voice=str(clip) if clip else None, engine=self.settings.model_copy(update={"sampling": self.sampling(chunk)}),
                take=take, attempts=attempts,
                kept=kept, rendered_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            self.story.write_render_record(path, record)
        return paths

    # Generates a chunk: the first take continues from the voice's previous chunk, and with retry up to two more start
    # from the reference clip with other seeds, until a take is plausible. Keeps the best take: plausible, else fewest
    # wrong words, then a believable length, then the shortest pause.
    def _generate(self, client: Synthesizer, chunk: Chunk, clip: Path | None, key: str, previous: Path | None, label: str, take: int):
        seed = int(key[:8], 16) + take
        takes = []
        for n in range(RENDER_ATTEMPTS if self.retry else 1):
            start = self.prompt.continue_from(previous) if n == 0 else None
            takes.append(self._attempt(client, chunk, clip, start, seed + n, label, n + 1))
            if takes[-1][2].plausible:
                break
        attempts = [attempt for _, _, attempt in takes]
        kept = min(range(len(takes)), key=lambda i: (
            not attempts[i].plausible, len(attempts[i].mismatches), implausible_duration(chunk.text, attempts[i].seconds),
            attempts[i].longest_pause,
        ))
        if not attempts[kept].plausible:
            print(f"  Kept attempt {kept + 1} anyway; listen to it: {chunk.text!r}")
        wav, sample_rate, _ = takes[kept]
        return wav, sample_rate, attempts, kept

    def _attempt(
        self, client: Synthesizer, chunk: Chunk, clip: Path | None, continue_from: Path | None, seed: int, label: str, number: int
    ) -> tuple[np.ndarray, int, RenderAttempt]:
        with timer(label):
            wav, sample_rate = client.synthesize(self.spoken(chunk), clip, continue_from, seed, self.sampling(chunk))
        seconds = len(trim(wav)) / sample_rate
        heard, mismatches = self.check(wav, sample_rate, chunk.text) if self.check else (None, [])
        mismatches = forgiven(mismatches, self.same_words)
        pause = longest_pause(trim(wav), sample_rate)
        problems = ["; ".join(mismatches)] if mismatches else []
        problems += [f"paused {pause:.1f}s"] if pause > MAX_PAUSE_SECONDS else []
        problems += ["implausible length"] if implausible_duration(chunk.text, seconds) else []
        source = continue_from.name if continue_from else None
        print(f"  attempt {number}: {seconds:.1f}s from {source or 'the reference clip'}{''.join(', ' + p for p in problems)}")
        attempt = RenderAttempt(
            continue_from=source, seed=seed, seconds=round(seconds, 2),
            chars_per_second=round(len(chunk.text) / seconds, 1) if seconds else None, plausible=not problems,
            heard=heard, mismatches=mismatches, longest_pause=pause,
        )
        return wav, sample_rate, attempt


# Cuts a rendered chunk's long pauses down in place instead of rendering it again, and re-checks its kept take, which
# may then no longer be broken; returns the seconds cut (0 when it had no long pause).
def trim_chunk_pauses(story: Story, path: Path) -> float:
    wav, sample_rate = sf.read(path, dtype="float32")
    shortened, cut = shorten_pauses(wav, sample_rate)
    if not cut:
        return 0.0
    partial = path.with_suffix(".partial.wav")
    sf.write(partial, shortened, sample_rate)
    partial.replace(path)
    record = story.render_record(path)
    if record and record.attempts:
        seconds = round(len(trim(shortened)) / sample_rate, 2)
        changed = _rechecked(record, {"seconds": seconds, "longest_pause": longest_pause(trim(shortened), sample_rate)})
        story.write_render_record(path, changed.model_copy(update={"pauses_trimmed": record.pauses_trimmed + cut}))
    return cut


# Marks what the word check flagged on a chunk's kept take as a mishearing, one mismatch (by its place in the list, with
# its text to make sure the list hasn't changed since) or all of them, and re-checks the take, which may then no longer
# be broken; returns the mismatches dismissed.
def dismiss_mismatches(story: Story, path: Path, index: int | None = None, mismatch: str = "") -> list[str]:
    record = _checked_record(story, path)
    take = record.attempts[record.kept]
    if index is None:
        picked = list(range(len(take.mismatches)))
    elif 0 <= index < len(take.mismatches) and take.mismatches[index] == mismatch:
        picked = [index]
    else:
        raise ValueError(f"Its kept take has no “{mismatch}” there any more. Refresh the chunk list.")
    dropped = [take.mismatches[i] for i in picked]
    update = {"mismatches": [m for i, m in enumerate(take.mismatches) if i not in picked], "dismissed": [*take.dismissed, *dropped]}
    story.write_render_record(path, _rechecked(record, update))
    return dropped


# Accepts a chunk's kept take as it is, whatever the checks found: its flagged words are dismissed, and its length and
# pauses no longer count against it until it's rendered again.
def accept_take(story: Story, path: Path):
    record = _checked_record(story, path)
    take = record.attempts[record.kept]
    update = {"mismatches": [], "dismissed": [*take.dismissed, *take.mismatches], "accepted": True}
    story.write_render_record(path, _rechecked(record, update))


# A chunk's render record, refusing one without the attempts a change to its kept take needs.
def _checked_record(story: Story, path: Path) -> RenderRecord:
    record = story.render_record(path)
    if not record or not record.attempts:
        raise ValueError(f"{path.name} has no render details to change. Render it again to record them.")
    return record


# Joins a flagged "expected → heard" into the story's sound-alikes, so the word check takes them as the same word;
# returns the group they're now in.
def add_sound_alike(story: Story, mismatch: str) -> list[str]:
    word, arrow, heard = (part.strip() for part in mismatch.partition(" → "))
    if not arrow or not word or not heard or "(" in word + heard:
        raise ValueError(f"“{mismatch}” isn't one word heard as another, so it can't be a sound-alike. Dismiss it instead.")
    pronunciations = story.pronunciations()
    groups = merge_sound_alikes(pronunciations.sounds_like, [word, heard])
    story.write_pronunciations(pronunciations.model_copy(update={"sounds_like": groups}))
    return groups[-1]


# A flag you dismissed already: the same one, or one inside a run you dismissed ("met → mat" in "kris met → chris mat").
def _was_dismissed(mismatch: str, dismissed: list[str]) -> bool:
    want, _, have = mismatch.partition(" → ")
    inside = lambda part, run: f" {part} " in f" {run} "
    return any(inside(want, w) and inside(have, h) for w, _, h in (d.partition(" → ") for d in dismissed))


# Reviews kept takes again without generating or transcribing: what Whisper heard is compared with the chunk's text
# under today's word check, respellings and sound-alikes, words you dismissed stay dismissed, and pause and length are
# judged again. Takes with nothing heard on record are left alone. Returns how many takes changed.
def recheck_takes(story: Story, takes: list[tuple[Chunk, Path]]) -> int:
    same_words = story.pronunciations().same_words()
    changed = 0
    for chunk, path in takes:
        record = story.render_record(path)
        if not record or not record.attempts or record.attempts[record.kept].heard is None:
            continue
        take = record.attempts[record.kept]
        mismatches = [m for m in word_mismatches(chunk.text, take.heard or "", same_words) if not _was_dismissed(m, take.dismissed)]
        rechecked = _rechecked(record, {"mismatches": mismatches})
        if rechecked != record:
            story.write_render_record(path, rechecked)
            changed += 1
    return changed


# The record with its kept take changed and checked again: plausible when no word is wrong, no pause is too long, and
# its length suits its text.
def _rechecked(record: RenderRecord, update: dict) -> RenderRecord:
    take = record.attempts[record.kept].model_copy(update=update)
    take.plausible = take.accepted or not take.mismatches and take.longest_pause <= MAX_PAUSE_SECONDS and not implausible_duration(record.text, take.seconds)
    attempts = [take if i == record.kept else a for i, a in enumerate(record.attempts)]
    return record.model_copy(update={"attempts": attempts})


# Reads "1-100; 101-200" as chunk index groups, one output file per group.
def parse_parts(spec: str, total: int) -> list[set[int]]:
    groups = [group for group in spec.split(";") if group.strip()]
    if not groups:
        raise ValueError("Type chunk ranges to stitch, e.g. 1-100; 101-200 for two files.")
    return [parse_chunk_numbers(group, total) for group in groups]


def part_name(indexes: set[int]) -> str:
    return f"story_{format_chunk_numbers(indexes).replace(', ', '_')}.mp3"


# The audio each rendered chunk is heard with, in its players and the stitch: denoised when asked and through the voice
# effect the script puts it under and its line's overlay, else the chunk as rendered.
def heard(story: Story, chunks: list[Chunk], paths: list[Path], denoise: bool) -> list[Path]:
    return [treated(path, effect, denoise, story.path(HEARD), overlay)
            for path, effect, overlay in zip(paths, chunk_effects(story, chunks), chunk_overlays(story, chunks))]


# Joins chunks with their pauses into one mp3.
def assemble(chunks: list[Chunk], paths: list[Path], output: Path):
    sample_rate = sf.info(paths[0]).samplerate
    pieces = []
    for chunk, path in zip(chunks, paths):
        pieces.append(load_trimmed(path))
        pieces.append(np.zeros(int(chunk.pause_after * sample_rate), dtype=np.float32))
    sf.write(output, np.concatenate(pieces), sample_rate, format="MP3")
