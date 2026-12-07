import hashlib
from dataclasses import dataclass
from typing import Annotated, Literal, cast, get_args

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

NARRATOR = "narrator"
UNKNOWN = "unknown"
NO_EFFECT = ""
MAX_STRENGTH = 3
# How a voice change arrives: at once, or gliding from the strength before it across its own line. A "start" holds no
# effect of its own: it marks where a glide begins, and the speaker's next change is where it ends, at that change's
# strength. "next" is the old glide that set its strength at the start; a story's file still has them until it's next
# written (see glides.ended_glides).
Glide = Literal["", "line", "start", "next"]
GLIDES: dict[str, str] = {"": "at once", "line": "glide over this line", "start": "start a glide, ended on a later line"}
Transform = Literal["pitch", "pitch_formant", "tempo", "low_shelf", "high_shelf", "lowpass", "highpass", "echo", "reverb",
                    "chorus", "tremolo", "vibrato", "overdrive", "robotize", "volume"]

DeliveryName = Literal["neutral", "amused", "excited", "curious", "tender", "angry", "flirty", "commanding"]
# Deliveries dropped from the list, read as their nearest kept one so older scripts, chunks and candidates still load.
RETIRED_DELIVERIES = {"whisper": "tender", "sad": "tender", "shout": "angry", "scared": "neutral"}
Delivery = Annotated[DeliveryName, BeforeValidator(lambda name: RETIRED_DELIVERIES.get(name, name))]
EventTag = Literal["[clear throat]", "[sigh]", "[shush]", "[cough]", "[groan]", "[sniff]", "[gasp]", "[chuckle]", "[laugh]"]
SpanAction = Literal["keep", "drop", "rewrite"]
SpanKind = Literal["narration", "dialogue"]
Continuity = Literal["rolling", "fixed"]
Service = Literal["llama", "writer", "chatterbox"]

DELIVERIES: list[str] = list(get_args(DeliveryName))
EVENT_TAGS: list[str] = list(get_args(EventTag))
ACTIONS: list[str] = list(get_args(SpanAction))

ORIGINAL = "original.txt"
CLEANED = "cleaned.jsonl"
CLEANED_TEXT = "cleaned.txt"
CLEAN_OPTIONS = "clean_options.json"
SEGMENTS = "segments.jsonl"
SEGMENT_EDITS = "segment_edits.jsonl"
CAST = "cast.json"
ATTRIBUTED = "attributed.jsonl"
CHUNKS = "chunks.json"
QUESTIONS = "questions.jsonl"
AUDIO = "audio"
RENDER_SETTINGS = "audio/render.json"
RENDER_OPTIONS = "audio/options.json"
PRONUNCIATIONS = "pronunciations.json"
FOLDER_META = "meta.json"
VOICE_CHANGES = "voice_changes.json"
HEARD = "audio/heard"
STORY_AUDIO = "story.mp3"
PARTS = "parts"
CHAPTERS = "chapters.json"
CHAPTER_SUGGESTIONS = "chapter_suggestions.json"
BRANCHES = "branches"
BRANCH = "branch.json"
SCENES = "scenes.jsonl"
BRANCH_SEP = "~"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# What a story or voice folder keeps about itself: when it was started, as a timestamp. When it last changed comes from
# its files, so it can't disagree with them.
class FolderMeta(Record):
    created: float


# One paragraph of clean's output; cleaned.jsonl is an append log where the last row per paragraph wins.
# cleaned is the text later passes use; rewrite holds a flagged model rewrite until it's accepted.
class CleanedParagraph(Record):
    paragraph: int
    original: str
    cleaned: list[str]
    rewrite: list[str] = []
    problems: list[str] = []
    exclamations_toned: bool = False


# How clean rewrites this story, set on the Clean tab: tone_exclamations keeps "!" only where a line is really shouted,
# for authors who end most sentences with one.
class CleanOptions(Record):
    tone_exclamations: bool = False


