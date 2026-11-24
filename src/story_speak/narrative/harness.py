import difflib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from story_speak.cast.attribution import describe_cast, strict_object
from story_speak.narrative.branches import BranchState, SoFarChapter, branch_state
from story_speak.text.chapters import tally
from story_speak.text.cleanup import convert_single_quotes
from story_speak.core.util import format_numbers, tagged
from story_speak.core.schema import (
    DELIVERIES, NARRATOR, ORIGINAL, AttributedParagraph, AttributedSpan, Cast, Chapter, Chapters,
    CleanedParagraph, Pace, Scene, SegmentedParagraph, Span, Turn,
)
from story_speak.text.segment import split_paragraphs, split_spans
from story_speak.core.store import Branch

LEAD_IN_PARAGRAPHS = 3
HISTORY_TURNS = 16
WRITE_ATTEMPTS = 2
REPEAT_RATIO = 0.6
SAMPLES_PER_SPEAKER = 4
SAMPLE_MAX_CHARS = 160
TOKENS_PER_WORD_ALLOWED = 4
MAX_TURNS = 24
MIN_DIALOGUE_WORDS = 20
SCENE_TURNS = 5
_LABEL_RE = re.compile(r"^\s*[A-Z][\w .'-]{0,30}:\s")
T = TypeVar("T")

PLAN_SYSTEM = """You direct a story as it is played out, one short scene at a time, the way a director blocks a scene
before the actors play it. You're given where the story stands and a direction: a loose idea of where it should head
next. You plan the next stretch as turns: the paragraphs it is played in, in order. A writer then writes each turn as one
paragraph, seeing only that turn and the next, so your plan is what keeps the story on course.

The material comes in tagged sections: <story_so_far> (the story before the branch, as each chapter's beats),
<premise> (what the branch is about), <characters>, <scene_so_far> (the latest text of the story, then any turns of
this scene already played) and <direction>. Your task comes last.

Each turn has:
- speaker: whose moment it is: the narrator, or one character. The narrator tells the story in the first person.
- kind: "dialogue" when the speaker talks (their line, with what they do as they say it), or "narration" when nothing
  is said: what the speaker does, or for the narrator, what the scene looks, sounds and feels like.
- delivery: how a dialogue turn's words sound; "neutral" for narration.
- intent: one sentence saying what happens in that paragraph, concretely: one action, the point of one line, one thing
  seen. "Holmes asks Lestrade why the window was left unlatched, half joking", never "they talk about the window".
  For a dialogue turn the intent is what the speaker says: the gist of their line, with at most a small action beside
  it. "Holmes teases him that the clue was in plain sight all along", never "Holmes gestures at the clue": a
  dialogue turn with nothing to say comes out as narration. Only the speaker's own line; another character's answer or
  reaction is a turn of its own.
  The narrator is "I" in every intent, whatever the cast calls them: "I ask Holmes what he has found", "Holmes glances
  at me", never by name or as "the narrator".

Plan a scene, not a summary:
- Start exactly where the scene so far stands. Each turn follows from the one before it; no jump in time or place
  unless the direction asks for one.
- Head where the direction points at the pace a scene moves. It doesn't have to arrive: stopping partway, on a moment
  that leaves the next scene somewhere to go, beats rushing there.
- Each turn moves things a little; no single turn does what the whole direction does.
- Mix narration and dialogue as the task says: narration paints what people see and do between lines, and people talk
  in their own turns rather than having their talk reported.
- Characters act and speak true to who they are in <characters> and the story so far: what they want, what they know,
  how they'd react.
- Only the characters given and the narrator, named as the cast list names them."""

TURN_SYSTEM = """You narrate an interactive story, one paragraph per reply. Each message tells you whose turn it is and
what happens in it; you reply with that paragraph of the story, carrying on from your earlier replies.

Write it played out in the moment: what is seen, done and said, never a summary. The narrator tells the story as "I",
in the past tense: in narration they are always "I", "me", "my", never their name or "the narrator", whatever the
cast calls them. Other characters may use their name when they speak to them. Stay true to the character whose turn it is: what they say and do is what they would. Dialogue goes
in straight double quotes with a speech tag. Write only what the message says happens; what comes after is for a later
message. Reply with the paragraph of story alone: no heading, label, note or answer to the message.

Below, in tagged sections: <story_so_far> (the story before this part, as each chapter's beats), <premise> (what this
part of the story is about), <characters> and <how_they_talk> (lines each one says)."""


