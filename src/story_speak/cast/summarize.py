import re

from story_speak.cast.attribution import describe_cast, strict_object
from story_speak.cast.cast_edits import set_description
from story_speak.text.chapters import ChapterRange, chapter_ranges, script_fingerprint, speakers_in
from story_speak.core.util import tagged
from story_speak.core.schema import NARRATOR, AttributedParagraph, Cast, Chapters, ChapterSummary
from story_speak.text.segment import split_paragraphs
from story_speak.core.store import Story

SUMMARIZE_SYSTEM = """You summarize one chapter of a story in two ways.

"beats": notes for someone planning what happens next. Short sentences in story order, each one event, decision or
turn in a relationship. Only what the chapter's script shows happening: no interpretation, no quotes, nothing from
earlier chapters except to say what changed. Usually three to eight beats; fewer for a short chapter.

"blurb": one to three sentences for a table of contents, the way an episode listing describes an episode: who is
involved, where, and the situation the chapter opens on or turns around. Don't give away how it turns out, any
reveal, or the ending; someone who hasn't read the chapter should still want to.

In both, name the characters as the cast list names them, and call the first-person narrator by name if the cast
gives one, else "the narrator"."""

SUMMARIZE_SCHEMA = strict_object({
    "beats": {"type": "array", "items": {"type": "string"}, "minItems": 1},
    "blurb": {"type": "string"},
})
BLURB_MAX_SENTENCES = 3
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


# The blurb as one line, cut to its first three sentences if the model wrote more.
def tidy_blurb(text: str) -> str:
    return " ".join(_SENTENCE_RE.split(" ".join(text.split()))[:BLURB_MAX_SENTENCES])


# The chapter's script as the model reads it: narration as prose, dialogue as Speaker: "line", dropped lines left out.
def script_text(rows: list[AttributedParagraph]) -> str:
    lines = []
    for row in rows:
        for span in row.spans:
            if span.action != "drop":
                lines.append(f'{span.speaker}: "{span.text}"' if span.kind == "dialogue" else span.text)
    return "\n".join(lines)


def summarize_prompt(cast: Cast, previous_beats: list[str], rows: list[AttributedParagraph]) -> str:
    earlier = "\n".join(f"- {beat}" for beat in previous_beats) or "(this is the first chapter, or the one before has no summary)"
    return f"Cast:\n{describe_cast(cast)}\n\nThe chapter before, in beats:\n{earlier}\n\nThis chapter's script:\n{script_text(rows)}"


def _rows_in(r: ChapterRange, attributed: dict[int, AttributedParagraph]) -> list[AttributedParagraph] | None:
    if not r.segments or not r.segments <= attributed.keys():
        return None
    return [attributed[p] for p in sorted(r.segments)]


# Summarizes the chapters numbered (counted from 1), or every chapter without a current summary, in story order so each
# can lean on the beats of the one before. A chapter not fully attributed is skipped and named. Returns what it did,
# a line per chapter. Each summary is saved as soon as it's made, re-reading chapters.json so edits made meanwhile stay,
# and progress(n, total) is called before each, so the page showing the chapters can redraw as they land.
def summarize_chapters(story: Story, client, numbers: set[int] | None = None, progress=lambda n, total: None) -> list[str]:
    cast = story.cast()
    attributed = {row.paragraph: row for row in story.attributed()}
    count = len(split_paragraphs(story.original()))
    ranges = chapter_ranges(story.chapters(), count, story.paragraph_map()["clean_of"])
    unknown = sorted((numbers or set()) - {r.number for r in ranges})
    if unknown:
        raise ValueError(f"No chapter {', '.join(map(str, unknown))}; this story has {len(ranges)}.")

    def wanted(r: ChapterRange) -> bool:
        rows, summary = _rows_in(r, attributed), r.chapter.summary
        current = rows is not None and summary is not None and bool(summary.blurb) and summary.made_from == script_fingerprint(rows)
        return r.number in numbers if numbers else not current

    todo = [r for r in ranges if wanted(r)]
    report, previous_beats = [], []
    for r in ranges:
        rows = _rows_in(r, attributed)
        summary = r.chapter.summary
        if r in todo and rows is None:
            report.append(f"{r.title}: skipped, not every paragraph is attributed yet. Run attribute first.")
        elif r in todo and rows is not None:
            progress(todo.index(r) + 1, len(todo))
            reply = client.complete_json(SUMMARIZE_SYSTEM, summarize_prompt(cast, previous_beats, rows), SUMMARIZE_SCHEMA)
            beats = [" ".join(b.split()) for b in reply["beats"] if b.strip()]
            summary = ChapterSummary(cast=speakers_in(rows), beats=beats, blurb=tidy_blurb(reply["blurb"]), made_from=script_fingerprint(rows))
            _save_summary(story, r.start, summary)
            report.append(f"{r.title}: {len(beats)} beats")
        previous_beats = summary.beats if summary else []
    return report