# Spans saved while dramatize existed carry `generated`; the feature is gone, so it's dropped on reading.
def _without_generated(row):
    return {k: v for k, v in row.items() if k != "generated"} if isinstance(row, dict) else row


class Span(Record):
    id: str
    kind: SpanKind
    text: str

    _retired_generated = model_validator(mode="before")(_without_generated)


class SegmentedParagraph(Record):
    paragraph: int
    text: str
    spans: list[Span]


# A hand edit to one paragraph's spans; segment_edits.jsonl is an append log where the last row per paragraph wins, and
# an edit applies only while segment still gives the paragraph the text it was made against.
class SegmentEdit(Record):
    paragraph: int
    based_on: str
    spans: list[Span]
    skipped: list[str] = []

    def applied(self) -> SegmentedParagraph:
        spans = [s for s in self.spans if s.id not in self.skipped]
        text = " ".join(f'"{s.text}"' if s.kind == "dialogue" else s.text for s in spans)
        return SegmentedParagraph(paragraph=self.paragraph, text=text, spans=spans)


# How freely Turbo samples speech tokens: lower temperature and top_k make slips ("knotted" for "noticed") rarer and the
# delivery flatter; repetition_penalty discourages repeated tokens. Turbo's own defaults are 0.8, 0.95, 1000 and 1.2.
# These are all the sampling params Turbo honors; it ignores cfg_weight, exaggeration and min_p.
class Sampling(Record):
    temperature: float = Field(default=0.6, gt=0, le=2)
    top_p: float = Field(default=0.9, gt=0, le=1)
    top_k: int = Field(default=500, ge=1)
    repetition_penalty: float = Field(default=1.2, ge=1, le=2)


TURBO_SAMPLING = Sampling(temperature=0.8, top_p=0.95, top_k=1000, repetition_penalty=1.2)


# A speaker's own sampling values; a field left as None uses the story's.
class SamplingOverride(Record):
    temperature: float | None = Field(default=None, gt=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    top_k: int | None = Field(default=None, ge=1)
    repetition_penalty: float | None = Field(default=None, ge=1, le=2)

    def over(self, default: Sampling) -> Sampling:
        return default.model_copy(update=self.model_dump(exclude_none=True))


class Character(Record):
    name: str
    aliases: list[str] = []
    description: str = ""
    voice: str | None = None
    sampling: SamplingOverride = SamplingOverride()
    base_effect: str = NO_EFFECT
    base_strength: float = Field(default=0, ge=-MAX_STRENGTH, le=MAX_STRENGTH)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-f]{6}$", exclude_if=lambda color: color is None)
    found_in: int | None = Field(default=None, exclude_if=lambda paragraph: paragraph is None)


# A first-person narrator can speak their quoted lines in dialogue_voice; None speaks them in the narration voice.
# base_effect, like every narrator effect, only reaches the lines they speak.
class Narrator(Record):
    names: list[str] = []
    description: str = ""
    voice: str | None = None
    dialogue_voice: str | None = None
    sampling: SamplingOverride = SamplingOverride()
    base_effect: str = NO_EFFECT
    base_strength: float = Field(default=0, ge=-MAX_STRENGTH, le=MAX_STRENGTH)


# voice_library is relative to the story's work folder, so a story and its voices can move together.
class Cast(Record):
    voice_library: str
    narrator: Narrator
    characters: list[Character] = []


class AttributedSpan(Record):
    id: str
    kind: SpanKind
    source: str
    text: str
    speaker: str
    delivery: Delivery
    tags: list[EventTag] = []
    end_tags: list[EventTag] = Field(default=[], exclude_if=lambda tags: not tags)
    action: SpanAction
    needs_review: bool
    speaker_confidence: float | None = None
    edited: bool = False
    suggested: str | None = Field(default=None, exclude_if=lambda text: text is None)

    _retired_generated = model_validator(mode="before")(_without_generated)