def _words(text: str) -> int:
    return len(text.split())


# A few short lines each speaker already says in the story's script, so the model can match how they talk.
def dialogue_samples(attributed: list[AttributedParagraph], speakers: list[str]) -> dict[str, list[str]]:
    samples: dict[str, list[str]] = {speaker: [] for speaker in speakers}
    for row in attributed:
        for span in row.spans:
            lines = samples.get(span.speaker)
            if span.kind == "dialogue" and lines is not None and len(lines) < SAMPLES_PER_SPEAKER and len(span.text) <= SAMPLE_MAX_CHARS:
                lines.append(span.text)
    return {speaker: lines for speaker, lines in samples.items() if lines}


def describe_samples(samples: dict[str, list[str]]) -> str:
    return "\n".join(f"- {speaker}: " + " / ".join(f'"{line}"' for line in lines) for speaker, lines in samples.items()) or "(none yet)"


# The story so far as the model reads it: each chapter's title and cast, then its beats.
def describe_so_far(so_far: list[SoFarChapter]) -> str:
    blocks = []
    for c in so_far:
        cast = f" (cast: {', '.join(c.summary.cast)})" if c.summary and c.summary.cast else ""
        beats = "\n".join(f"- {beat}" for beat in c.summary.beats) if c.summary else "- (no summary)"
        blocks.append(f"Chapter {c.number}: {c.range.title}{cast}\n{beats}")
    return "\n\n".join(blocks)


# The cast cut down to the branch's characters, with the narrator.
def branch_cast(cast: Cast, characters: list[str]) -> Cast:
    return cast.model_copy(update={"characters": [c for c in cast.characters if c.name in characters]})


# The pace of these chapters: their narration and dialogue paragraphs over their summaries' beats.
def measure_pace(chapters: list[SoFarChapter]) -> Pace:
    counted = tally([row for c in chapters for row in c.prose])
    beats = sum(len(c.summary.beats) for c in chapters if c.summary)
    if not beats or not counted.paragraphs:
        return Pace(narration_per_beat=2, dialogue_per_beat=2, narration_words=60, dialogue_words=15)
    narration, dialogue = counted.per_beat(beats)
    return Pace(
        narration_per_beat=narration, dialogue_per_beat=dialogue,
        narration_words=counted.narration_words / counted.narration if counted.narration else 60,
        dialogue_words=counted.dialogue_words / counted.dialogue if counted.dialogue else 15,
    )


# How many narration and dialogue turns a scene plans: SCENE_TURNS, split as the parent splits its paragraphs, with at
# least one of each. The pace is per summary beat, and summaries take small steps, so it sets the mix, not the size.
def scene_mix(pace: Pace) -> tuple[int, int]:
    paragraphs = pace.narration_per_beat + pace.dialogue_per_beat
    share = pace.dialogue_per_beat / paragraphs if paragraphs else 0.5
    dialogue = min(SCENE_TURNS - 1, max(1, round(SCENE_TURNS * share)))
    return SCENE_TURNS - dialogue, dialogue


def similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(a=a.lower().split(), b=b.lower().split(), autojunk=False).ratio()


# Signs prose from the writer went wrong: script labels, an unclosed quote, or no dialogue where it needs some.
def prose_problems(paragraphs: list[str], needs_dialogue: bool = True) -> list[str]:
    if not paragraphs:
        return ["wrote nothing"]
    problems = []
    for n, text in enumerate(paragraphs, 1):
        label = _LABEL_RE.match(text)
        if label:
            problems.append(f"paragraph {n} starts with a “{label.group().strip()}” label; dialogue needs quotes and a speech tag")
        if (text.count('"') + text.count("“") + text.count("”")) % 2:
            problems.append(f"paragraph {n} has an unclosed quote")
    if needs_dialogue and not any(q in text for text in paragraphs for q in '"“'):
        problems.append("no dialogue in quotes; a dialogue turn has the speaker talking")
    return problems