DESCRIBE_SYSTEM = """You write one character's entry in a story's cast list: what they look like and how they come
across, so they can be voiced and written true to themselves.

The material comes in tagged sections: <story> (each chapter's summary, for context only), <characters> (the cast as
listed now), <lines> (things this character says) and <passages> (paragraphs they appear in). The task names the
character.

Give two short parts, a few plain words each:
- appearance: how they look: build, age, hair, dress. "Tall, broad, grey beard, work boots."
- affect: how they come across and talk. "Gruff, slow to smile, few words."
No story content: no events, plans or relationships; the chapter summaries hold those. Only what the material shows;
leave out what it doesn't."""

DESCRIBE_SCHEMA = strict_object({"appearance": {"type": "string"}, "affect": {"type": "string"}})


# One part of a description as a short sentence: whitespace tidied, a capital first, one full stop at the end.
def _part(text: str) -> str:
    text = " ".join(text.split()).rstrip(". ")
    return f"{text[:1].upper()}{text[1:]}." if text else ""
DESCRIBE_LINES = 12
DESCRIBE_PASSAGES = 8


# Up to count items spread evenly across the list, so a long story is sampled from start to end.
def _spread(items: list[str], count: int) -> list[str]:
    if len(items) <= count:
        return items
    return [items[round(n * (len(items) - 1) / (count - 1))] for n in range(count)]


def _describe_prompt(story: Story, cast: Cast, speaker: str) -> str:
    summaries = []
    for n, chapter in enumerate(story.chapters().chapters, 1):
        if chapter.summary:
            beats = "\n".join(f"- {beat}" for beat in chapter.summary.beats)
            summaries.append(f"Chapter {n}: {chapter.title or 'untitled'}. {chapter.summary.blurb}\n{beats}")
    lines = [s.text for row in story.attributed() for s in row.spans if s.speaker == speaker and s.kind == "dialogue"]
    if speaker == NARRATOR:
        passages = [row.text for row in story.segments() if row.spans and all(s.kind == "narration" for s in row.spans)]
        who = 'the first-person narrator ("I")'
    else:
        character = next(c for c in cast.characters if c.name == speaker)
        named = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in [character.name, *character.aliases]) + r")\b", re.IGNORECASE)
        passages = [row.text for row in story.segments() if named.search(row.text)]
        who = speaker
    return "\n\n".join([
        tagged("story", "\n\n".join(summaries) or "(no chapter summaries yet)"),
        tagged("characters", describe_cast(cast)),
        tagged("lines", "\n".join(f"- {line}" for line in _spread(lines, DESCRIBE_LINES)) or "(none)"),
        tagged("passages", "\n\n".join(_spread(passages, DESCRIBE_PASSAGES)) or "(none)"),
        f"Describe {who} for the cast list.",
    ])


# Has llama describe one speaker, their appearance then their affect, from their lines and the paragraphs they're in;
# the cast with that description in place, for the caller to save.
def describe_speaker(story: Story, client, speaker: str) -> Cast:
    cast = story.cast()
    if speaker != NARRATOR and not any(c.name == speaker for c in cast.characters):
        raise ValueError(f"{speaker} isn't in {story.name}'s cast. Refresh the Cast tab.")
    reply = client.complete_json(DESCRIBE_SYSTEM, _describe_prompt(story, cast, speaker), DESCRIBE_SCHEMA)
    return set_description(cast, speaker, " ".join(p for p in (_part(reply["appearance"]), _part(reply["affect"])) if p))


def _save_summary(story: Story, start: int, summary: ChapterSummary):
    chapters = story.chapters()
    if start not in {c.start for c in chapters.chapters}:
        raise ValueError(f"The chapter starting at paragraph {start} was merged away while it was being summarized.")
    story.write_chapters(Chapters(chapters=[c.model_copy(update={"summary": summary}) if c.start == start else c for c in chapters.chapters]))