# One paragraph of attribute's output; attributed.jsonl is an append log where the last row per paragraph wins.
# reattribute marks a paragraph attribute should do again, e.g. after a speaker it named was deleted from the cast.
class AttributedParagraph(Record):
    paragraph: int
    spans: list[AttributedSpan]
    reattribute: bool = False

    # Changes whenever anything in the paragraph's script changes, so its chunks can tell they're outdated.
    def fingerprint(self) -> str:
        return hashlib.sha1(self.model_dump_json(exclude={"reattribute"}).encode()).hexdigest()[:12]


# How spans' text is prepared for one TTS engine: the normalizer, the most text one call takes, and the pauses between calls.
class TextPlan(Record):
    normalizer: Literal["nemo-en"]
    max_chars: int
    sentence_pause: float
    paragraph_pause: float


# One span's prepared text inside a chunk; a span too long for one call has a part in each chunk it spans.
class ChunkPart(Record):
    span_id: str
    text: str


# One TTS call: consecutive parts with the same speaker, delivery and kind, never crossing a paragraph.
class Chunk(Record):
    id: str
    paragraph: int
    speaker: str
    delivery: Delivery
    kind: SpanKind
    parts: list[ChunkPart]
    pause_after: float

    @property
    def text(self) -> str:
        return " ".join(part.text for part in self.parts)


# One audio transform in an effect's chain, with each parameter's value at full strength (audio.effects.TRANSFORMS
# names the parameters, their ranges and which ones strength scales).
class EffectStep(Record):
    transform: Transform
    params: dict[str, float] = {}


# A named voice effect: an ordered chain of transforms that strength scales from nothing (0) to as written (1), and on
# past it up to max_strength for an exaggerated use. A signed effect also runs down to -max_strength, the chain mirrored
# (a size effect makes a voice larger one way and smaller the other).
class VoiceEffect(Record):
    name: str = Field(min_length=1)
    description: str = ""
    signed: bool = False
    max_strength: float = Field(default=1, ge=1, le=MAX_STRENGTH)
    steps: list[EffectStep] = []


# Every voice effect stories can use; effects.json beside the settings, edited on the Effects page.
class EffectLibrary(Record):
    effects: list[VoiceEffect] = []


# What a chunk is heard with after rendering: the effect's whole chain, so editing the effect remakes its heard copies,
# and the strength. Applied to a copy of the chunk's audio, so it never renders the chunk again.
class HeardEffect(Record):
    effect: VoiceEffect
    strength: float = Field(ge=-MAX_STRENGTH, le=MAX_STRENGTH)
    strength_end: float | None = Field(default=None, ge=-MAX_STRENGTH, le=MAX_STRENGTH)

    @property
    def glides(self) -> bool:
        return self.strength_end is not None and self.strength_end != self.strength


# A moment in the script where a cast member's voice effect changes: from the line span_id (in segment paragraph
# paragraph) on, their lines are heard through effect at strength, until their next change; no effect goes back to the
# voice as rendered. The line can be anyone's: narration saying he picked up the telephone, say. A glide arrives at
# strength gradually instead (see Glide).
class VoiceChange(Record):
    paragraph: int
    span_id: str
    speaker: str
    effect: str = NO_EFFECT
    strength: float = Field(default=0, ge=-MAX_STRENGTH, le=MAX_STRENGTH)
    glide: Glide = ""


# An effect laid over one script line only, on top of whatever its speaker is heard through there: a scene's echo or an
# inner voice, rather than a change in the character. It's never carried on to the next line.
class LineOverlay(Record):
    paragraph: int
    span_id: str
    effect: str = Field(min_length=1)
    strength: float = Field(default=1, ge=-MAX_STRENGTH, le=MAX_STRENGTH)


# Every voice change and line overlay in the story; voice_changes.json, set on the Script tab. One change per line per
# speaker, one overlay per line.
class VoiceChanges(Record):
    changes: list[VoiceChange] = []
    overlays: list[LineOverlay] = []


