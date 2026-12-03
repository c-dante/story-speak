from functools import cached_property
from typing import Any, Protocol

from story_speak.cast.attribution import CONTEXT_PARAGRAPHS, describe_attributed
from story_speak.cast.cast_edits import goes_by, name_narrator
from story_speak.text.cleanup import quote_dialogue
from story_speak.core.schema import (
    NARRATOR,
    UNKNOWN,
    Answer,
    AttributedParagraph,
    Cast,
    CleanData,
    CleanedParagraph,
    CleanQuestion,
    NarratorData,
    NarratorQuestion,
    Option,
    ReviewQuestion,
    SpanData,
    SpanQuestion,
)
from story_speak.cast.script_edits import reassign_lines
from story_speak.text.segment import split_paragraphs
from story_speak.core.store import Story


# The story's files that questions are checked against, each read once however many questions are checked.
class StoryFiles:
    def __init__(self, story: Story):
        self.story = story

    @cached_property
    def cast(self) -> Cast:
        return self.story.cast()

    @cached_property
    def speakers(self) -> list[str]:
        return [NARRATOR, UNKNOWN, *(c.name for c in self.cast.characters)]

    @cached_property
    def attributed(self) -> list[AttributedParagraph]:
        return self.story.attributed()

    @cached_property
    def cleaned(self) -> set[int]:
        return {row.paragraph for row in self.story.cleaned()}

    @cached_property
    def clean_of(self) -> dict[int, int]:
        return self.story.paragraph_map()["clean_of"]

    def lines_of(self, speaker: str) -> list[int]:
        return [row.paragraph for row in self.attributed for s in row.spans if s.speaker == speaker]


def _moved_lines(files: StoryFiles, speaker: str, to: str) -> str:
    paragraphs = files.lines_of(speaker)
    if not paragraphs:
        return ""
    count = len(paragraphs)
    return f", and moves {speaker}'s {count} line{'s' if count != 1 else ''} to {to}; chunk redoes {_paragraphs(paragraphs)}"


def _paragraphs(numbers: list[int]) -> str:
    unique = sorted(set(numbers))
    return f"paragraph {unique[0]}" if len(unique) == 1 else f"paragraphs {', '.join(map(str, unique))}"


# Every question is framed the same way: its problem (title, context, and where: an original paragraph, or None for
# the whole story), its answers (options, default), and the effect of each answer in a sentence, keyed by option.
# current() is the question as it stands after later changes: None once they've made it moot, or rebuilt when its
# options changed. topic() groups questions on the Questions tab.
class Review(Protocol):
    kind: str
    rerun_from: str

    def apply_to_files(self, story: Story, question: Any, answer: Answer): ...

    def current(self, files: StoryFiles, question: Any) -> ReviewQuestion | None: ...

    def topic(self, question: Any) -> str: ...

    def paragraph(self, files: StoryFiles, question: Any) -> int | None: ...

    def effects(self, files: StoryFiles, question: Any) -> dict[str, str]: ...


# A rewrite the clean pass flagged: accept it, keep the original, or edit it. It defaults to the original (its quotes
# repaired in code), so an unanswered question never lets a rewrite that lost lines, numbers or dialogue into the story.
class CleanReview:
    kind = "clean"
    rerun_from = "segment"

    def question(self, row: CleanedParagraph) -> CleanQuestion:
        cleaned = "\n\n".join(row.rewrite or row.cleaned)
        return CleanQuestion(
            id=f"clean:{row.paragraph}",
            title=f"Paragraph {row.paragraph}: {'; '.join(row.problems)}",
            context=f"ORIGINAL:\n{row.original}\n\nCLEANED:\n{cleaned}",
            options=[
                Option(key="a", label="accept the cleaned text"),
                Option(key="o", label="keep the original"),
                Option(key="e", label="edit", input="editor"),
            ],
            default="o",
            editable=cleaned,
            data=CleanData(paragraph=row.paragraph),
        )

    def resolve(self, row: CleanedParagraph, answer: Answer) -> CleanedParagraph:
        if answer.choice == "o":
            return row.model_copy(update={"cleaned": [quote_dialogue(row.original)]})
        if answer.choice == "e":
            edited = split_paragraphs(answer.text or "")
            if not edited:
                raise ValueError("The edited text is empty. Write the paragraph or choose another option.")
            return row.model_copy(update={"cleaned": edited})
        return row.model_copy(update={"cleaned": row.rewrite or row.cleaned})

    # An answer settles the flags that raised the question, and the rewrite they were about, so neither stays on the paragraph.
    def settle(self, row: CleanedParagraph, answer: Answer) -> CleanedParagraph:
        return self.resolve(row, answer).model_copy(update={"problems": [], "rewrite": []})

    def apply_to_files(self, story: Story, question: CleanQuestion, answer: Answer):
        row = next(r for r in story.cleaned() if r.paragraph == question.data.paragraph)
        story.save_cleaned(self.settle(row, answer))
        story.write_cleaned_text()

    def current(self, files: StoryFiles, question: CleanQuestion) -> CleanQuestion | None:
        return question if question.data.paragraph in files.cleaned else None

    def topic(self, question: CleanQuestion) -> str:
        return "clean"

    def paragraph(self, files: StoryFiles, question: CleanQuestion) -> int | None:
        return question.data.paragraph

    def effects(self, files: StoryFiles, question: CleanQuestion) -> dict[str, str]:
        redo = "; segment runs again and attribute redoes the paragraph"
        return {
            "a": "keeps the cleaned text as it is",
            "o": "puts back the original text, with single-quoted dialogue made double" + redo,
            "e": "uses your text" + redo,
        }


