from typing import cast

from story_speak.core.schema import DELIVERIES, EVENT_TAGS, NARRATOR, AttributedParagraph, AttributedSpan, Delivery, EventTag, SegmentedParagraph, SegmentEdit, Span, SpanKind
from story_speak.text.segment import split_spans
from story_speak.core.store import Story

QUOTES = "\"“”"


# Gives every line one speaker says to another; with reattribute, the lines are flagged for review and their paragraphs
# marked to attribute again. Returns only the paragraphs that changed.
def rename_speaker(rows: list[AttributedParagraph], old: str, new: str, reattribute: bool = False) -> list[AttributedParagraph]:
    changed = []
    for row in rows:
        if not any(span.speaker == old for span in row.spans):
            continue
        row = row.model_copy(deep=True)
        for span in row.spans:
            if span.speaker == old:
                span.speaker, span.needs_review = new, span.needs_review or reattribute
        row.reattribute = row.reattribute or reattribute
        changed.append(row)
    return changed


# Moves a speaker's script lines to another after a cast change, so the script never names someone who isn't in the cast;
# the paragraphs saved get new fingerprints, which outdates their chunks. Returns the paragraphs that changed.
def reassign_lines(story: Story, old: str, new: str, reattribute: bool = False) -> list[int]:
    moved = rename_speaker(story.attributed(), old, new, reattribute)
    for row in moved:
        story.save_attributed(row)
    return [row.paragraph for row in moved]


def _span_of(row: AttributedParagraph, span_id: str) -> AttributedSpan:
    span = next((s for s in row.spans if s.id == span_id), None)
    if span is None:
        raise ValueError(f"No line {span_id} in paragraph {row.paragraph}. Click a line in the script to pick it.")
    return span


# A hand edit to one script line: its speaker and delivery, or skipping it; the line is then settled and needs no review.
def edit_span(row: AttributedParagraph, span_id: str, speaker: str, delivery: str, skip: bool) -> AttributedParagraph:
    if delivery not in DELIVERIES:
        raise ValueError(f"Delivery must be one of {', '.join(DELIVERIES)}.")
    row = row.model_copy(deep=True)
    span = _span_of(row, span_id)
    if span.kind == "narration" and speaker != NARRATOR:
        raise ValueError("Narration is always read by the narrator. Change the speaker of a dialogue line instead.")
    if skip:
        span.action = "drop"
    else:
        span.action = "rewrite" if span.text != span.source else "keep"
    span.speaker, span.delivery, span.needs_review, span.edited = speaker, cast(Delivery, delivery), False, True
    span.suggested = None
    if span.kind == "dialogue":
        span.speaker_confidence = 1.0
    return row


# Takes or turns down the attribute model's suggested drop or rewrite of a narration line; either way it's settled.
def answer_suggestion(row: AttributedParagraph, span_id: str, take: bool) -> AttributedParagraph:
    span = _span_of(row, span_id)
    if span.suggested is None:
        raise ValueError(f"Line {span_id} has no suggestion. Edit it on its paragraph's Segments card instead.")
    row = edit_span(row, span_id, span.speaker, span.delivery, take and not span.suggested)
    if take and span.suggested:
        line = _span_of(row, span_id)
        line.action, line.text = "rewrite", span.suggested
    return row


# Gives a line to a speaker, or confirms the one it has, keeping its delivery and whether it's skipped.
def set_speaker(row: AttributedParagraph, span_id: str, speaker: str) -> AttributedParagraph:
    span = _span_of(row, span_id)
    return edit_span(row, span_id, speaker, span.delivery, span.action == "drop")


# Sets the one sound before or after a dialogue line, or clears it with an empty tag.
def set_sound(row: AttributedParagraph, span_id: str, side: str, tag: str) -> AttributedParagraph:
    if side not in ("before", "after"):
        raise ValueError("Side must be before or after the line.")
    if tag and tag not in EVENT_TAGS:
        raise ValueError(f"Sound must be one of {', '.join(EVENT_TAGS)}, or none.")
    row = row.model_copy(deep=True)
    span = _span_of(row, span_id)
    if span.kind == "narration":
        raise ValueError("Narration takes no sounds; Turbo reads a tag mid-narration as dead air. Put it on a dialogue line.")
    sounds = [cast(EventTag, tag)] if tag else []
    if side == "before":
        span.tags = sounds
    else:
        span.end_tags = sounds
    span.edited = True
    return row