# sources holds each chunked paragraph's script fingerprint, so a rerun only redoes paragraphs whose script changed.
class ChunkPlan(Record):
    text_plan: TextPlan
    chunks: list[Chunk]
    sources: dict[int, str] = {}


class ChatterboxTurbo(Record):
    engine: Literal["chatterbox-turbo"] = "chatterbox-turbo"
    continuity: Continuity = "rolling"
    seed: int = 42
    sampling: Sampling = Sampling()


EngineSettings = ChatterboxTurbo


# How render treats a take with a problem, set on the Chunks tab: retry it with other seeds, or keep the first take and
# flag it broken (a later full render then leaves it alone; render it again by number). And, set on the Output tab,
# whether the story's audio as it's heard (chunk players, previews, story.mp3 and parts) goes through the denoiser.
class RenderOptions(Record):
    retry: bool = True
    denoise: bool = True

# Turbo stops at about 40 s of audio, which 300 characters stays under.
ENGINE_TEXT_PLANS: dict[str, TextPlan] = {
    "chatterbox-turbo": TextPlan(normalizer="nemo-en", max_chars=300, sentence_pause=0.4, paragraph_pause=0.9),
}


# One take of a chunk. heard is what speech recognition made of it, mismatches the words it said wrong
# ("noticed → knotted"), and longest_pause the longest silence inside it. A take is plausible when its speech rate is
# believable, no words were wrong, and it has no long pause, or when you accepted it as it is. dismissed holds
# mismatches you marked as recognition mishearing a take that was fine; they no longer count against it.
class RenderAttempt(Record):
    continue_from: str | None
    seed: int
    seconds: float
    chars_per_second: float | None
    plausible: bool
    heard: str | None = None
    mismatches: list[str] = []
    longest_pause: float = 0.0
    dismissed: list[str] = []
    accepted: bool = False


# The sidecar render writes beside each chunk's wav: what was sent, to which engine, and each attempt. pauses_trimmed is
# the seconds of silence cut from the kept take's long pauses afterwards.
class RenderRecord(Record):
    chunk_id: str
    position: int
    speaker: str
    delivery: Delivery
    text: str
    voice: str | None
    engine: EngineSettings
    take: int
    attempts: list[RenderAttempt]
    kept: int
    rendered_at: str
    pauses_trimmed: float = 0.0


# Sound-alike groups with these words joined in: a group sharing any of them (any case) takes the rest, groups they
# bridge become one, and with none they form a new group. Each word keeps the first spelling it was given.
def merge_sound_alikes(groups: list[list[str]], words: list[str]) -> list[list[str]]:
    lowered = {w.lower() for w in words}
    touched = [g for g in groups if lowered & {w.lower() for w in g}]
    merged: list[str] = []
    for word in [w for g in touched for w in g] + words:
        if word.lower() not in {m.lower() for m in merged}:
            merged.append(word)
    return [g for g in groups if g not in touched] + [merged]


def _sound_alike_groups(value):
    return [list(pair) for pair in value.items()] if isinstance(value, dict) else value


# Respellings for words TTS gets wrong every time ("Lestrade" → "Les-trahd"), applied only to the text sent to TTS, and
# groups of words the word check takes as the same word ("uh", "uhhh", "ah").
class Pronunciations(Record):
    respellings: dict[str, str] = {}
    sounds_like: Annotated[list[list[str]], BeforeValidator(_sound_alike_groups)] = []

    # Each word the word check takes as another, lowercase, to the one word both sides of the check read it as: a
    # respelling to its word, and each sound-alike to the first of its group.
    def same_words(self) -> dict[str, str]:
        same = {heard.lower(): word.lower() for word, heard in self.respellings.items()}
        same |= {word.lower(): group[0].lower() for group in self.sounds_like for word in group[1:]}
        return {word: as_word for word, as_word in same.items() if word != as_word}