# Dialogue in straight double quotes, as clean leaves the story's own text: segment splits spans only at those, so
# 'single-quoted' or “curly” lines would be read as narration and voiced by the narrator.
def normalize_quotes(text: str) -> str:
    return convert_single_quotes(text.replace("“", '"').replace("”", '"'))


# Prose as paragraphs, split as the story's own text is (blank lines, else single line breaks), quotes normalized.
def prose_paragraphs(text: str) -> list[str]:
    return [normalize_quotes(p) for p in split_paragraphs(text)]


def retry_prompt(prompt: str, problems: list[str]) -> str:
    return f"{prompt}\n\nYour last answer: {'; '.join(problems)}. Write it again without those problems."


# Asks up to WRITE_ATTEMPTS times until a reply has no problems, each retry naming the last one's; keeps the reply with
# fewest. ask turns a prompt into a reply and its problems.
def fewest_problems(prompt: str, ask: Callable[[str], tuple[T, list[str]]]) -> tuple[T, list[str]]:
    best: tuple[T, list[str]] | None = None
    for _ in range(WRITE_ATTEMPTS):
        reply = ask(prompt)
        if best is None or len(reply[1]) < len(best[1]):
            best = reply
        if not reply[1]:
            break
        prompt = retry_prompt(prompt, reply[1])
    assert best is not None
    return best


def next_ids(rows: Sequence, count: int, prefix: str) -> list[str]:
    used = [int(r.id[1:]) for r in rows if r.id[1:].isdigit()]
    start = max(used, default=0) + 1
    return [f"{prefix}{n}" for n in range(start, start + count)]


def require_summaries(state: BranchState):
    if state.unsummarized:
        names = ", ".join(f"{c.label} of {c.owner.name}" for c in state.unsummarized)
        raise ValueError(f"The story so far needs a current summary of {names}. Summarize them first.")


# What planning and writing work from: the story so far, the parent's pace, and how each speaker talks. The parent's
# own paragraphs aren't part of it: the branch's text starts with its first scene, like a new RP.
@dataclass
class StoryContext:
    state: BranchState
    cast: Cast
    pace: Pace
    samples: dict[str, list[str]]


def story_context(branch: Branch) -> StoryContext:
    state = branch_state(branch)
    script = [row for c in state.so_far for row in c.script]
    return StoryContext(state, branch.story.cast(), measure_pace(state.so_far),
                        dialogue_samples(script, [NARRATOR, *state.info.characters]))


def scene_at(branch: Branch, scene_id: str) -> tuple[list[Scene], int]:
    scenes = branch.scenes()
    index = next((n for n, s in enumerate(scenes) if s.id == scene_id), None)
    if index is None:
        listed = ", ".join(f"{n} is {s.id}" for n, s in enumerate(scenes, 1)) or "none yet"
        raise ValueError(f"No scene {scene_id} in this branch. Its scenes, as the Lab numbers them: {listed}.")
    return scenes, index


def written(scene: Scene) -> bool:
    return bool(scene.turns) and all(t.text for t in scene.turns)


# The branch's written turns before a scene, in story order.
def turns_before(scenes: list[Scene], index: int) -> list[Turn]:
    return [t for s in scenes[:index] for t in s.turns if t.text]


# Starts the next scene from your direction, after the last one; refused while the last one isn't written, so every
# scene carries on from text.
def start_scene(branch: Branch, direction: str) -> Scene:
    direction = " ".join(direction.split())
    if not direction:
        raise ValueError("Write a direction: where the story should head next, as loosely as you like.")
    scenes = branch.scenes()
    if scenes and not written(scenes[-1]):
        raise ValueError(f"Scene {len(scenes)} isn't written yet. Write it, or delete it, before starting the next.")
    scene = Scene(id=next_ids(scenes, 1, "s")[0], direction=direction)
    branch.save_scene(scene)
    return scene


