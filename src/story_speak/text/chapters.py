import hashlib
import re
from dataclasses import dataclass

from story_speak.core.schema import (
    AttributedParagraph, Chapter, Chapters, ChapterSuggestion, ChapterSuggestions, ChapterSummary, SegmentedParagraph,
)

HEADING_MAX_CHARS = 60
_BREAK_RE = re.compile(r"^[\W_]+$")
_HEADING_RE = re.compile(r"^(?:(?:chapter|part|book)\s+[\w-]+\b[^.!?]*|prologue|epilogue|interlude)[.:]?$", re.IGNORECASE)


def is_break(text: str) -> bool:
    return bool(_BREAK_RE.match(text.strip()))


def is_heading(text: str) -> bool:
    text = text.strip()
    return len(text) <= HEADING_MAX_CHARS and bool(_HEADING_RE.match(text))


# Chapters from the original paragraphs: one starts after each break mark (***, ---, ~) and at each heading line
# ("Chapter 3", "Part II: Baker Street"), titled by its heading. Only the first chapter when there are neither.
def suggest_chapters(paragraphs: list[str]) -> Chapters:
    titles: dict[int, str] = {0: ""}
    for i, text in enumerate(paragraphs):
        if is_heading(text):
            titles[i] = text.strip().rstrip(".:")
        elif is_break(text) and i + 1 < len(paragraphs):
            titles.setdefault(i + 1, "")
    return Chapters(chapters=[Chapter(start=start, title=title) for start, title in sorted(titles.items())])


def start_chapter(chapters: Chapters, at: int) -> Chapters:
    if at in {c.start for c in chapters.chapters}:
        raise ValueError(f"A chapter already starts at paragraph {at}.")
    return Chapters(chapters=sorted([*chapters.chapters, Chapter(start=at)], key=lambda c: c.start))


# Joins a chapter into the one before it, which keeps its title and summary (outdated now, as its script grew).
def merge_with_previous(chapters: Chapters, start: int) -> Chapters:
    if start == 0:
        raise ValueError("The first chapter has no chapter before it to merge into.")
    if start not in {c.start for c in chapters.chapters}:
        raise ValueError(f"No chapter starts at paragraph {start}.")
    return Chapters(chapters=[c for c in chapters.chapters if c.start != start])


def rename_chapter(chapters: Chapters, start: int, title: str) -> Chapters:
    if start not in {c.start for c in chapters.chapters}:
        raise ValueError(f"No chapter starts at paragraph {start}.")
    return Chapters(chapters=[c.model_copy(update={"title": " ".join(title.split())}) if c.start == start else c for c in chapters.chapters])


# Your corrections to a chapter's summary: its blurb, and its beats one per line. It stays made from the same script.
def edit_summary(chapters: Chapters, start: int, blurb: str, beats_text: str) -> Chapters:
    chapter = next((c for c in chapters.chapters if c.start == start), None)
    if chapter is None:
        raise ValueError(f"No chapter starts at paragraph {start}.")
    if chapter.summary is None:
        raise ValueError(f"{chapter.title or 'This chapter'} has no summary to edit yet. Summarize it first.")
    beats = [" ".join(line.split()) for line in beats_text.splitlines() if line.strip()]
    blurb = " ".join(blurb.split())
    if not beats:
        raise ValueError("Write at least one beat, one per line.")
    if not blurb:
        raise ValueError("Write a description for the chapter list; an empty one marks the summary outdated.")
    summary = chapter.summary.model_copy(update={"blurb": blurb, "beats": beats, "edited": True})
    return Chapters(chapters=[c.model_copy(update={"summary": summary}) if c.start == start else c for c in chapters.chapters])


# Takes one suggested chapter: a new chapter at its start, or its title on the chapter already starting there if that
# one has none yet (a chapter you titled keeps your title).
def add_suggested(chapters: Chapters, suggestion: ChapterSuggestion) -> Chapters:
    existing = next((c for c in chapters.chapters if c.start == suggestion.start), None)
    if existing is None:
        added = Chapter(start=suggestion.start, title=suggestion.title)
        return Chapters(chapters=sorted([*chapters.chapters, added], key=lambda c: c.start))
    if existing.title:
        raise ValueError(f"A chapter titled “{existing.title}” already starts at paragraph {suggestion.start}.")
    return rename_chapter(chapters, suggestion.start, suggestion.title)


