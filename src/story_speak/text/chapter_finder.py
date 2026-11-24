from dataclasses import dataclass

from story_speak.cast.attribution import describe_cast, strict_object
from story_speak.core.schema import AttributedParagraph, Cast, ChapterSuggestion, ChapterSuggestions, CleanedParagraph

WINDOW_CHARS = 12000
OVERLAP_PARAGRAPHS = 3
PARAGRAPH_MAX_CHARS = 600
MIN_CHAPTER_PARAGRAPHS = 3

FIND_CHAPTERS_SYSTEM = """You divide a story into chapters, so a reader can find their way around it and pick up a
scene later. A new chapter starts where the scene changes: a jump in time ("The next morning", "Weeks later"), a move
to another place, or a different set of characters once the previous scene has ended. A new speaker in the same
conversation, or a new paragraph of the same scene, is not a new chapter. Chapters usually run 10 to 60 paragraphs;
a short story may have only two or three, and a stretch with no scene change has none.

You see a window of the story's numbered paragraphs, with who speaks in each when that's known. For every chapter that
starts inside the window, give:
- start: the number of its first paragraph, as shown in brackets;
- title: two to five words naming the scene, the way a book's table of contents would ("Baker Street", "The King
  Calls"); no "Chapter N", and nothing the scene hasn't shown yet;
- reason: what changes there, in a few words ("next morning, at school").
Return an empty list when no chapter starts in the window."""


def find_chapters_schema(first: int, last: int) -> dict:
    item = strict_object({
        "start": {"type": "integer", "minimum": first, "maximum": last},
        "title": {"type": "string"},
        "reason": {"type": "string"},
    })
    return strict_object({"chapters": {"type": "array", "items": item}})


# A run of original paragraphs the model reads at once, numbered as on the Clean tab.
@dataclass(frozen=True)
class Window:
    paragraphs: list[CleanedParagraph]

    @property
    def first(self) -> int:
        return self.paragraphs[0].paragraph

    @property
    def last(self) -> int:
        return self.paragraphs[-1].paragraph


def _text(row: CleanedParagraph) -> str:
    text = " ".join(" ".join(row.cleaned).split())
    return text if len(text) <= PARAGRAPH_MAX_CHARS else text[:PARAGRAPH_MAX_CHARS].rsplit(" ", 1)[0] + " …"


# Windows of about WINDOW_CHARS each over the paragraphs clean kept, each starting a few paragraphs (at most half a
# window) before the last one ended, so a scene change at a window's edge is seen with what comes before it.
def windows(rows: list[CleanedParagraph]) -> list[Window]:
    rows = [r for r in rows if _text(r)]
    result, start = [], 0
    while start < len(rows):
        end, size = start, 0
        while end < len(rows) and (end == start or size + len(_text(rows[end])) <= WINDOW_CHARS):
            size += len(_text(rows[end]))
            end += 1
        result.append(Window(rows[start:end]))
        if end == len(rows):
            break
        start = max(start + 1, end - min(OVERLAP_PARAGRAPHS, (end - start) // 2))
    return result


# Who speaks in each original paragraph, from the script when there is one (clean_of maps segment to original).
def speakers_by_paragraph(attributed: list[AttributedParagraph], clean_of: dict[int, int]) -> dict[int, list[str]]:
    speakers: dict[int, list[str]] = {}
    for row in attributed:
        names = speakers.setdefault(clean_of.get(row.paragraph, -1), [])
        for span in row.spans:
            if span.kind == "dialogue" and span.action != "drop" and span.speaker not in names:
                names.append(span.speaker)
    return speakers


def find_chapters_prompt(window: Window, total: int, cast: Cast | None, speakers: dict[int, list[str]],
                         open_chapter: ChapterSuggestion | None, opens_story: bool) -> str:
    def numbered(row: CleanedParagraph) -> str:
        who = speakers.get(row.paragraph, [])
        return f"[{row.paragraph}]{' (speaking: ' + ', '.join(who) + ')' if who else ''} {_text(row)}"

    if opens_story:
        context = f"Paragraph {window.first} opens the story, so it always starts the first chapter: include it with a title."
    elif open_chapter:
        context = f"The chapter open when this window begins is “{open_chapter.title}”, which started at paragraph {open_chapter.start}."
    else:
        context = "No chapter has been found before this window."
    cast_text = f"Cast:\n{describe_cast(cast)}\n\n" if cast else ""
    paragraphs = "\n\n".join(numbered(row) for row in window.paragraphs)
    return f"{cast_text}{context}\n\nParagraphs {window.first} to {window.last} of {total}:\n\n{paragraphs}"


# Asks the model about each window in order and joins what it found: starts outside the window are dropped, a start
# within MIN_CHAPTER_PARAGRAPHS of one already found (the same change seen from two overlapping windows) is dropped,
# and the first chapter always starts at paragraph 0, as chapters.json requires.
def find_chapters(client, rows: list[CleanedParagraph], cast: Cast | None, speakers: dict[int, list[str]],
                  progress=lambda n, total: None) -> ChapterSuggestions:
    found: list[ChapterSuggestion] = []
    spans = windows(rows)
    total = len(rows)
    for n, window in enumerate(spans, 1):
        progress(n, len(spans))
        prompt = find_chapters_prompt(window, total, cast, speakers, found[-1] if found else None, opens_story=n == 1)
        reply = client.complete_json(FIND_CHAPTERS_SYSTEM, prompt, find_chapters_schema(window.first, window.last))
        kept = {r.paragraph for r in window.paragraphs}
        for item in sorted(reply["chapters"], key=lambda item: item["start"]):
            start, title = item["start"], " ".join(item["title"].split())
            if start not in kept or not title or any(abs(start - f.start) < MIN_CHAPTER_PARAGRAPHS for f in found):
                continue
            found.append(ChapterSuggestion(start=start, title=title, reason=" ".join(item["reason"].split())))
    found.sort(key=lambda s: s.start)
    opening = spans[0].first if spans else 0
    if found and found[0].start == opening:
        found[0] = found[0].model_copy(update={"start": 0})
    elif not found or found[0].start != 0:
        found.insert(0, ChapterSuggestion(start=0, title="Opening", reason="start of the story"))
    return ChapterSuggestions(suggestions=found)