def plan_schema(speakers: list[str]) -> dict:
    item = strict_object({
        "speaker": {"type": "string", "enum": speakers},
        "kind": {"type": "string", "enum": ["narration", "dialogue"]},
        "delivery": {"type": "string", "enum": DELIVERIES},
        "intent": {"type": "string"},
    })
    return strict_object({"turns": {"type": "array", "minItems": 1, "maxItems": MAX_TURNS, "items": item}})


def _describe_turn(turn: Turn) -> str:
    return turn.text or f"(planned, not written: {turn.speaker}, {turn.kind}: {turn.intent})"


def _wanted(narration: int, dialogue: int) -> str:
    counts = [f"{n} {kind} turn{'s' if n != 1 else ''}" for n, kind in ((narration, "narration"), (dialogue, "dialogue")) if n]
    return f"about {' and '.join(counts)}" if counts else "a turn or two"


def plan_prompt(context: StoryContext, before: list[str], kept: list[Turn], direction: str, narration: int, dialogue: int) -> str:
    scene = [*before[-LEAD_IN_PARAGRAPHS:], *map(_describe_turn, kept)]
    start = "Plan the rest of this scene, from where it stands" if kept else "Plan the next scene"
    parts = [
        tagged("story_so_far", describe_so_far(context.state.so_far)),
        tagged("premise", context.state.info.premise or "(none given)"),
        tagged("characters", describe_cast(branch_cast(context.cast, context.state.info.characters))),
        tagged("scene_so_far", "\n\n".join(scene) or "(nothing yet: the branch starts here, right after the story so far)"),
        tagged("direction", direction),
        f"{start}, heading where the direction points: {_wanted(narration, dialogue)}.",
    ]
    return "\n\n".join(parts)


# What's wrong with a plan: turns for someone outside the cast, none at all, or a mix of narration and dialogue far
# from the parent's pace.
def plan_problems(turns: list[Turn], speakers: list[str], narration: int, dialogue: int) -> list[str]:
    if not turns:
        return ["planned no turns"]
    problems = [f"turn {n} is for {t.speaker}, who isn't in the cast" for n, t in enumerate(turns, 1) if t.speaker not in speakers]
    for kind, target in (("narration", narration), ("dialogue", dialogue)):
        count = sum(t.kind == kind for t in turns)
        if target and not target / 2 <= count <= target * 2:
            problems.append(f"planned {count} {kind} turns; a scene has about {target}")
    return problems


# Has the harness plan a scene's turns from its direction (replaced first when one is given). With start (a turn id),
# the turns before it are kept as played and only the rest is planned again; ids are never reused, so a replanned turn
# is never mistaken for the one it replaced.
def plan_scene(branch: Branch, client, scene_id: str, start: str | None = None, direction: str | None = None) -> Scene:
    scenes, index = scene_at(branch, scene_id)
    scene = scenes[index]
    if direction is not None and direction.strip():
        scene = scene.model_copy(update={"direction": " ".join(direction.split())})
    context = story_context(branch)
    require_summaries(context.state)
    kept: list[Turn] = []
    if start is not None:
        cut = next((n for n, t in enumerate(scene.turns) if t.id == start), None)
        if cut is None:
            raise ValueError(f"No turn {start} in scene {index + 1}. Refresh the Lab.")
        kept = scene.turns[:cut]
    wanted_narration, wanted_dialogue = scene_mix(context.pace)
    narration = max(0, wanted_narration - sum(t.kind == "narration" for t in kept))
    dialogue = max(0, wanted_dialogue - sum(t.kind == "dialogue" for t in kept))
    speakers = [NARRATOR, *context.state.info.characters]
    schema = plan_schema(speakers)

    def ask(prompt: str) -> tuple[list[Turn], list[str]]:
        rows = [r for r in client.complete_json(PLAN_SYSTEM, prompt, schema)["turns"] if r["intent"].strip()]
        ids = next_ids(scene.turns, len(rows), "t")
        turns = [Turn(id=i, speaker=r["speaker"], kind=r["kind"], intent=" ".join(r["intent"].split()),
                      delivery=r["delivery"] if r["kind"] == "dialogue" else "neutral") for i, r in zip(ids, rows)]
        return turns, plan_problems(turns, speakers, narration, dialogue)

    before = [t.text for t in turns_before(scenes, index)]
    prompt = plan_prompt(context, before, kept, scene.direction, narration, dialogue)
    turns, problems = fewest_problems(prompt, ask)
    scene = scene.model_copy(update={"turns": [*kept, *turns], "problems": problems})
    branch.save_scene(scene)
    return scene