# Who speaks in a chapter (from its script), what happens (beats, from llama, for generation and continuity), a short
# spoiler-free description for the chapter list (blurb, from llama), the script fingerprint it was made from, and
# whether you corrected it by hand since.
class ChapterSummary(Record):
    cast: list[str]
    beats: list[str]
    blurb: str = ""
    made_from: str
    edited: bool = False


# A chapter starts at an original paragraph (clean's numbering, before it splits any) and runs until the next one
# starts. An empty title shows as "Chapter N".
class Chapter(Record):
    start: int = Field(ge=0)
    title: str = ""
    summary: ChapterSummary | None = None


class Chapters(Record):
    chapters: list[Chapter]

    @model_validator(mode="after")
    def _starts_cover_the_story(self):
        starts = [c.start for c in self.chapters]
        if starts and starts[0] != 0:
            raise ValueError("The first chapter must start at paragraph 0.")
        if starts != sorted(set(starts)):
            raise ValueError(f"Chapter starts must be unique and ascending, got {starts}.")
        return self


# Where the model thinks a chapter starts (an original paragraph), the title it gave it and why the scene changes there.
class ChapterSuggestion(Record):
    start: int = Field(ge=0)
    title: str
    reason: str


class ChapterSuggestions(Record):
    suggestions: list[ChapterSuggestion]


# The chapter a branch follows, by its original paragraphs in the parent's numbering (end exclusive).
class BranchPoint(Record):
    chapter_start: int = Field(ge=0)
    chapter_end: int = Field(gt=0)


# A branch's branch.json: where it leaves its parent, what it's about (premise) and who is in it (names from the story's
# cast). Branches from the beats Lab carry what their beats were made from; it's dropped on reading.
class BranchInfo(Record):
    title: str
    after: BranchPoint
    premise: str = ""
    characters: list[str] = []

    @model_validator(mode="before")
    @classmethod
    def _retired_made_from(cls, data):
        return {k: v for k, v in data.items() if k != "made_from"} if isinstance(data, dict) else data


# How the parent tells its story, measured from the story so far: narration and dialogue paragraphs per summary beat,
# and the words in each kind (segment gives each line of dialogue its own paragraph; see chapters.Tally). A scene takes
# its mix of narration and dialogue from it (narrative.scene_mix), and each turn its length.
class Pace(Record):
    narration_per_beat: float = Field(ge=0)
    dialogue_per_beat: float = Field(ge=0)
    narration_words: float = Field(gt=0)
    dialogue_words: float = Field(gt=0)

    @property
    def words(self) -> int:
        return max(10, round(self.narration_words / 5) * 5)


# One paragraph of a scene as the harness plans it: who has it, narration or someone speaking (and how they sound,
# which the script takes as the line's delivery), and what happens in it. text is the writer's paragraph once written,
# problems what looked wrong with it.
class Turn(Record):
    id: str
    speaker: str
    kind: SpanKind
    intent: str
    delivery: Delivery = "neutral"
    text: str = ""
    problems: list[str] = []


# One step of a branch: your direction for where the story heads next, loosely, and the turns planned for it. The
# branch's scenes, in order, are its story.
class Scene(Record):
    id: str
    direction: str
    turns: list[Turn] = []
    problems: list[str] = []


class Option(Record):
    key: str
    label: str
    input: Literal["line", "editor"] | None = None


class Answer(Record):
    choice: str
    text: str | None = None


# A choice offered in the terminal; review questions below are the ones that get recorded. editable seeds an editor option.
class Question(Record):
    id: str
    title: str
    context: str
    options: list[Option]
    default: str
    editable: str = ""


# A one-off choice that isn't recorded, such as a checkpoint between passes.
class Prompt(Question):
    kind: str


class CleanData(Record):
    paragraph: int


# scores is the speaker classifier's probability for each speaker it was asked about, when it was asked.
class SpanData(Record):
    paragraph: int
    span: str
    speakers: list[str]
    scores: dict[str, float] = {}