# Every suggested chapter as the story's chapters, replacing the ones there (with their titles and summaries).
def use_suggestions(suggestions: ChapterSuggestions) -> Chapters:
    chapters = [Chapter(start=s.start, title=s.title) for s in sorted(suggestions.suggestions, key=lambda s: s.start)]
    if not chapters or chapters[0].start != 0:
        chapters.insert(0, Chapter(start=0))
    return Chapters(chapters=chapters)


# One chapter located in every numbering: original paragraphs [start, end) and the segment paragraphs clean made of them.
@dataclass(frozen=True)
class ChapterRange:
    number: int
    chapter: Chapter
    end: int
    segments: frozenset[int]

    @property
    def start(self) -> int:
        return self.chapter.start

    @property
    def title(self) -> str:
        return self.chapter.title or f"Chapter {self.number}"

    @property
    def originals(self) -> range:
        return range(self.start, self.end)


# clean_of maps each segment paragraph to the original one it came from (Story.paragraph_map).
def chapter_ranges(chapters: Chapters, paragraph_count: int, clean_of: dict[int, int]) -> list[ChapterRange]:
    items = chapters.chapters
    ranges = []
    for n, chapter in enumerate(items):
        end = items[n + 1].start if n + 1 < len(items) else max(paragraph_count, chapter.start + 1)
        segments = frozenset(seg for seg, original in clean_of.items() if chapter.start <= original < end)
        ranges.append(ChapterRange(n + 1, chapter, end, segments))
    return ranges


def chapter_of(ranges: list[ChapterRange], original: int) -> ChapterRange | None:
    return next((r for r in ranges if r.start <= original < r.end), None)


# How a stretch of the story divides between narration and dialogue. Segment paragraphs give each line of dialogue a
# paragraph of its own, so a raw paragraph count says little; this counts narration paragraphs (no dialogue) and
# dialogue paragraphs apart, with the words in each, and the words actually spoken.
@dataclass(frozen=True)
class Tally:
    narration: int = 0
    dialogue: int = 0
    narration_words: int = 0
    dialogue_words: int = 0
    spoken_words: int = 0

    @property
    def paragraphs(self) -> int:
        return self.narration + self.dialogue

    @property
    def words(self) -> int:
        return self.narration_words + self.dialogue_words

    @property
    def spoken_share(self) -> float:
        return self.spoken_words / self.words if self.words else 0.0

    # Narration and dialogue paragraphs per beat, for a chapter whose summary has this many beats.
    def per_beat(self, beats: int) -> tuple[float, float]:
        return (self.narration / beats, self.dialogue / beats) if beats else (0.0, 0.0)


def tally(rows: list[SegmentedParagraph]) -> Tally:
    narration = [r for r in rows if not any(s.kind == "dialogue" for s in r.spans)]
    dialogue = [r for r in rows if any(s.kind == "dialogue" for s in r.spans)]
    words = lambda group: sum(len(r.text.split()) for r in group)
    spoken = sum(len(s.text.split()) for r in dialogue for s in r.spans if s.kind == "dialogue")
    return Tally(len(narration), len(dialogue), words(narration), words(dialogue), spoken)


# The chapter's script as one fingerprint, from each paragraph's own; any change to its script changes it.
def script_fingerprint(rows: list[AttributedParagraph]) -> str:
    return hashlib.sha1("|".join(f"{r.paragraph}:{r.fingerprint()}" for r in rows).encode()).hexdigest()[:12]


# Everyone with a line the script keeps, in order of their first line.
def speakers_in(rows: list[AttributedParagraph]) -> list[str]:
    seen: dict[str, None] = {}
    for row in rows:
        for span in row.spans:
            if span.action != "drop":
                seen.setdefault(span.speaker, None)
    return list(seen)


# A summary made from the chapter's script as it is now, and with a blurb (summaries made before blurbs existed lack one).
def summary_is_current(summary: ChapterSummary | None, rows: list[AttributedParagraph]) -> bool:
    return summary is not None and bool(summary.blurb) and summary.made_from == script_fingerprint(rows)