# Who a turn's paragraph belongs to and how they talk. The narrator tells the story as "I", so their turns get it too,
# by the names the cast gives them.
def _in_character(context: StoryContext, speaker: str) -> str:
    lines = context.samples.get(speaker, [])
    talk = " / ".join(f'"{line}"' for line in lines) or "(no lines yet)"
    if speaker == NARRATOR:
        names = ", ".join(context.cast.narrator.names) or "unnamed"
        who = f": {context.cast.narrator.description}" if context.cast.narrator.description else "."
        return tagged("in_character", f'This paragraph is the narrator\'s own: {names}, telling the story as "I"{who}\n'
                                      f'Write it as "I", never by name.\nLines the narrator says: {talk}')
    character = next((c for c in context.cast.characters if c.name == speaker), None)
    who = character.description if character and character.description else "(no description)"
    return tagged("in_character", f"This paragraph belongs to {speaker}: {who}\nLines {speaker} says: {talk}")


def turn_words(context: StoryContext, turn: Turn) -> int:
    return context.pace.words if turn.kind == "narration" else max(MIN_DIALOGUE_WORDS, round(context.pace.dialogue_words))


# The writer's system message: its part, then the story's standing material, the same for every turn of the branch, so
# the server can reuse it.
def writer_system(context: StoryContext) -> str:
    return "\n\n".join([
        TURN_SYSTEM,
        tagged("story_so_far", describe_so_far(context.state.so_far)),
        tagged("premise", context.state.info.premise or "(none given)"),
        tagged("characters", describe_cast(branch_cast(context.cast, context.state.info.characters))),
        tagged("how_they_talk", describe_samples(context.samples)),
    ])


# A turn as the user's message in the RP history: whose turn, what kind, and what happens in it.
def turn_cue(turn: Turn) -> str:
    sound = f", {turn.delivery}" if turn.kind == "dialogue" else ""
    return f"{turn.speaker}'s turn, {turn.kind}{sound}: {turn.intent}"


# The message for the turn to write now: who it belongs to, its cue, its length, and the next turn's intent, held back.
# The direction is never in it: the writer jumps to wherever it's told the story is going.
def turn_prompt(context: StoryContext, turns: list[Turn], index: int, extend: bool = False) -> str:
    turn = turns[index]
    words = turn_words(context, turn)
    kind = (f"{turn.speaker} speaks: write what {turn.speaker} says, in double quotes, at least one full line, with a little "
            f"of what {turn.speaker} does while saying it. The words are the point of the turn." if turn.kind == "dialogue"
            else "Narration; nobody speaks.")
    lines = [turn_cue(turn), f"{kind} About {words} words."]
    if extend:
        lines.append("The paragraph is already begun in your reply; carry it on from where it stops, mid-sentence if need be.")
    following = turns[index + 1] if index + 1 < len(turns) else None
    if following:
        lines.append(f"Next comes: {following.intent} Not yet; that's the next message.")
    return "\n\n".join(part for part in [_in_character(context, turn.speaker), "\n".join(lines)] if part)


# A heading or bold label the writer puts before its paragraph ("**Next paragraph:**", "# Turn 3"), echoing the task;
# never story text, so it's dropped rather than flagged.
_META_LABEL_RE = re.compile(r"^\s*(?:#{1,6}[^\n]*\n+|\*\*[^*\n]{1,40}(?::\*\*|\*\*:)[ \t]*\n*)")