# The names the cast pass's excerpts gave the first-person narrator, with how many excerpts gave each.
class NarratorData(Record):
    names: list[str]
    counts: list[int]


class CleanQuestion(Question):
    kind: Literal["clean"] = "clean"
    data: CleanData


class SpanQuestion(Question):
    kind: Literal["span"] = "span"
    data: SpanData


class NarratorQuestion(Question):
    kind: Literal["narrator"] = "narrator"
    data: NarratorData


ReviewQuestion = CleanQuestion | SpanQuestion | NarratorQuestion
QuestionKind = Literal["clean", "span", "narrator"]
# settled: closed because a later change (a cast edit, a line edit) made it moot.
QuestionStatus = Literal["open", "answered", "discarded", "settled"]


# One line of questions.jsonl; the last record per question id is its current status.
class QuestionRecord(Record):
    status: QuestionStatus
    question: Annotated[ReviewQuestion, Field(discriminator="kind")]
    answer: Answer | None = None


# What a full run does with a pass whose output is stale: run it (it redoes what changed), start it fresh, or keep it and warn.
WhenStale = Literal["run", "keep"]


# A pipeline pass: the files whose change makes its output stale, the files it writes, the model it needs, and its stale
# policy. An optional pass with no output yet counts as up to date. A pass outside the full run (summarize) only runs
# when you start it, never from `run`. A pass off the Run page works on one thing its own page names (a Lab scene, a
# cast member), so it has no button there.
@dataclass(frozen=True)
class Pass:
    name: str
    depends_on: tuple[str, ...]
    outputs: tuple[str, ...]
    service: Service | None
    when_stale: WhenStale
    optional: bool = False
    full_run: bool = True
    on_run_page: bool = True


PASSES = [
    Pass("clean", (ORIGINAL,), (CLEANED, CLEANED_TEXT), "llama", "run"),
    Pass("segment", (CLEANED_TEXT,), (SEGMENTS,), None, "run"),
    Pass("cast", (), (CAST,), "llama", "keep"),
    Pass("carry", (SEGMENTS,), (ATTRIBUTED,), None, "keep", full_run=False),
    Pass("attribute", (SEGMENTS,), (ATTRIBUTED,), "llama", "run"),
    Pass("chunk", (ATTRIBUTED,), (CHUNKS,), None, "run"),
    Pass("render", (CHUNKS, CAST), (STORY_AUDIO,), "chatterbox", "run"),
    Pass("summarize", (ATTRIBUTED,), (CHAPTERS,), "llama", "keep", optional=True, full_run=False),
    Pass("chapters", (CLEANED_TEXT,), (CHAPTER_SUGGESTIONS,), "llama", "keep", optional=True, full_run=False),
    Pass("describe", (), (CAST,), "llama", "keep", optional=True, full_run=False, on_run_page=False),
    Pass("plan", (), (SCENES,), "llama", "keep", optional=True, full_run=False, on_run_page=False),
    Pass("populate", (), (SCENES,), "writer", "keep", optional=True, full_run=False, on_run_page=False),
]
PASS_BY_NAME = {p.name: p for p in PASSES}
FULL_RUN = [p for p in PASSES if p.full_run]


# Voice lab: work files under voices/<name>/lab/, beside the library clips (default.wav, tender.wav, …) it fills in.
# Provenance runs source → segment (a range of it, reviewed and filed under a delivery) → the delivery clip saved from
# that delivery's enabled segments.
LAB_SOURCES = "lab/sources.jsonl"
VOICE_PROFILE = "voice.jsonl"


# How a voice holds up, for picking it in a cast: a rating from 1 to 10 (None until rated) and a short description.
# disabled lists deliveries no good clip could be made for: rendering skips their clips, even ones on disk, and uses the
# nearest delivery that has one, as if they'd never been made.
class VoiceProfile(Record):
    rating: int | None = Field(default=None, ge=1, le=10)
    description: str = ""
    disabled: list[Delivery] = []
