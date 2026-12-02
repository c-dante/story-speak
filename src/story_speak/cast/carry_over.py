from dataclasses import dataclass, field
from difflib import SequenceMatcher

from story_speak.cast.attribution import apply_labels, narration_only_labels, speaker_lookup
from story_speak.cast.reviews import settle_questions
from story_speak.core.schema import UNKNOWN, AttributedParagraph, AttributedSpan, SegmentedParagraph, Span
from story_speak.core.store import Story

SIMILAR_TEXT = 0.6


# The script moved onto new segments: every row, how the changed paragraphs' lines fared (the same text, close text, or
# new), and which line ids moved, old to new.
@dataclass
class Carried:
    rows: list[AttributedParagraph]
    moved: dict[str, str] = field(default_factory=dict)
    exact: int = 0
    close: int = 0
    new: int = 0


# Pairs lines in order within a stretch that changed: each new line takes the likeliest later old line of its kind.
def _close_lines(old: list[AttributedSpan], new: list[Span]) -> dict[str, AttributedSpan]:
    paired, start = {}, 0
    for span in new:
        scored = [(SequenceMatcher(a=o.source, b=span.text).ratio(), i) for i, o in enumerate(old) if i >= start and o.kind == span.kind]
        score, index = max(scored, default=(0, 0))
        if score >= SIMILAR_TEXT:
            paired[span.id] = old[index]
            start = index + 1
    return paired


# Matches old lines to new ones across the whole story, by text and order rather than paragraph number, so a paragraph
# added above doesn't lose anything. Returns the lines with the same text and those with close text, by new line id.
def _matched(old: list[AttributedSpan], new: list[Span]) -> tuple[dict[str, AttributedSpan], dict[str, AttributedSpan]]:
    before, after = [(s.kind, s.source) for s in old], [(s.kind, s.text) for s in new]
    exact, close = {}, {}
    for op, i1, i2, j1, j2 in SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if op == "equal":
            exact.update({span.id: match for span, match in zip(new[j1:j2], old[i1:i2])})
        elif op == "replace":
            close.update(_close_lines(old[i1:i2], new[j1:j2]))
    return exact, close


# An old line on its new text, keeping its review. A rewrite only survives the text it was written from, and a speaker
# only while they're in the cast; losing either flags the line. A suggestion only survives the text it was made for.
def _carried(old: AttributedSpan, new: Span, same_text: bool, speakers: set[str]) -> AttributedSpan:
    rewrite_lost = old.action == "rewrite" and not same_text
    speaker = old.speaker if old.speaker in speakers else UNKNOWN
    return old.model_copy(update={
        "id": new.id, "source": new.text, "text": old.text if same_text else new.text,
        "speaker": speaker, "action": "keep" if rewrite_lost else old.action,
        "suggested": old.suggested if same_text else None,
        "needs_review": old.needs_review or rewrite_lost or speaker == UNKNOWN,
    })


# Moves the script onto changed segments without a model: paragraphs in `todo` are rebuilt from the old lines that match
# them, every other row stays, and a line with no match gets what the text's own rules say (a dialogue line they can't
# place stays unknown and flagged, never guessed).
def carry_over(previous: list[AttributedParagraph], segments: list[SegmentedParagraph], todo: set[int],
               lookup: dict[str, str]) -> Carried:
    exact, close = _matched([s for row in previous for s in row.spans], [s for p in segments for s in p.spans])
    speakers, kept = set(lookup.values()), {row.paragraph: row for row in previous}
    carried = Carried(rows=[])
    for position, paragraph in enumerate(segments):
        if paragraph.paragraph not in todo:
            carried.rows.append(kept[paragraph.paragraph])
            continue
        labels = [label for label, s in zip(narration_only_labels(paragraph), paragraph.spans) if s.kind == "narration"]
        before = segments[position - 1] if position else None
        after = segments[position + 1] if position + 1 < len(segments) else None
        spans = []
        for span, fresh in zip(paragraph.spans, apply_labels(paragraph, labels, lookup, before, after).spans):
            old = exact.get(span.id) or close.get(span.id)
            spans.append(_carried(old, span, span.id in exact, speakers) if old else fresh)
            carried.exact += span.id in exact
            carried.close += span.id in close and span.id not in exact
            carried.new += not old
            if old and old.id != span.id:
                carried.moved[old.id] = span.id
        carried.rows.append(AttributedParagraph(paragraph=paragraph.paragraph, spans=spans))
    return carried


# Carries the script onto changed segments and says what happened. Paragraphs named in `only` match just their own old
# lines and nothing else is touched; otherwise lines can follow their text anywhere in the story. The script as it was is
# kept in attributed.jsonl.before-carry.
def carry_script(story: Story, only: set[int] | None = None) -> str:
    story.require("attribute")
    rows, segments, todo = story.attributed(), story.script_segments(), set(story.unattributed())
    if only is not None:
        todo &= only
    if not todo:
        return "The script already matches the segments; nothing to carry over."
    story.keep_attributed_copy("before-carry")
    lookup = speaker_lookup(story.cast())
    if only is None:
        carried = carry_over(rows, segments, todo, lookup)
    else:
        carried = carry_over([r for r in rows if r.paragraph in todo], [s for s in segments if s.paragraph in todo], todo, lookup)
        carried.rows = sorted({**{r.paragraph: r for r in rows}, **{r.paragraph: r for r in carried.rows}}.values(), key=lambda r: r.paragraph)
    story.write_attributed(carried.rows)
    follow_moved_lines(story, carried)
    settle_questions(story)
    return (f"Carried {len(todo)} paragraph{'s' if len(todo) != 1 else ''}: {carried.exact} lines unchanged, {carried.close} with "
            f"changed text, {carried.new} new; {len(carried.moved)} line ids moved.")


# Points voice changes and open speaker questions at the lines' new ids and text; question records move all at once, as
# one line's new id can be another's old one.
def follow_moved_lines(story: Story, carried: Carried):
    where = {span.id: (row.paragraph, span) for row in carried.rows for span in row.spans}
    changes = story.voice_changes()
    moved = [c.model_copy(update={"span_id": carried.moved[c.span_id], "paragraph": where[carried.moved[c.span_id]][0]})
             if c.span_id in carried.moved else c for c in changes]
    story.write_voice_changes(moved)
    stale = []
    for question in story.open_questions("span"):
        span_id = carried.moved.get(question.data.span, question.data.span)
        if span_id in where and (span_id != question.data.span or where[span_id][1].source != question.editable):
            stale.append((question, span_id))
    for question, _ in stale:
        story.record_question(question, "settled")
    for question, span_id in stale:
        paragraph, span = where[span_id]
        data = question.data.model_copy(update={"span": span_id, "paragraph": paragraph})
        story.record_question(question.model_copy(update={"id": f"span:{span_id}", "editable": span.source, "data": data}), "open")