# A turn's reply as its paragraph (turn_paragraph), so a writer that runs on can't take the next turn's place, and
# what's wrong with it: the prose problems, a stub far short of the turn, talk in a narration turn, or a repeat of the
# text just before.
# A paragraph far under this share of its turn's length is a stub, asked for again.
SHORT_SHARE = 1 / 3


# Markdown emphasis (*way*, **now**), which the script and TTS would read out; the words stay.
_EMPHASIS_RE = re.compile(r"\*{1,2}(?=\S)([^*\n]+?)(?<=\S)\*{1,2}")


# The paragraph a turn keeps from its reply. A dialogue turn often comes as a paragraph of what the speaker does, then
# their line in the next: up to the first paragraph with a quote is kept, as one paragraph. Anything else is the first.
def turn_paragraph(paragraphs: list[str], kind: str) -> str:
    if kind == "dialogue":
        for n, text in enumerate(paragraphs[:2]):
            if '"' in text:
                return " ".join(paragraphs[:n + 1])
    return paragraphs[0] if paragraphs else ""


# How narration outside the quotes refers to a first-person narrator by name or as "the narrator", which it never
# should. Checked on the narrator's own turns and on narration only: another character's dialogue turn is theirs, and
# its speech tags and nested quotes ('Watson' inside a line) name the narrator for reasons of their own.
def third_person_narrator(text: str, names: Sequence[str]) -> list[str]:
    narration = re.sub(r'"[^"]*"', " ", text)
    found = [n for n in names if re.search(rf"\b{re.escape(n)}\b", narration)]
    found += ["the narrator"] if re.search(r"\bthe narrator\b", narration, re.IGNORECASE) else []
    return [f"calls the narrator “{n}”; the narrator tells the story as “I”" for n in found]


def read_turn(reply: str, turn: Turn, recent: list[str], words: int = 0,
              narrator_names: Sequence[str] = ()) -> tuple[str, list[str]]:
    paragraphs = prose_paragraphs(_EMPHASIS_RE.sub(r"\1", _META_LABEL_RE.sub("", reply, count=1)))
    text = turn_paragraph(paragraphs, turn.kind)
    problems = prose_problems([text] if text else [], needs_dialogue=turn.kind == "dialogue")
    if turn.speaker == NARRATOR or turn.kind == "narration":
        problems += third_person_narrator(text, narrator_names)
    if text and _words(text) < words * SHORT_SHARE:
        problems.append(f"wrote {_words(text)} words; the turn asks for about {words}")
    if text and turn.kind == "narration" and '"' in text:
        problems.append("a narration turn has dialogue in it; talk comes in its own turn")
    if text and any(similar(text, p) >= REPEAT_RATIO for p in recent):
        problems.append("repeats the text before it")
    return text, problems


# One writer request for a turn: the writer's part and material, the branch's earlier turns as (cue, paragraph)
# exchanges, and this turn's message, sent as one plain transcript in a single user message ending on "Assistant:"
# (message), which is also exactly what Copy prompt gives you. Sent as chat roles instead, the writer's template put the
# material after the whole history and closed every paragraph as a finished reply, and it wrote far worse than the same
# text pasted in by hand. A write is a fresh reply; a continue (extend) prefills the reply with the turn's own text, so
# the writer carries that paragraph on, and its reply is joined onto it. Narration stops at its first blank line;
# dialogue doesn't, since its line often comes in the paragraph after what the speaker does, so it gets room for both.
@dataclass
class TurnRequest:
    system: str
    history: list[tuple[str, str]]
    prompt: str
    prefill: str
    max_tokens: int
    begun: str
    recent: list[str]
    words: int
    stop: list[str] | None

    # The transcript the writer gets, with prompt as this turn's message (a retry adds to it, before the cue).
    def message(self, prompt: str) -> str:
        exchanges = [f"User:\n{cue}\n\nAssistant:\n{text}" for cue, text in self.history]
        return "\n\n".join([f"System:\n{self.system}", *exchanges, f"User:\n{prompt}", "Assistant:"]) + "\n"

    def text(self, reply: str) -> str:
        if not self.begun:
            return reply
        more = reply.split("\n", 1)[0] if reply.strip() else ""
        return self.begun + (more if more[:1] in ("", " ", ",", ".", ";", ":", "!", "?", "'", '"', "—", ")") else " " + more)