LAB_SOURCE_DIR = "lab/sources"
LAB_SEGMENTS = "segments.jsonl"
LAB_DELIVERIES = "lab/deliveries.jsonl"
LAB_DELIVERY_SETTINGS = "lab/delivery_settings.jsonl"
LAB_PREVIEW_LOG = "lab/previews.jsonl"
LAB_BUNDLES = "lab/bundles"
LAB_REPLACED = "lab/replaced"
LAB_PREVIEWS = "lab/previews"
LAB_COMPARE = "lab/compare"
LAB_LOGS = "lab/logs"
LAB_SAMPLE_RATE = 24000
PEAKS_PER_SECOND = 100


# An imported recording. Its folder lab/sources/<id>/ holds the file as imported, audio.wav (mono, LAB_SAMPLE_RATE)
# once decoded, peaks.json for the waveform and segments.jsonl once analysed.
class Source(Record):
    id: str
    name: str
    original: str
    sha1: str
    imported_at: str


# Measured from the audio alone; words_per_second needs a transcript.
class Cues(Record):
    seconds: float
    loudness_db: float
    loudness_swing_db: float
    pitch_hz: float | None
    pitch_range_semitones: float | None
    words_per_second: float | None = None


SegmentReview = Literal["unreviewed", "listened", "rejected"]


# A segment's place in one delivery: whether it's joined into that delivery's clip, and where in its order.
class Membership(Record):
    delivery: Delivery
    enabled: bool = True
    order: int = 0


# Segments saved before they could be in several deliveries carry one delivery, enabled and order of their own.
def as_memberships(row):
    if not isinstance(row, dict) or "delivery" not in row:
        return row
    row = dict(row)
    delivery, enabled, order = row.pop("delivery"), row.pop("enabled", True), row.pop("order", 0)
    row["deliveries"] = [{"delivery": delivery, "enabled": enabled, "order": order}] if delivery else []
    return row


# Segments from chatterbox's voice lab carry its speaker search's match; a segment the search found reads as suggested.
def _without_speaker_search(row):
    if not isinstance(row, dict) or not {"matched", "match_score"} & row.keys() and row.get("origin") != "matched":
        return row
    row = {k: v for k, v in row.items() if k not in ("matched", "match_score")}
    if row.get("origin") == "matched":
        row["origin"] = "suggested"
    return row


# A stretch of a source's audio.wav, start to end in seconds: suggested by the analysis (whole phrases between pauses,
# 6-15 s) or created by dragging, and adjusted once its range is edited. Segments may overlap. Listened means it was
# played as a segment. stale means cues and score were measured on an older range (Refresh re-measures);
# transcript_stale the same for the transcript, which is only made on request. A segment can be in several deliveries
# (a baseline beside each delivery's affect), each with its own enabled and order.
class Segment(Record):
    id: str
    source: str
    start: float
    end: float
    origin: Literal["suggested", "created"] = "suggested"
    adjusted: bool = False
    review: SegmentReview = "unreviewed"
    name: str = ""
    transcript: str = ""
    cues: Cues | None = None
    score: float = 0.0
    stale: bool = False
    transcript_stale: bool = False
    deliveries: list[Membership] = []

    @model_validator(mode="before")
    @classmethod
    def old_delivery(cls, row):
        return as_memberships(_without_speaker_search(row))

    @property
    def label(self) -> str:
        return self.name or self.id

    def membership(self, delivery: str) -> Membership | None:
        return next((m for m in self.deliveries if m.delivery == delivery), None)

    # A copy with its membership in delivery changed, added (at the end of changes' order) or, with None, removed.
    def with_membership(self, delivery: str, changes: dict | None) -> "Segment":
        kept = [m for m in self.deliveries if m.delivery != delivery]
        if changes is not None:
            current = self.membership(delivery) or Membership(delivery=cast(Delivery, delivery))
            kept.append(current.model_copy(update=changes))
        ordered = [m for d in DELIVERIES for m in kept if m.delivery == d]
        return self.model_copy(update={"deliveries": ordered})

    @property
    def seconds(self) -> float:
        return round(self.end - self.start, 2)