def _score_label(name: str, scores: dict[str, float]) -> str:
    return f"{name} · {round(scores[name] * 100)}%" if name in scores else name


# Carries scores over a cast change: a name that was merged away counts toward whoever goes by it now.
def _rescored(scores: dict[str, float], cast: Cast, speakers: list[str]) -> dict[str, float]:
    narrator_names = {n.lower() for n in cast.narrator.names}
    moved: dict[str, float] = {}
    for name, score in scores.items():
        owner = goes_by(cast, name)
        now = name if name in speakers else owner.name if owner else NARRATOR if name.lower() in narrator_names else None
        if now:
            moved[now] = moved.get(now, 0.0) + score
    return moved


# A span the attribute pass was unsure of: pick the speaker, or decide what to do with the narration. Speakers are
# listed most likely first, with the classifier's score; their keys stay their place in the cast.
class SpanReview:
    kind = "span"
    rerun_from = "chunk"

    def question(
        self, row: AttributedParagraph, span_id: str, speakers: list[str], previous: str, scores: dict[str, float] | None = None,
    ) -> SpanQuestion:
        scores = scores or {}
        span = next(s for s in row.spans if s.id == span_id)
        lines = [f"{'>>' if s.id == span_id else '  '} [{s.speaker}] {s.source}" for s in row.spans]
        context = f"{previous}\n\n" if previous else ""
        context += "\n".join(lines)
        common = {
            "id": f"span:{span_id}",
            "context": context,
            "editable": span.source,
            "data": SpanData(paragraph=row.paragraph, span=span_id, speakers=speakers, scores=scores),
        }

        if span.kind == "dialogue":
            keyed = sorted(enumerate(speakers), key=lambda pair: -scores.get(pair[1], -1.0))
            options = [Option(key=str(n + 1), label=_score_label(name, scores)) for n, name in keyed]
            default = str(speakers.index(span.speaker) + 1) if span.speaker in speakers else "1"
            return SpanQuestion(title=f"Who says “{span.source[:60]}”?", options=options, default=default, **common)

        options = [
            Option(key="k", label="keep as narration"),
            Option(key="d", label="drop it"),
            Option(key="e", label="rewrite", input="editor"),
        ]
        return SpanQuestion(title="What should the narrator do with this span?", options=options, default="k", **common)

    def resolve(self, row: AttributedParagraph, question: SpanQuestion, answer: Answer) -> AttributedParagraph:
        row = row.model_copy(deep=True)
        span = next(s for s in row.spans if s.id == question.data.span)
        if span.kind == "dialogue":
            span.speaker = question.data.speakers[int(answer.choice) - 1]
        elif answer.choice == "d":
            span.action = "drop"
        elif answer.choice == "e":
            rewrite = (answer.text or "").strip()
            if not rewrite:
                raise ValueError("The rewrite is empty. Write the narration or choose another option.")
            span.action, span.text = "rewrite", " ".join(rewrite.split())
        else:
            span.action, span.text = "keep", span.source
        span.needs_review = False
        return row

    def apply_to_files(self, story: Story, question: SpanQuestion, answer: Answer):
        row = next(r for r in story.attributed() if r.paragraph == question.data.paragraph)
        story.save_attributed(self.resolve(row, question, answer))

    # Moot once the line is gone, edited by hand, or attributed again from other text. needs_review can't tell: a
    # question that took its default has already cleared it.
    def current(self, files: StoryFiles, question: SpanQuestion) -> SpanQuestion | None:
        row = next((r for r in files.attributed if r.paragraph == question.data.paragraph), None)
        if row is None:
            return None
        span = next((s for s in row.spans if s.id == question.data.span), None)
        if span is None or span.edited or span.source != question.editable:
            return None
        if span.kind != "dialogue" or question.data.speakers == files.speakers:
            return question
        previous = context_for([r for r in files.attributed if r.paragraph < row.paragraph][-CONTEXT_PARAGRAPHS:])
        return self.question(row, span.id, files.speakers, previous, _rescored(question.data.scores, files.cast, files.speakers))

    def topic(self, question: SpanQuestion) -> str:
        return "speaker" if question.options[0].key.isdigit() else "narration"

    def paragraph(self, files: StoryFiles, question: SpanQuestion) -> int | None:
        return files.clean_of.get(question.data.paragraph)

    def effects(self, files: StoryFiles, question: SpanQuestion) -> dict[str, str]:
        redo = f"; chunk redoes paragraph {question.data.paragraph}"
        if self.topic(question) == "speaker":
            return {o.key: f"gives the line to {question.data.speakers[int(o.key) - 1]}" + redo for o in question.options}
        return {
            "k": "keeps the span as narration" + redo,
            "d": "drops the span from the script" + redo,
            "e": "has the narrator say your text instead" + redo,
        }