def turn_request(context: StoryContext, scenes: list[Scene], index: int, turns: list[Turn], n: int,
                 extend: bool = False) -> TurnRequest:
    turn = turns[n]
    if extend and not turn.text:
        raise ValueError(f"Turn {turn.id} has no text to continue. Write it first.")
    before = [*turns_before(scenes, index), *(t for t in turns[:n] if t.text)][-HISTORY_TURNS:]
    words = turn_words(context, turn)
    begun = turn.text if extend else ""
    lead_in = context.pace.words if turn.kind == "dialogue" else 0
    return TurnRequest(writer_system(context), [(turn_cue(t), t.text) for t in before], turn_prompt(context, turns, n, extend),
                       begun, (words + lead_in) * TOKENS_PER_WORD_ALLOWED, begun, [t.text for t in before[-LEAD_IN_PARAGRAPHS:]],
                       words, None if turn.kind == "dialogue" else ["\n\n"])


# Has the writer write a scene's turns that have no text yet, or the ones named in only, in order, each one paragraph
# carrying on from the text before it, stopped at its paragraph's end; with extend, it carries the named turns' own
# paragraphs on instead. The scene is saved after each, so the Lab redraws as they land.
def populate_scene(branch: Branch, client, scene_id: str, only: set[str] | None = None,
                   progress: Callable[[int, int], None] = lambda n, total: None, extend: bool = False) -> Scene:
    scenes, index = scene_at(branch, scene_id)
    scene = scenes[index]
    if not scene.turns:
        raise ValueError(f"Scene {index + 1} has no turns yet. Plan it first.")
    if extend and not only:
        raise ValueError("Name the turns to continue.")
    unknown = sorted((only or set()) - {t.id for t in scene.turns})
    if unknown:
        raise ValueError(f"No turn {', '.join(unknown)} in scene {index + 1}. Refresh the Lab.")
    context = story_context(branch)
    require_summaries(context.state)
    turns = list(scene.turns)
    todo = [n for n, t in enumerate(turns) if (t.id in only if only else not t.text)]
    for done, n in enumerate(todo, 1):
        progress(done, len(todo))
        turn = turns[n]
        request = turn_request(context, scenes, index, turns, n, extend)
        text, problems = fewest_problems(request.prompt, lambda prompt: read_turn(request.text(
            client.complete_text("", request.message(prompt), max_tokens=request.max_tokens, prefill=request.prefill,
                                 stop=request.stop)),
            turn, request.recent, request.words, context.cast.narrator.names))
        turns[n] = turn.model_copy(update={"text": text, "problems": problems})
        scene = scene.model_copy(update={"turns": turns})
        branch.save_scene(scene)
    return scene


# What writing one turn sends the writer, exactly, to read or try elsewhere.
def writer_prompt(branch: Branch, scene_id: str, turn_id: str) -> str:
    scenes, index = scene_at(branch, scene_id)
    turns = scenes[index].turns
    n = next((i for i, t in enumerate(turns) if t.id == turn_id), None)
    if n is None:
        raise ValueError(f"No turn {turn_id} in scene {index + 1}. Refresh the Lab.")
    request = turn_request(story_context(branch), scenes, index, turns, n)
    return request.message(request.prompt)


TURN_ACTIONS = ("save", "add", "delete")