# The paragraph's earlier edit (or its spans as segment split them) to edit further, and where span_id sits in it.
def _span_in_edit(row: SegmentedParagraph, earlier: SegmentEdit | None, span_id: str) -> tuple[SegmentEdit, int]:
    edit = earlier.model_copy(deep=True) if earlier else SegmentEdit(paragraph=row.paragraph, based_on=row.text, spans=row.spans)
    index = next((i for i, s in enumerate(edit.spans) if s.id == span_id), None)
    if index is None:
        raise ValueError(f"No span {span_id} in paragraph {row.paragraph}. Refresh the page and pick it again.")
    return edit, index


# A narration span that is speech the quotes missed, made dialogue with its words as they are.
def is_speech(row: SegmentedParagraph, earlier: SegmentEdit | None, span_id: str) -> SegmentEdit:
    edit, index = _span_in_edit(row, earlier, span_id)
    span = edit.spans[index]
    if span.kind == "dialogue":
        raise ValueError(f"Span {span_id} is already dialogue.")
    edit.spans[index] = Span(id=span.id, kind="dialogue", text=span.text.strip(QUOTES).strip() or span.text)
    return edit


# A dialogue span that isn't speech (a quoted term, an inch mark's runaway quote) put back, in its quotes, into the
# narration on either side of it, on top of the paragraph's earlier edit.
def not_speech(row: SegmentedParagraph, earlier: SegmentEdit | None, span_id: str) -> SegmentEdit:
    edit, index = _span_in_edit(row, earlier, span_id)
    if edit.spans[index].kind == "narration":
        raise ValueError(f"Span {span_id} is already narration.")
    joins = lambda i: 0 <= i < len(edit.spans) and edit.spans[i].kind == "narration" and edit.spans[i].id not in edit.skipped
    first = index - 1 if joins(index - 1) else index
    last = index + 1 if joins(index + 1) else index
    merged = edit.spans[first : last + 1]
    text = " ".join(f'"{s.text}"' if s.id == span_id else s.text for s in merged)
    edit.spans[first : last + 1] = [Span(id=merged[0].id, kind="narration", text=text)]
    edit.skipped = [s for s in edit.skipped if s not in {m.id for m in merged}]
    return edit


# The paragraph split again by the current segmenter, replacing its stored spans and any hand edits to them.
def resplit(row: SegmentedParagraph) -> SegmentEdit:
    return SegmentEdit(paragraph=row.paragraph, based_on=row.text, spans=split_spans(row.text, row.paragraph))


# A hand edit to one segment span, on top of the paragraph's earlier edit: its words, narration or dialogue, or skipping
# it; quotes typed into the words split the span at them. Attribute then redoes just that paragraph, since its spans no
# longer match the script's.
def edit_segment(row: SegmentedParagraph, earlier: SegmentEdit | None, span_id: str, text: str, kind: str, skip: bool) -> SegmentEdit:
    if kind not in ("narration", "dialogue"):
        raise ValueError("A span is either narration or dialogue.")
    edit, index = _span_in_edit(row, earlier, span_id)
    span, words = edit.spans[index], " ".join(text.split())
    if not words.strip(QUOTES) and not skip:
        raise ValueError("A span needs some words. Tick Skip to leave it out instead.")
    pieces = split_spans(words, row.paragraph) if any(q in words for q in QUOTES) else []
    if not pieces:
        pieces = [Span(id=span_id, kind=cast(SpanKind, kind), text=words.strip(QUOTES).strip() or span.text)]
    ids = [span_id] if len(pieces) == 1 else [f"{span_id}{chr(ord('a') + n)}" for n in range(len(pieces))]
    replaced = [Span(id=i, kind=p.kind, text=p.text) for i, p in zip(ids, pieces)]
    edit.spans[index : index + 1] = replaced
    edit.skipped = [s for s in edit.skipped if s != span_id] + (ids if skip else [])
    return edit
