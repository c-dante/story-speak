import colorsys
import difflib
import hashlib
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import soundfile as sf
from story_speak.audio.processing import MAX_PAUSE_SECONDS, duration_problem, treated, trimmed_seconds
from story_speak.text.chapters import ChapterRange, chapter_of, chapter_ranges, speakers_in, summary_is_current, tally
from story_speak.core.util import format_numbers
from story_speak.runtime.jobs import Job, JobRunner, remaining_seconds
from story_speak.audio.effects import effect_named, heard_effect, load_library, strength_problem
from story_speak.audio.voice_changes import chunk_effects, chunk_overlays, glide_marks, line_effects, line_overlays
from story_speak.audio.render import assemble, heard, speak, chunk_states, format_chunk_numbers, parse_parts, part_name, respell
from story_speak.cast.reviews import REVIEWS, StoryFiles
from story_speak.core.schema import (
    AUDIO,
    CAST,
    CHAPTERS,
    CHUNKS,
    FULL_RUN,
    NARRATOR,
    ORIGINAL,
    PARTS,
    HEARD,
    STORY_AUDIO,
    UNKNOWN,
    AttributedParagraph,
    AttributedSpan,
    Cast,
    Character,
    Chunk,
    CleanedParagraph,
    EffectLibrary,
    Narrator,
    QuestionRecord,
    RenderAttempt,
    RenderRecord,
    ReviewQuestion,
    SegmentedParagraph,
    SpanKind,
    SpanQuestion,
    VoiceChange,
)
from story_speak.text.segment import split_paragraphs
from story_speak.core.store import Story, StoryError, VoiceLab, slug
from story_speak.runtime.story_jobs import chunking, rendering as render_jobs
from story_speak.audio.voices import library_voices, resolve_voice, speaker_sampling, voice_library, voice_owner

PAGE_SIZE = 40
SAMPLE_TARGET_CHARS = 100
BANNER_LINGER_SECONDS = 600
LIVE_TAIL_SECONDS = 6
BUILT_IN = "built-in"
SAME_VOICE = "same as narration"
TABS = ["chapters", "clean", "segments", "cast", "script", "chunks", "questions", "output", "run", "storage"]


def stories(work_root: Path) -> list[str]:
    return sorted(p.name for p in work_root.iterdir() if p.is_dir()) if work_root.is_dir() else []


# The story picker's entries as (name, label): each story, with its branches indented under it by title.
def story_picker(work_root: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []

    def add_branches(story: Story, depth: int):
        for branch in story.branches():
            entries.append((branch.name, " " * depth + "↳ " + branch.info().title))
            add_branches(branch, depth + 1)

    for name in stories(work_root):
        entries.append((name, name))
        add_branches(Story(work_root / name), 0)
    return entries


@lru_cache(maxsize=256)
def _file_seconds(path: str, modified: float) -> float | None:
    try:
        return sf.info(path).duration
    except sf.LibsndfileError:
        return None


# The length of a story's rendered audio, or None without any.
def story_audio_seconds(story: Story) -> float | None:
    path = story.path(STORY_AUDIO)
    return _file_seconds(str(path), path.stat().st_mtime) if path.is_file() else None


# Each cast member by how many lines they speak, most first, the narrator under the name they speak by.
def speakers_by_lines(rows: list[AttributedParagraph], cast: Cast | None) -> list[tuple[str, int]]:
    spoken = Counter(s.speaker for row in rows for s in row.spans if s.kind == "dialogue" and s.action != "drop")
    named = [c.name for c in cast.characters] if cast else []
    narrator = [NARRATOR] if spoken[NARRATOR] or (cast and cast.narrator.names) else []
    return [(narrator_name(cast) if name == NARRATOR else name, spoken[name])
            for name in sorted([*narrator, *named], key=lambda name: -spoken[name])]


# One story for the Stories page: its size, chapters, speakers, audio, open questions, and the first pass of a full run
# that isn't up to date. Words and lines count the script as read, so a skipped line counts for nothing.
def story_row(story: Story) -> dict:
    rows = story.attributed()
    words = Counter({row.paragraph: sum(len(s.text.split()) for s in row.spans if s.action != "drop") for row in rows})
    chapters = [{"title": r.title, "words": sum(words[p] for p in r.segments)} for r in chapter_ranges_of(story)]
    return {
        "name": story.name, "branches": len(story.branches()), "open_questions": len(story.open_questions()),
        "next": next((p.name for p in FULL_RUN if story.status(p.name) != "current"), None),
        "words": sum(words.values()), "lines": sum(s.action != "drop" for row in rows for s in row.spans),
        "chapters": chapters, "speakers": speakers_by_lines(rows, cast_of(story)),
        "audio": story_audio_seconds(story), "audio_current": story.status("render") == "current",
        "created": day(story.created()), "updated": day(story.updated()),
    }


def story_rows(work_root: Path) -> list[dict]:
    return [story_row(Story(work_root / name)) for name in stories(work_root)]


# The cast to show, or None when there isn't one or it can't be read (noted on the story, so the page still opens).
def cast_of(story: Story) -> Cast | None:
    try:
        return story.cast() if story.has(CAST) else None
    except StoryError as e:
        story.skip(e)
        return None


def chunks_of(story: Story) -> list[Chunk]:
    try:
        return story.chunk_plan().chunks if story.has(CHUNKS) else []
    except StoryError as e:
        story.skip(e)
        return []


# A name as part of an element id, readable and different for every different name: slug alone merges "Mr. Hale" with
# "Mr Hale" and every name with no Latin letters, so htmx swapped one card's update into all of them.
def dom_id(name: str) -> str:
    return f"{slug(name)}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"


def speakers_of(cast: Cast | None) -> list[str]:
    return [NARRATOR, *(c.name for c in cast.characters)] if cast else [NARRATOR]


# What the first-person narrator goes by on the lines they speak: their first name, or "narrator" while unnamed.
def narrator_name(cast: Cast | None) -> str:
    return cast.narrator.names[0] if cast and cast.narrator.names else NARRATOR


# A speaker's color: narration sits grey in the background, and the narrator's spoken lines take the text color.
def speaker_color(speaker: str, speakers: list[str], kind: SpanKind = "dialogue", chosen: dict[str, str] | None = None) -> str:
    if speaker == NARRATOR:
        return "var(--muted)" if kind == "narration" else "var(--text)"
    if speaker == UNKNOWN or speaker not in speakers:
        return "#dc2626"
    return (chosen or {}).get(speaker) or name_color(speaker)


# The color a name picks for itself, the same whoever else is in the cast; hues near the unknown speaker's red are skipped.
def name_color(speaker: str) -> str:
    hue = 20 + int(hashlib.sha1(speaker.encode()).hexdigest()[:8], 16) % 320
    red, green, blue = colorsys.hls_to_rgb(hue / 360, 0.5, 0.65)
    return "#" + "".join(f"{round(c * 255):02x}" for c in (red, green, blue))


CAST_PALETTE = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd", "#8c564b", "#e377c2", "#bcbd22", "#17becf",
                "#1b9e77", "#e7298a", "#e6ab02"]