def context_for(previous_rows: list[AttributedParagraph]) -> str:
    return "\n\n".join(describe_attributed(r) for r in previous_rows)


# Who the first-person narrator is, from the names the excerpts guessed. The narrator is one person, so nothing is
# folded in until you pick a name.
class NarratorReview:
    kind = "narrator"
    rerun_from = "attribute --fresh"

    def question(self, cast: Cast, candidates: list[tuple[str, int]], excerpts: int) -> NarratorQuestion:
        def describe(name: str, count: int) -> str:
            character = goes_by(cast, name)
            listed = f"; also in the cast as {character.name} ({character.description})" if character else ""
            return f"  {name}: named as the narrator in {count} of {excerpts} excerpts{listed}"

        return NarratorQuestion(
            id="narrator",
            title="Who is the first-person narrator?",
            context="\n".join(describe(name, count) for name, count in candidates),
            options=[*(Option(key=str(n + 1), label=name) for n, (name, _) in enumerate(candidates)),
                     Option(key="u", label="unnamed, or not told in the first person")],
            default="u",
            data=NarratorData(names=[name for name, _ in candidates], counts=[count for _, count in candidates]),
        )

    def resolve(self, cast: Cast, question: NarratorQuestion, answer: Answer) -> Cast:
        if answer.choice == "u":
            return cast
        if not answer.choice.isdigit() or not 1 <= int(answer.choice) <= len(question.data.names):
            raise ValueError(f"Pick one of 1-{len(question.data.names)}, or u for an unnamed narrator.")
        return name_narrator(cast, question.data.names[int(answer.choice) - 1])

    def apply_to_files(self, story: Story, question: NarratorQuestion, answer: Answer):
        cast = story.cast()
        named = goes_by(cast, question.data.names[int(answer.choice) - 1]) if answer.choice.isdigit() else None
        story.write_cast(self.resolve(cast, question, answer))
        if named:
            reassign_lines(story, named.name, NARRATOR)

    # Moot once the narrator has a name, e.g. from merging a character into the narrator.
    def current(self, files: StoryFiles, question: NarratorQuestion) -> NarratorQuestion | None:
        return None if files.cast.narrator.names else question

    def topic(self, question: NarratorQuestion) -> str:
        return "narrator"

    def paragraph(self, files: StoryFiles, question: NarratorQuestion) -> int | None:
        return None

    def effects(self, files: StoryFiles, question: NarratorQuestion) -> dict[str, str]:
        def naming(name: str) -> str:
            character = goes_by(files.cast, name)
            folded = f", folding in {character.name}" + _moved_lines(files, character.name, NARRATOR) if character else ""
            return f"names the narrator {name}{folded}"

        effects = {str(n + 1): naming(name) for n, name in enumerate(question.data.names)}
        return effects | {"u": "leaves the narrator unnamed; nothing changes"}


REVIEWS: dict[str, Review] = {review.kind: review for review in (CleanReview(), SpanReview(), NarratorReview())}


# Applies an answer chosen in the viewer to the pass's files and closes the question; a rejected answer leaves it open.
def answer_question(story: Story, question: ReviewQuestion, choice: str, text: str) -> Answer:
    option = next((o for o in question.options if o.key == choice), None)
    if option is None:
        raise ValueError(f"Pick one of the options for {question.id}.")
    answer = Answer(choice=choice, text=text if option.input else None)
    REVIEWS[question.kind].apply_to_files(story, question, answer)
    story.record_question(question, "answered", answer)
    return answer


# A hand edit from the Clean tab, with the same choices as the paragraph's clean question ("e" with text, or "o"); it
# clears the paragraph's flags and answers its open question, if any.
def edit_cleaned(story: Story, paragraph: int, answer: Answer) -> CleanedParagraph:
    row = next((r for r in story.cleaned() if r.paragraph == paragraph), None)
    if row is None:
        raise ValueError(f"No cleaned paragraph {paragraph}. Run clean first.")
    edited = CleanReview().settle(row, answer)
    story.save_cleaned(edited)
    story.write_cleaned_text()
    for question in story.open_questions("clean"):
        if question.id == f"clean:{paragraph}":
            story.record_question(question, "answered", answer)
    return edited


# Closes the open questions later changes made moot and rebuilds the ones whose options changed; returns how many closed.
def settle_questions(story: Story) -> int:
    files = StoryFiles(story)
    settled = 0
    for question in story.open_questions():
        now = REVIEWS[question.kind].current(files, question)
        if now is None:
            story.record_question(question, "settled")
            settled += 1
        elif now != question:
            story.record_question(now, "open")
    return settled