# One edit to a scene's turns from the Lab: save a turn's fields (its text is your one paragraph, checked like the
# writer's), add a turn of your own after one (or at the end, with no turn named), or delete one.
def edit_turn(scene: Scene, action: str, turn_id: str = "", speaker: str = NARRATOR, kind: str = "narration",
              intent: str = "", text: str = "", delivery: str = "neutral") -> Scene:
    if action not in TURN_ACTIONS:
        raise ValueError(f"Unknown turn action “{action}”. Use one of: {', '.join(TURN_ACTIONS)}.")
    turns = list(scene.turns)
    if action == "add":
        if not intent.strip():
            raise ValueError("Say what happens in the turn you're adding.")
        at = next((n + 1 for n, t in enumerate(turns) if t.id == turn_id), len(turns))
        new = Turn.model_validate({"id": next_ids(turns, 1, "t")[0], "speaker": speaker, "kind": kind,
                                   "intent": " ".join(intent.split()), "delivery": delivery if kind == "dialogue" else "neutral"})
        return scene.model_copy(update={"turns": [*turns[:at], new, *turns[at:]]})
    index = next((n for n, t in enumerate(turns) if t.id == turn_id), None)
    if index is None:
        raise ValueError(f"No turn {turn_id} in this scene. Refresh the Lab.")
    if action == "save":
        paragraphs = prose_paragraphs(text)
        if len(paragraphs) > 1:
            raise ValueError("A turn is one paragraph. Add another turn for the next one.")
        updated = Turn.model_validate({**turns[index].model_dump(), "speaker": speaker, "kind": kind,
                                       "intent": " ".join(intent.split()), "delivery": delivery if kind == "dialogue" else "neutral"})
        own = paragraphs[0] if paragraphs else ""
        problems = read_turn(own, updated, [])[1] if own else []
        turns[index] = updated.model_copy(update={"text": own, "problems": problems})
    else:
        turns.pop(index)
    return scene.model_copy(update={"turns": turns})


# Every scene's turns in story order, as the branch's script will hold them; refused while a scene isn't written.
def branch_turns(branch: Branch) -> list[Turn]:
    scenes = branch.scenes()
    if not scenes:
        raise ValueError("No scenes yet. Give the first direction.")
    unwritten = {n for n, s in enumerate(scenes, 1) if not written(s)}
    if unwritten:
        raise ValueError(f"Scene {format_numbers(unwritten)} isn't written yet. Write it or delete it first.")
    return [t for s in scenes for t in s.turns]


def branch_text(turns: list[Turn]) -> str:
    return "\n\n".join(" ".join(t.text.split()) for t in turns) + "\n"


# True once the branch's script was made and its scenes have changed since.
def text_out_of_date(branch: Branch) -> bool:
    if not branch.has(ORIGINAL):
        return False
    try:
        return branch_text(branch_turns(branch)) != branch.original()
    except ValueError:
        return True


# A span of a turn as the script holds it: its words are the turn speaker's when quoted, with the turn's delivery, and
# the narrator's otherwise. A quote in a narration turn is the planner's slip, so it's marked for review.
def script_span(span: Span, turn: Turn) -> AttributedSpan:
    spoken = span.kind == "dialogue"
    return AttributedSpan(id=span.id, kind=span.kind, source=span.text, text=span.text, action="keep",
                          speaker=turn.speaker if spoken else NARRATOR, delivery=turn.delivery if spoken else "neutral",
                          needs_review=spoken and turn.kind == "narration")


# Makes the scenes the branch's text and its script, speakers and deliveries from the turns, so clean, segment and
# attribute have nothing to do and the pipeline carries on from chunk. The branch is one chapter, titled as the branch.
def use_as_script(branch: Branch) -> int:
    turns = branch_turns(branch)
    branch.write_original(branch_text(turns))
    paragraphs = [" ".join(t.text.split()) for t in turns]
    branch.write_cleaned([CleanedParagraph(paragraph=n, original=p, cleaned=[p]) for n, p in enumerate(paragraphs)])
    branch.write_cleaned_text()
    segments = [SegmentedParagraph(paragraph=n, text=p, spans=split_spans(p, n)) for n, p in enumerate(paragraphs)]
    branch.write_segments(segments)
    branch.write_attributed([AttributedParagraph(paragraph=row.paragraph, spans=[script_span(s, turn) for s in row.spans])
                             for row, turn in zip(segments, turns)])
    branch.write_chapters(Chapters(chapters=[Chapter(start=0, title=branch.info().title)]))
    return len(paragraphs)