# Each character's color: the one they chose, else their name's palette slot or the next free one, in cast order.
def cast_colors(cast: Cast | None) -> dict[str, str]:
    if not cast:
        return {}
    colors = {c.name: c.color for c in cast.characters if c.color}
    taken = set(colors.values())
    for character in (c for c in cast.characters if not c.color):
        preferred = int(hashlib.sha1(character.name.encode()).hexdigest()[:8], 16) % len(CAST_PALETTE)
        slots = CAST_PALETTE[preferred:] + CAST_PALETTE[:preferred]
        colors[character.name] = next((s for s in slots if s not in taken), None) or name_color(character.name)
        taken.add(colors[character.name])
    return colors


def matches(query: str, *texts: str) -> bool:
    return not query or any(query.lower() in t.lower() for t in texts)


@dataclass
class Page:
    items: list
    number: int
    count: int
    total: int


# One page of items; any requested page outside 1..count lands on the nearest real one.
# The page holding a paragraph, given each item's paragraph in order; a paragraph with no item (not attributed yet,
# say) lands on the page of the next one.
def page_holding(paragraphs: list[int], at: int) -> int:
    index = next((i for i, p in enumerate(paragraphs) if p >= at), max(0, len(paragraphs) - 1))
    return index // PAGE_SIZE + 1