# A delivery clip saved into the voice folder (file), and the segments it was joined from, in order; key fingerprints
# that composition (segments and their ranges) so the lab can tell when it has changed since. transcript is the whole
# clip's, made on request; saving again starts a new row without one. eq is the tag of the EQ baked into the file
# (Eq.tag) and eq_settings its values; trim whether its segments' silences were tightened. Last row per delivery wins.
class DeliveryClip(Record):
    delivery: Delivery
    file: str
    parts: list[str]
    key: str
    saved_at: str
    transcript: str = ""
    eq: str = "none"
    eq_settings: "Eq | None" = None
    trim: bool = False


# A line Turbo spoke with a delivery's voice prompt (Preview in Turbo), kept in lab/previews/<file>. prompt fingerprints
# the prompt it used (the segments, their ranges and the EQ), the same way a saved DeliveryClip does, so previews of
# different compositions can be told apart.
class DeliveryPreview(Record):
    delivery: Delivery
    line: str
    file: str
    prompt: str
    made_at: str


# A three-band EQ for a delivery clip: a low shelf, a middle band (width in octaves) and a high shelf. A band with no
# gain is left out. Chatterbox copies the sound of its reference, so this shapes every line the clip voices.
class Eq(Record):
    low_hz: float = Field(default=300, ge=40, le=1000)
    low_db: float = Field(default=0, ge=-12, le=12)
    mid_hz: float = Field(default=2500, ge=200, le=10000)
    mid_octaves: float = Field(default=1.5, ge=0.3, le=4)
    mid_db: float = Field(default=0, ge=-12, le=12)
    high_hz: float = Field(default=6000, ge=1000, le=16000)
    high_db: float = Field(default=0, ge=-12, le=12)

    # The preset these settings are, else custom with a short hash of them; it names the EQ in fingerprints and files.
    @property
    def tag(self) -> str:
        preset = next((name for name, eq in EQ_PRESETS.items() if eq == self), None)
        return preset or f"custom-{hashlib.sha1(self.model_dump_json().encode()).hexdigest()[:6]}"


# Starting points for the EQ, each with what it's for.
EQ_PRESETS = {
    "none": Eq(),
    "warm": Eq(low_hz=300, low_db=5, high_hz=6000, high_db=-3),
    "clear": Eq(low_hz=150, low_db=-2, high_hz=3000, high_db=5),
    "soften": Eq(mid_hz=7000, mid_octaves=1.5, mid_db=-6, high_hz=10000, high_db=-3),
}
EQ_PRESET_NOTES = {
    "none": "As recorded",
    "warm": "For thin or tinny clips: lifts the low end, softens the top",
    "clear": "For muffled or dull clips: lifts presence and air, trims mud",
    "soften": "For harsh or hissy clips: cuts sibilance and hiss",
}


# A preset's name from before the EQ had bands reads as that preset's settings.
def as_eq(value):
    return EQ_PRESETS[value] if isinstance(value, str) and value in EQ_PRESETS else value


DEFAULT_HISS_DB = -62.0
HISS_RANGE_DB = (-90.0, -40.0)


# A delivery's working settings: its EQ, chosen before saving so the unsaved player and Preview in Turbo hear the same
# thing; custom when its bands are set by hand rather than from a preset (the card shows them then); trim, whether each
# segment's silences are tightened when joined; hiss_db, the level of the noise floor laid under the joined clip (None
# for none); free notes; and the line its last trim × EQ comparison spoke. Last row per delivery wins.
class DeliverySettings(Record):
    delivery: Delivery
    eq: Annotated[Eq, BeforeValidator(as_eq)] = Eq()
    custom: bool = False
    trim: bool = False
    hiss_db: float | None = DEFAULT_HISS_DB
    notes: str = ""
    compare_line: str = ""


DeliveryClip.model_rebuild()