def paginate(items: list, page: int | str | None) -> Page:
    count = max(1, -(-len(items) // PAGE_SIZE))
    try:
        number = min(max(1, int(page or 1)), count)
    except (TypeError, ValueError):
        number = 1
    return Page(items[(number - 1) * PAGE_SIZE : number * PAGE_SIZE], number, count, len(items))


# Word-level diff as one run of (kind, text) pieces in reading order: kind is "same", "removed" or "added", and what was
# removed comes just before what replaced it.
def inline_diff(before: str, after: str) -> list[tuple[str, str]]:
    old, new = before.split(), after.split()
    runs = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if op == "equal":
            runs.append(("same", " ".join(old[i1:i2])))
            continue
        if i2 > i1:
            runs.append(("removed", " ".join(old[i1:i2])))
        if j2 > j1:
            runs.append(("added", " ".join(new[j1:j2])))
    return runs


# A cleaned paragraph's diff against its original: the flagged rewrite waiting for review, else the text in use.
def clean_sides(row: CleanedParagraph) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    return word_diff(row.original, " ".join(row.rewrite or row.cleaned))


# The same diff as each side's own runs: the before side without what was added, the after side without what was removed.
def word_diff(before: str, after: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    runs = inline_diff(before, after)
    return [r for r in runs if r[0] != "added"], [r for r in runs if r[0] != "removed"]


def clean_rows(story: Story, query: str) -> list[CleanedParagraph]:
    return [r for r in story.cleaned() if matches(query, r.original, *r.cleaned)]


# The cleaned text just before and after each of these paragraphs, for reviewing a flagged one in its place.
def clean_neighbours(story: Story, paragraphs: list[int]) -> dict[int, tuple[str, str]]:
    text = {r.paragraph: " ".join(r.cleaned) for r in story.cleaned()}
    return {p: (text.get(p - 1, ""), text.get(p + 1, "")) for p in paragraphs}


def segment_rows(story: Story, query: str, only: set[int] | None = None) -> list[SegmentedParagraph]:
    return [r for r in story.segments() if matches(query, r.text) and (only is None or r.paragraph in only)]


# Segment paragraphs the next segment run will change: their text no longer matches the cleaned paragraph at the same
# place (a clean edit, accept or keep-original changed it, or a split shifted the ones after it). Empty while segment
# is up to date.
def segments_out_of_date(story: Story) -> set[int]:
    if story.status("segment") != "stale":
        return set()
    cleaned = [" ".join(text.split()) for row in story.cleaned() for text in row.cleaned if text.strip()]
    return {r.paragraph for r in story.segments() if r.paragraph >= len(cleaned) or " ".join(r.text.split()) != cleaned[r.paragraph]}


# What a Segments card shows beside its spans: its hand edit and whether attribute has to redo it (only once it was
# attributed, so a story not attributed yet isn't badged throughout); and the out-of-date paragraphs for its filter.
def paragraph_cards(story: Story) -> dict:
    attributed = {row.paragraph for row in story.attributed()}
    return {
        "edits": story.segment_edits(), "again": set(story.unattributed()) & attributed,
        "stale_segments": segments_out_of_date(story),
    }


def script_rows(story: Story, query: str) -> list[AttributedParagraph]:
    spoken_as = narrator_name(cast_of(story))
    searched = lambda s: f"{spoken_as if s.speaker == NARRATOR and s.kind == 'dialogue' else ''} {s.speaker} {s.source} {s.text}"
    return [r for r in story.attributed() if matches(query, *map(searched, r.spans))]


def find_span(story: Story, span_id: str) -> tuple[AttributedParagraph, AttributedSpan]:
    for row in story.attributed():
        span = next((s for s in row.spans if s.id == span_id), None)
        if span:
            return row, span
    raise ValueError(f"No line {span_id} in this story's script. Run attribute first.")


def _chip(story: Story, pass_name: str, detail: str, attention: bool = False) -> dict:
    status = story.status(pass_name)
    state = {"not run": "missing", "incomplete": "stale", "stale": "stale", "current": ""}[status]
    state = "attention" if attention and not state else state
    labels = {"not run": "not run", "incomplete": "unfinished", "stale": "out of date"}
    return {"name": pass_name, "state": state, "detail": labels[status] if state in ("missing", "stale") else detail}


# Each pass's status above the tabs, each linking to its tab filtered to what's left to do there.
def status_chips(story: Story) -> list[dict]:
    cleaned, segments, attributed = story.cleaned(), story.segments(), story.attributed()
    chunks, cast = chunks_of(story), cast_of(story)
    flagged = sum(1 for r in cleaned if r.problems)
    review = len(script_to_review(story, attributed))
    chunk_states = Counter(state for state, _ in story_chunk_states(story, chunks, cast))
    open_questions = len(story.open_questions())
    dialogue = sum(1 for r in segments for s in r.spans if s.kind == "dialogue")
    worst = next((s for s in ("broken", "outdated", "missing") if chunk_states[s]), "")
    base = f"/story/{quote(story.name)}"
    chips = [
        (_chip(story, "clean", f"{len(cleaned)} paragraphs, {flagged} flagged", flagged > 0), "clean" + ("?show=flagged" if flagged else "")),
        (_chip(story, "segment", f"{len(segments)} paragraphs, {dialogue} dialogue"), "segments"),
        (_chip(story, "cast", f"{len(cast.characters) if cast else 0} characters"), "cast"),
        (_chip(story, "attribute", f"{len(attributed)}/{len(segments)} paragraphs, {review} to review", review > 0),
         "script" + ("?show=review" if review else "")),
        (_chip(story, "chunk", f"{len(chunks)} chunks"), "chunks"),
        (_chip(story, "render", f"{chunk_states['current']}/{len(chunks)} chunks current"), "chunks" + (f"?state={worst}" if worst else "")),
        ({"name": "questions", "state": "attention" if open_questions else "", "detail": f"{open_questions} open"}, "questions"),
    ]
    return [{**chip, "href": f"{base}/{target}"} for chip, target in chips]


# Script paragraphs with something to look at: a line flagged for review or with an open speaker question, or attribute
# has to redo the paragraph.
def script_to_review(story: Story, attributed: list[AttributedParagraph]) -> set[int]:
    again = {*story.unattributed(), *(q.data.paragraph for q in open_questions(story, "speaker"))}
    return {r.paragraph for r in attributed if r.reattribute or r.paragraph in again or any(s.needs_review for s in r.spans)}


# The speakers to offer on each line with an open speaker question, by span id: the likeliest few as (name, percent),
# most likely first, and always the line's current speaker.
def speaker_choices(story: Story) -> dict[str, list[tuple[str, int | None]]]:
    current = {span.id: span.speaker for row in story.attributed() for span in row.spans}
    choices = {}
    for question in open_questions(story, "speaker"):
        scores, span_id = question.data.scores, question.data.span
        names = sorted(scores, key=lambda name: -scores[name])[:SPEAKER_CHOICES]
        names += [current[span_id]] if span_id in current and current[span_id] not in names else []
        choices[span_id] = [(name, round(scores[name] * 100) if name in scores else None) for name in names]
    return choices


@lru_cache(maxsize=4096)
def _audio_seconds(path: str, modified: float) -> float:
    return trimmed_seconds(Path(path))


# What's wrong with a chunk's audio length for its text ("too long", "too short"), or "" when it fits.
def length_problem(chunk: Chunk, path: Path) -> str:
    return duration_problem(chunk.text, _audio_seconds(str(path), path.stat().st_mtime))


# Each chunk's audio state: current, outdated, missing, or broken (right key but its kept take fails the checks, and
# you haven't accepted it as it is).
def story_chunk_states(story: Story, chunks: list[Chunk], cast: Cast | None) -> list[tuple[str, Path | None]]:
    if not cast or not chunks:
        return [("missing", None)] * len(chunks)
    clips = [resolve_voice(cast, story.work, c.speaker, c.delivery, c.kind).clip for c in chunks]
    checked = []
    for chunk, (state, path) in zip(chunks, chunk_states(story, chunks, clips, story.render_settings())):
        if state == "current" and path and path.exists():
            take = kept_take(story, path)
            accepted = take is not None and take.accepted
            if not accepted and ((take and not take.plausible) or length_problem(chunk, path)):
                state = "broken"
        checked.append((state, path))
    return checked


# Each broken chunk with its kept take's audio.
def broken_takes(story: Story) -> list[tuple[Chunk, Path]]:
    chunks = chunks_of(story)
    states = story_chunk_states(story, chunks, cast_of(story))
    return [(chunk, path) for chunk, (state, path) in zip(chunks, states) if state == "broken" and path]


# What script lines show beyond their own record, by span id: the effect each line's speaker is heard through on it
# (line_effect), the changes set on it (changes_at) and the speakers to offer it (line_choices); the library's effects
# for the change form; and the name for the lines the narrator speaks.
def script_line_marks(story: Story) -> dict:
    changes_at: dict[str, list[VoiceChange]] = {}
    for change in story.voice_changes():
        changes_at.setdefault(change.span_id, []).append(change)
    library = load_library()
    gliding, unended = glide_marks(story)
    return {"line_effect": line_effects(story, library), "line_overlay": line_overlays(story, library),
            "line_glide": gliding, "unended_glides": unended,
            "changes_at": changes_at, "line_choices": speaker_choices(story),
            "effects": library.effects, "narrator_name": narrator_name(cast_of(story))}


# A cast member's voice changes in story order, each with whether its line is still in the script (a change on a line
# that's gone counts for nothing until it's set again) and whether its effect is still in the library.
def voice_changes_of(story: Story, speaker: str, library: EffectLibrary) -> list[dict]:
    in_script = {span.id for row in story.attributed() for span in row.spans}
    return [{"change": c, "gone": c.span_id not in in_script, "missing": bool(c.effect) and not effect_named(library, c.effect)}
            for c in story.voice_changes() if c.speaker == speaker]


# Every voice change by the segment paragraph its line is in.
def voice_changes_by_paragraph(story: Story) -> dict[int, list[VoiceChange]]:
    found: dict[int, list[VoiceChange]] = {}
    for change in story.voice_changes():
        found.setdefault(change.paragraph, []).append(change)
    return found


# Stitches each group of chunks into its own mp3 under parts/, refusing a group with chunks that have no current audio.
def stitch_parts(story: Story, spec: str) -> list[Path]:
    chunks = chunks_of(story)
    if not chunks:
        raise ValueError("No chunks yet. Run the chunk pass, then render.")
    groups = parse_parts(spec, len(chunks))
    states = story_chunk_states(story, chunks, cast_of(story))
    unready = sorted({i for group in groups for i in group if states[i][0] not in ("current", "broken")})
    if unready:
        raise ValueError(f"Chunks {format_chunk_numbers(set(unready))} have no current audio. Render them first.")
    written = []
    for group in groups:
        order = sorted(group)
        output = story.path(PARTS) / part_name(group)
        output.parent.mkdir(exist_ok=True)
        chosen = [chunks[i] for i in order]
        paths = [path for i in order if (path := states[i][1])]
        assemble(chosen, heard(story, chosen, paths, story.render_options().denoise), output)
        written.append(output)
    return written


# Stitched parts in story order, by the first chunk in their name (story_121-240.mp3 after story_1-120.mp3).
def parts_of(story: Story) -> list[Path]:
    folder = story.path(PARTS)
    first_chunk = lambda part: int(match.group()) if (match := re.search(r"\d+", part.stem)) else 0
    return sorted(folder.glob("*.mp3"), key=first_chunk) if folder.is_dir() else []


# The take a chunk's audio came from, with what its checks found when it was rendered.
def kept_take(story: Story, path: Path | None) -> RenderAttempt | None:
    record = story.render_record(path) if path else None
    return record.attempts[record.kept] if record and record.attempts else None


def on_story(job: Job, story: str) -> bool:
    return job.scope == "story" and job.subject == story


# A queued or running job on this story, which may be reading or writing its files; None while it has none.
def busy_with(runner: JobRunner, story: str) -> Job | None:
    return next((j for j in runner.jobs if on_story(j, story) and j.status in ("queued", "running")), None)


# The chunk being rendered right now for this story, from the running job's progress, or None.
def rendering_chunk(runner: JobRunner, story: str) -> int | None:
    job = runner.running()
    if not job or not on_story(job, story) or job.current != "render" or not job.progress or job.progress.step != "Chunk":
        return None
    return job.progress.n - 1


# True while a job on this story includes chunk or render, and for a few seconds after, so the chunk list keeps
# refreshing itself.
def chunks_live(runner: JobRunner, story: str) -> bool:
    recent = time.time() - LIVE_TAIL_SECONDS
    return any(
        on_story(job, story) and {"chunk", "render"} & set(job.step_names)
        and (job.status in ("queued", "running") or (job.finished or 0) > recent)
        for job in runner.jobs
    )


def render_details(story: Story, path: Path | None) -> RenderRecord | None:
    return story.render_record(path) if path else None


CHUNK_STATES = ("current", "outdated", "missing", "broken")


# One page of the Chunks tab, narrowed by a search and by an audio state (state, one of CHUNK_STATES, or "" for all).
def chunk_page(runner: JobRunner, story: Story, query: str, page, at: int | None = None, state: str = "",
               segments: frozenset[int] | None = None) -> dict:
    cast = cast_of(story)
    chunks = chunks_of(story)
    states = story_chunk_states(story, chunks, cast)
    rendering = rendering_chunk(runner, story.name)
    waiting = render_jobs(runner, story.name)
    if rendering is not None and (job := runner.running()):
        waiting[rendering + 1] = job
    state = state if state in CHUNK_STATES else ""
    spoken_as = narrator_name(cast)
    heard_as = lambda c: spoken_as if c.speaker == NARRATOR and c.kind == "dialogue" else c.speaker
    indexed = [i for i, c in enumerate(chunks) if matches(query, c.speaker, heard_as(c), c.text) and state in ("", states[i][0])
               and (segments is None or c.paragraph in segments)]
    if at is not None:
        page = page_holding([chunks[i].paragraph for i in indexed], at)
    shown = paginate(indexed, page)
    effects, overlays, denoise = chunk_effects(story, chunks), chunk_overlays(story, chunks), story.render_options().denoise
    rows = [
        {"index": i, "number": i + 1, "chunk": chunks[i],
         "state": "rendering" if i == rendering else "queued" if i + 1 in waiting else states[i][0], "job": waiting.get(i + 1),
         "path": path, "details": render_details(story, path), "effect": effect, "overlay": overlay,
         "length": length_problem(chunks[i], path) if states[i][0] == "broken" and path else "",
         "heard": treated(path, effect, denoise, story.path(HEARD), overlay) if path and path.exists() else path}
        for i in shown.items
        for path, effect, overlay in [(states[i][1], effects[i], overlays[i])]
    ]
    counts = Counter(state for state, _ in states)
    stale = {i for i, (s, _) in enumerate(states) if s != "current"}
    return {
        "page": shown, "rows": rows, "speakers": speakers_of(cast), "narrator_name": spoken_as, "live": chunks_live(runner, story.name),
        "counts": [(s, counts[s]) for s in CHUNK_STATES if counts[s] or s == state], "state": state,
        "stale": format_chunk_numbers(stale), "stale_count": len(stale), "total": len(chunks),
        "broken": format_chunk_numbers({i for i, (s, _) in enumerate(states) if s == "broken"}),
        "paused": format_chunk_numbers(long_pauses(story, states)), "retry": story.render_options().retry,
        "chunking": chunking(runner, story.name),
    }


# Chunks whose current audio has a pause inside it past MAX_PAUSE_SECONDS: the ones trimming pauses would fix.
def long_pauses(story: Story, states: list[tuple[str, Path | None]]) -> set[int]:
    paused = set()
    for index, (state, path) in enumerate(states):
        take = kept_take(story, path) if state in ("current", "broken") else None
        if take and take.longest_pause > MAX_PAUSE_SECONDS:
            paused.add(index)
    return paused


# Index of the chunk that best demonstrates a speaker's delivery: that delivery if they have it, near a listenable length.
def sample_chunk(chunks: list[Chunk], speaker: str, delivery: str, kind: SpanKind) -> int | None:
    own = [i for i, c in enumerate(chunks) if c.speaker == speaker and c.kind == kind]
    matching = [i for i in own if chunks[i].delivery == delivery] or own
    return min(matching, key=lambda i: abs(len(chunks[i].text) - SAMPLE_TARGET_CHARS), default=None)


# A random line for a preview: the speaker's own in this delivery, else any of theirs, else anyone's dialogue.
def random_line(chunks: list[Chunk], speaker: str, delivery: str, kind: SpanKind) -> str:
    own = [c for c in chunks if c.speaker == speaker and c.kind == kind]
    pool = [c for c in own if c.delivery == delivery] or own or [c for c in chunks if c.kind == "dialogue"]
    return random.choice(pool).text if pool else ""


# What a speaker's lines mostly are: the narrator narrates, characters speak.
def usual_kind(speaker: str) -> SpanKind:
    return "narration" if speaker == NARRATOR else "dialogue"


def voice_note(cast: Cast, work: Path, speaker: str, delivery: str, kind: SpanKind) -> str:
    resolved = resolve_voice(cast, work, speaker, delivery, kind)
    who = f"{speaker} speaking" if speaker == NARRATOR and kind == "dialogue" else speaker
    if resolved.clip is None:
        return f"{who} uses the built-in voice."
    fallback = "" if resolved.used == delivery else f" (no {delivery}.wav, so it falls back to {resolved.used})"
    return f"{who} · {delivery} uses {resolved.clip.parent.name}/{resolved.clip.name}{fallback}."


# A sample line for a speaker's delivery and kind, its rendered chunk if it has one, and which clip that line uses.
# A line already in the box is kept; it plays as a rendered chunk only if that chunk says it in this delivery. A trial
# effect (a name, "" for none, and a strength) carries over; without one, a rendered chunk starts with the effect the
# script gives it.
def preview_sample(story: Story, cast: Cast, speaker: str, delivery: str, kind: SpanKind, line: str = "",
                   effect: str | None = None, strength: float = 1) -> dict:
    chunks = chunks_of(story)
    line = " ".join(line.split())
    if line:
        index = next((i for i, c in enumerate(chunks) if c.speaker == speaker and c.kind == kind and c.text == line), None)
    else:
        index = sample_chunk(chunks, speaker, delivery, kind)
        line = chunks[index].text if index is not None else ""
    source, playing = None, ""
    if index is not None and chunks[index].delivery == delivery:
        source = next(iter(sorted(story.path(AUDIO).glob(f"{index + 1:04d}_*.wav"))), None)
        playing = f" Playing rendered chunk {index + 1}." if source else ""
        scripted = chunk_effects(story, [chunks[index]])[0]
        if effect is None and scripted:
            effect, strength = scripted.effect.name, scripted.strength
    effect = effect or ""
    unchunked = "" if chunks else " Sample from script needs chunks; run the chunk pass first."
    note = voice_note(cast, story.work, speaker, delivery, kind) + playing + unchunked
    return {"delivery": delivery, "kind": kind, "line": line, "source": source, "note": note, "effect": effect,
            "strength": strength, "effects": load_library().effects,
            "audio": preview_heard(story, source, effect, strength) if source else None}


# Speaks one line in a speaker's resolved voice, with the story's respellings and the speaker's sampling; cached under
# work/previews. Returns the take as spoken; preview_heard plays it as the story would.
def preview_clip(story: Story, tts_url: str, speaker: str, delivery: str, kind: SpanKind, text: str) -> Path:
    cast = story.cast()
    resolved = resolve_voice(cast, story.work, speaker, delivery, kind)
    spoken = respell(" ".join(text.split()), story.pronunciations().respellings)
    sampling = speaker_sampling(cast, speaker, story.render_settings().sampling)
    return speak(tts_url, spoken, resolved.clip, sampling, story.path("previews"), f"{slug(speaker)}_{delivery}")


# A preview's take (a spoken preview or a rendered chunk of this story) as the story would hear it: denoised when the
# story's audio is, through a trial effect at a strength ("" for none). No model runs, so a new effect or strength, or
# an edit to the effect itself, plays at once.
def preview_heard(story: Story, source: Path, effect: str, strength: float) -> Path:
    library = load_library()
    found = effect_named(library, effect) if effect else None
    if effect and found is None:
        raise ValueError(f"No effect called {effect}. Pick one from the list.")
    if found and strength_problem(found, strength):
        raise ValueError(strength_problem(found, strength))
    folders = [story.path("previews").resolve(), story.path(AUDIO).resolve()]
    if not source.is_file() or not any(source.resolve().is_relative_to(folder) for folder in folders):
        raise ValueError("That take isn't one of this story's previews or chunks any more. Speak the line again.")
    return treated(source, heard_effect(library, effect, strength), story.render_options().denoise, story.path(HEARD))


# Where each speaker has lines: the story itself, then each of its branches by title, as (label, count, tab link).
MAIN_STORY = "main story"


def lines_by_story(story: Story) -> dict[str, list[tuple[str, int, str]]]:
    def walk(folder: Story, label: str):
        yield folder, label
        for branch in folder.branches():
            yield from walk(branch, branch.info().title)

    where: dict[str, list[tuple[str, int, str]]] = {}
    for owner, label in walk(story, MAIN_STORY):
        counts = Counter(s.speaker for row in owner.attributed() for s in row.spans if s.action != "drop")
        for speaker, count in counts.items():
            where.setdefault(speaker, []).append((label, count, f"/story/{quote(owner.name)}/script?q={quote(speaker)}"))
    return where


# The order speakers first speak or narrate in the main story's script, skipped lines left out.
def first_appearances(story: Story) -> dict[str, int]:
    order: dict[str, int] = {}
    for row in story.attributed():
        for span in row.spans:
            if span.action != "drop":
                order.setdefault(span.speaker, len(order))
    return order


# Who else in the cast uses each voice, built-in included, so a picker can show duplicates; the speaker's own uses are left out.
def voice_users(cast: Cast, speaker: str) -> dict[str, list[str]]:
    uses = [(NARRATOR, NARRATOR, cast.narrator.voice), *((c.name, c.name, c.voice) for c in cast.characters)]
    if cast.narrator.dialogue_voice:
        uses.append((NARRATOR, f"{NARRATOR} (speaking)", cast.narrator.dialogue_voice))
    users: dict[str, list[str]] = {}
    for owner, label, voice in uses:
        if owner != speaker:
            users.setdefault(voice or BUILT_IN, []).append(label)
    return users


def _library_choices(library: Path) -> tuple[list[str], dict]:
    voices = library_voices(library)
    return [BUILT_IN, *voices], {v: VoiceLab(library / v).profile() for v in voices}


# Every other speaker's voice pickers, for redrawing their options after one speaker's voice changes.
def voice_pickers(story: Story, cast: Cast, changed: str) -> list[dict]:
    voices, profiles = _library_choices(voice_library(cast, story.work))
    pickers = []
    for speaker in speakers_of(cast):
        if speaker == changed:
            continue
        _, entry = voice_owner(cast, speaker)
        narrator = isinstance(entry, Narrator)
        pickers.append({
            "name": speaker, "narrator": narrator, "voices": voices, "profiles": profiles,
            "users": voice_users(cast, speaker), "voice": entry.voice or BUILT_IN,
            "dialogue_voice": (entry.dialogue_voice if narrator else None) or SAME_VOICE,
        })
    return pickers


def speaker_card(story: Story, cast: Cast, speaker: str, chunks: list[Chunk], where: list[tuple[str, int, str]] | None = None,
                 first: int | None = None) -> dict:
    _, entry = voice_owner(cast, speaker)
    narrator = speaker == NARRATOR
    library = voice_library(cast, story.work)
    folder = library / entry.voice if entry.voice else None
    speaking_voice = entry.dialogue_voice if isinstance(entry, Narrator) else None
    speaking_folder = library / speaking_voice if speaking_voice else None
    needed: Counter[tuple[bool, str, str]] = Counter()
    for chunk in chunks:
        resolved = resolve_voice(cast, story.work, chunk.speaker, chunk.delivery, chunk.kind)
        if resolved.speaker == speaker:
            needed[(chunk.speaker == NARRATOR and chunk.kind == "dialogue", chunk.delivery, resolved.used)] += 1
    needs = [
        {"delivery": delivery, "count": count, "used": used, "speaking": speaking,
         "fallback": used not in (delivery, "default") or (used == "default" and delivery != "neutral")}
        for (speaking, delivery, used), count in needed.most_common()
    ]
    own = Counter(c.delivery for c in chunks if c.speaker == speaker and c.kind == usual_kind(speaker))
    names = entry.names if isinstance(entry, Narrator) else entry.aliases
    effects = load_library()
    voices, profiles = _library_choices(library)
    base = effect_named(effects, entry.base_effect) if entry.base_effect and entry.base_strength else None
    return {
        "clip_effect": {"name": base.name, "strength": entry.base_strength} if base else None,
        "name": speaker, "narrator": narrator, "voice": entry.voice or BUILT_IN,
        "dialogue_voice": speaking_voice or SAME_VOICE,
        "names": ", ".join(names), "description": entry.description, "base_effect": entry.base_effect,
        "base_strength": entry.base_strength, "effects": effects.effects,
        "color": speaker_color(speaker, speakers_of(cast), usual_kind(speaker), cast_colors(cast)),
        "chosen_color": entry.color if isinstance(entry, Character) else None,
        "position": speakers_of(cast).index(speaker), "first": first,
        "found_in": entry.found_in if isinstance(entry, Character) else None,
        "voices": voices, "profiles": profiles,
        "voice_users": voice_users(cast, speaker),
        "clips": sorted(folder.glob("*.wav")) if folder and folder.is_dir() else [], "folder": folder,
        "speaking_clips": sorted(speaking_folder.glob("*.wav")) if speaking_folder and speaking_folder.is_dir() else [],
        "needs": needs, "where": where or [], "lines": next((n for label, n, _ in where or [] if label == MAIN_STORY), 0), "voice_changes": voice_changes_of(story, speaker, effects),
        "sampling": entry.sampling, "story_sampling": story.render_settings().sampling,
        "others": [NARRATOR, *(c.name for c in cast.characters if c.name != speaker)],
        "preview": preview_sample(story, cast, speaker, own.most_common(1)[0][0] if own else "neutral", usual_kind(speaker)),
    }


SPEAKER_CHOICES = 3
QUESTION_TOPICS = {"speaker": "speakers", "narrator": "narrator", "narration": "narration",
                   "clean": "clean"}


def question_topic(question: ReviewQuestion) -> str:
    return REVIEWS[question.kind].topic(question)


# The open questions on one topic, or all of them for no topic.
def open_questions(story: Story, topic: str = "") -> list[ReviewQuestion]:
    return [q for q in story.open_questions() if not topic or question_topic(q) == topic]


# A question framed for display: where it is (its original paragraph and that paragraph's first segment paragraph,
# both None for a whole-story question) and what each option does.
def question_card(files: StoryFiles, segment_of: dict[int, int], question: ReviewQuestion) -> dict:
    review = REVIEWS[question.kind]
    original = review.paragraph(files, question)
    segment = None
    if isinstance(question, SpanQuestion):
        segment = question.data.paragraph
    elif original is not None:
        segment = segment_of.get(original)
    speaker = question_topic(question) == "speaker"
    guess = question.options[0].label if speaker else ""
    if guess.startswith(NARRATOR):
        guess = narrator_name(files.cast) + guess.removeprefix(NARRATOR)
    return {"question": question, "original": original, "segment": segment, "effects": review.effects(files, question),
            "speaker": speaker, "guess": guess}


def question_cards(story: Story, topic: str = "") -> list[dict]:
    files, segment_of = StoryFiles(story), story.paragraph_map()["segment_of"]
    return [question_card(files, segment_of, q) for q in open_questions(story, topic)]


# Each topic with open questions, as (topic, label, count), in the order they're worth working through.
def question_topics(story: Story) -> list[tuple[str, str, int]]:
    counts = Counter(question_topic(q) for q in story.open_questions())
    return [(topic, label, counts[topic]) for topic, label in QUESTION_TOPICS.items() if counts[topic]]


def answered_questions(story: Story) -> list[QuestionRecord]:
    return [record for record in story.questions() if record.status != "open"]


# Every text layer of one original paragraph for its own page: the clean card, then the segment, script and chunk text
# of each paragraph clean made of it. Those later layers are left out while segment is out of date, since until it runs
# their numbers can belong to other text. What's out of date names the paragraphs each text pass would redo.
def paragraph_layers(story: Story, original: int) -> dict:
    cleaned = {r.paragraph: r for r in story.cleaned()}
    if original not in cleaned:
        raise ValueError(f"No cleaned paragraph {original}. Run clean first, or pick a paragraph from the Clean tab.")
    row = cleaned[original]
    numbers = sorted(cleaned)
    position = numbers.index(original)
    segmented = story.status("segment") == "current"
    mine = sorted(p for p, o in story.paragraph_map()["clean_of"].items() if o == original) if segmented else []
    attributed = {r.paragraph: r for r in story.attributed()}
    chunks = [{"number": i + 1, "chunk": c} for i, c in enumerate(chunks_of(story)) if c.paragraph in mine]
    return {
        "row": row, "sides": clean_sides(row), "original_number": original,
        "previous": numbers[position - 1] if position else None, "next": numbers[position + 1] if position + 1 < len(numbers) else None,
        "count": len(numbers), "segmented": segmented,
        "segment_rows": [r for r in story.segments() if r.paragraph in mine],
        "script_rows": [attributed[p] for p in mine if p in attributed],
        **script_line_marks(story),
        "chunk_rows": chunks,
        "to_attribute": format_numbers(set(story.unattributed()) & set(mine)),
        "to_chunk": format_numbers(set(story.unchunked()) & set(mine)),
        "questions": [c for c in question_cards(story) if c["original"] == original],
        "in_chapter": chapter_of(chapter_ranges_of(story), original),
    }


def chapter_ranges_of(story: Story) -> list[ChapterRange]:
    count = len(split_paragraphs(story.original())) if story.has(ORIGINAL) else len(story.cleaned())
    return chapter_ranges(story.chapters(), count, story.paragraph_map()["clean_of"])


# The chapter a tab is filtered to (?chapter=N, counted from 1), or None for the whole story (no or an empty value).
def chapter_filter(story: Story, chapter: str | int | None) -> ChapterRange | None:
    if chapter in (None, ""):
        return None
    try:
        number = int(chapter)
    except ValueError:
        raise ValueError(f"Can't read chapter “{chapter}”. Use a chapter number, counted from 1.")
    ranges = chapter_ranges_of(story)
    if not 1 <= number <= len(ranges):
        raise ValueError(f"No chapter {number}; this story has {len(ranges)}. Pick one from the Chapters tab.")
    return ranges[number - 1]


def chapter_starts(story: Story) -> dict[int, ChapterRange]:
    return {r.start: r for r in chapter_ranges_of(story)}


# Where each chapter starts in segment numbers, for the dividers on Segments, Script and Chunks.
def chapter_segment_starts(story: Story) -> dict[int, ChapterRange]:
    return {min(r.segments): r for r in chapter_ranges_of(story) if r.segments}


# One pass's cell on a chapter row; params filter its tab to what the count counts (only while there's something).
def _cell(name: str, tab: str, count: int, label: str, **params: str) -> dict:
    return {"name": name, "tab": tab, "count": count, "label": label if count else "clear", "params": params if count else {}}


OPENING_CHARS = 120


# A paragraph's first words, to recognise it in a list.
def _opening(row: CleanedParagraph) -> str:
    text = " ".join(" ".join(row.cleaned).split())
    return text if len(text) <= OPENING_CHARS else text[:OPENING_CHARS].rsplit(" ", 1)[0] + " …"


# One Chapters-tab row per chapter: what's left in each pass within its range, its open questions, who speaks in it,
# its summary, and the chunk range its range actions use. Rows stay in story order; each carries the passes it has work
# in (or "clear") as filter keys, and the filter chips count the chapters with each.
def chapter_rows(story: Story) -> dict:
    cleaned = {r.paragraph: r for r in story.cleaned()}
    attributed = {r.paragraph: r for r in story.attributed()}
    unattributed, unchunked = set(story.unattributed()), set(story.unchunked())
    chunks = chunks_of(story)
    states = story_chunk_states(story, chunks, cast_of(story))
    chunked = {c.paragraph for c in chunks}
    cards = question_cards(story)
    branch_points = [(b.info().after.chapter_end, b.name, b.info().title) for b in story.branches()]
    segmented = story.segments()
    ranges = chapter_ranges_of(story)
    rows = []
    for r in ranges:
        script = [attributed[p] for p in sorted(r.segments) if p in attributed]
        uncleaned = sum(1 for p in r.originals if p not in cleaned)
        flagged = sum(1 for p in r.originals if p in cleaned and cleaned[p].problems)
        to_attribute = len(r.segments & unattributed)
        review = sum(1 for row in script for s in row.spans if s.needs_review)
        to_chunk = len((r.segments & unchunked) | ({row.paragraph for row in script} - chunked))
        mine = [i for i, c in enumerate(chunks) if c.paragraph in r.segments]
        not_current = [i for i in mine if states[i][0] != "current"]
        questions = [c for c in cards if c["original"] is not None and r.start <= c["original"] < r.end]
        worst = next((s for s in ("broken", "outdated", "missing") if any(states[i][0] == s for i in not_current)), "")
        cells = [
            _cell("clean", "clean", uncleaned + flagged, ", ".join(filter(None, [
                f"{flagged} flagged" if flagged else "", f"{uncleaned} not cleaned" if uncleaned else ""])),
                  **({"show": "flagged"} if flagged else {})),
            _cell("attribute", "script", to_attribute + review, ", ".join(filter(None, [
                f"{to_attribute} to attribute" if to_attribute else "", f"{review} to review" if review else ""])), show="review"),
            _cell("chunk", "chunks", to_chunk, f"{to_chunk} to chunk"),
            _cell("render", "chunks", len(not_current), f"{len(not_current)} not current", **({"state": worst} if worst else {})),
            _cell("questions", "questions", len(questions), f"{len(questions)} open"),
        ]
        filters = [c["name"] for c in cells if c["count"]] or ["clear"]
        openings = [(p, _opening(cleaned[p]) if p in cleaned else "") for p in r.originals]
        rows.append({
            "range": r, "cells": cells, "speakers": speakers_in(script), "filters": " ".join(filters), "openings": openings,
            "summary": r.chapter.summary, "summary_current": summary_is_current(r.chapter.summary, script),
            "summarizable": bool(r.segments) and r.segments <= attributed.keys(),
            "chunks": format_chunk_numbers(set(mine)), "not_current": format_chunk_numbers(set(not_current)),
            "next": ranges[r.number] if r.number < len(ranges) else None,
            "branches": [(name, title) for end, name, title in branch_points if end == r.end],
            "tally": tally([s for s in segmented if s.paragraph in r.segments]),
        })
    counts = Counter(key for row in rows for key in row["filters"].split())
    filter_chips = [(key, counts[key]) for key in [*(c["name"] for c in rows[0]["cells"]), "clear"]] if rows else []
    return {"chapter_rows": rows, "filter_chips": filter_chips, "whole_story": [c for c in cards if c["original"] is None],
            "has_chapters": story.has(CHAPTERS), "cast_speakers": speakers_of(cast_of(story)), **suggested_chapters(story, cleaned)}


# The model's suggested chapters, each with the opening words of the paragraph it starts at and whether it's taken
# (a chapter with a title already starts there); stale once the cleaned text changed after they were found.
def suggested_chapters(story: Story, cleaned: dict[int, CleanedParagraph]) -> dict:
    found = story.chapter_suggestions()
    if found is None:
        return {"suggestions": None}
    titled = {c.start for c in story.chapters().chapters if c.title}
    rows = []
    for s in found.suggestions:
        rows.append({"s": s, "taken": s.start in titled, "opening": _opening(cleaned[s.start]) if s.start in cleaned else ""})
    return {"suggestions": rows, "suggestions_stale": story.status("chapters") == "stale"}


# A timestamp as a day, like "Nov 6, 2026"; empty without one.
def day(timestamp: float | None) -> str:
    return time.strftime("%b %-d, %Y", time.localtime(timestamp)) if timestamp else ""


def duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{seconds:02d}" if minutes >= 60 else f"{minutes}:{seconds:02d}"


# The running job for the banner, with its pass's progress; after it ends, its result for a few minutes or until
# dismissed; None when idle.
def job_banner(runner: JobRunner) -> dict | None:
    cut_off = next((j for j in reversed(runner.jobs) if j.status == "interrupted" and not j.dismissed), None)
    job = runner.running() or cut_off or next((j for j in reversed(runner.jobs) if j.status != "queued"), None)
    if not job:
        return None
    if job is cut_off:
        return {"id": job.id, "label": job.label, "status": job.status, "message": job.message, "queued": 0}
    queued = sum(1 for j in runner.jobs if j.status == "queued")
    banner = {"id": job.id, "label": job.label, "status": job.status, "message": job.message, "queued": queued}
    if job.status != "running":
        return banner if not job.dismissed and time.time() - (job.finished or 0) < BANNER_LINGER_SECONDS else None
    banner["elapsed"] = duration(time.time() - (job.started or time.time()))
    if job.progress:
        completed, total = job.progress.n - 1, job.progress.of
        banner.update(step=f"{job.progress.step} {job.progress.n}/{total}", percent=round(100 * completed / total))
        left = remaining_seconds(job.ticks, job.progress, time.time())
        banner["remaining"] = duration(left) if left is not None else None
    return banner


def _tail(log: Path | None) -> str:
    return "\n".join(log.read_text(errors="replace").splitlines()[-200:]) if log and log.exists() else ""


# A job's log for the banner's log dialog; None once it has dropped out of the jobs the runner keeps.
def job_log(runner: JobRunner, job_id: int) -> dict | None:
    job = next((j for j in runner.jobs if j.id == job_id), None)
    return {"job": job, "tail": _tail(job.log)} if job else None


# The running or latest job with its log, and the jobs queued behind it.
def job_panel(runner: JobRunner) -> dict:
    job = runner.running() or next((j for j in reversed(runner.jobs) if j.status != "queued"), None)
    started = time.strftime("%H:%M:%S", time.localtime(job.started)) if job and job.started else ""
    return {"job": job, "tail": _tail(job.log if job else None), "started": started,
            "queued": [j for j in runner.jobs if j.status == "queued"]}
