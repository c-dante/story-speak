import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar, cast

import ftfy
from pydantic import BaseModel, ValidationError
from story_speak.core.glides import ended_glides
from story_speak.core.record_db import RecordDb, RowKey
from story_speak.core.schema import (
    ATTRIBUTED,
    AUDIO,
    BRANCH,
    BRANCH_SEP,
    BRANCHES,
    SCENES,
    BranchInfo,
    Scene,
    CAST,
    CHAPTER_SUGGESTIONS,
    CHAPTERS,
    Chapter,
    ChapterSuggestions,
    Chapters,
    LAB_DELIVERIES,
    LAB_DELIVERY_SETTINGS,
    LAB_PREVIEW_LOG,
    LAB_PREVIEWS,
    DeliveryClip,
    DeliveryPreview,
    Delivery,
    DeliverySettings,
    Eq,
    LAB_SEGMENTS,
    LAB_SOURCE_DIR,
    LAB_SOURCES,
    VOICE_PROFILE,
    Segment,
    Source,
    VoiceProfile,
    CHUNKS,
    CLEANED,
    CLEANED_TEXT,
    CLEAN_OPTIONS,
    FOLDER_META,
    ORIGINAL,
    PASS_BY_NAME,
    QUESTIONS,
    PRONUNCIATIONS,
    RENDER_OPTIONS,
    RENDER_SETTINGS,
    SEGMENT_EDITS,
    SEGMENTS,
    Answer,
    AttributedParagraph,
    Cast,
    ChunkPlan,
    FolderMeta,
    CleanedParagraph,
    CleanOptions,
    EngineSettings,
    QuestionKind,
    QuestionRecord,
    Pronunciations,
    QuestionStatus,
    RenderOptions,
    RenderRecord,
    ReviewQuestion,
    SegmentEdit,
    SegmentedParagraph,
    VOICE_CHANGES,
    LineOverlay,
    VoiceChange,
    VoiceChanges,
)

PassStatus = Literal["not run", "incomplete", "stale", "current"]
PassAction = Literal["skip", "run", "keep"]
# The pass that rebuilds each record: the first that writes it, so a pass that only edits one (describe on the cast)
# isn't named as its fix.
FILE_PASS = {output: p.name for p in reversed(PASS_BY_NAME.values()) for output in p.outputs}
R = TypeVar("R", bound=BaseModel)
RETIRED_QUESTION_KINDS = {"voice", "merge", "dramatize"}
P = TypeVar("P", CleanedParagraph, AttributedParagraph, SegmentEdit)


class StoryError(Exception):
    pass


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "speaker"


# A question record of a kind the pipeline no longer asks (voice questions became picks on the Cast tab; merges are done
# by hand there).
def retired_question(line: str) -> bool:
    try:
        return json.loads(line).get("question", {}).get("kind") in RETIRED_QUESTION_KINDS
    except (json.JSONDecodeError, AttributeError):
        return False


def _problem(error: ValidationError) -> str:
    first = error.errors()[0]
    return f"{'.'.join(str(part) for part in first['loc'])}: {first['msg']}"


# Each row collection's key: saving a row replaces the one with the same key.
ROW_KEYS: dict[str, RowKey] = {
    CLEANED: lambda row: str(row["paragraph"]),
    SEGMENT_EDITS: lambda row: str(row["paragraph"]),
    ATTRIBUTED: lambda row: str(row["paragraph"]),
    QUESTIONS: lambda row: row["question"]["id"],
    SCENES: lambda row: row["id"],
    LAB_SOURCES: lambda row: row["id"],
    LAB_DELIVERIES: lambda row: row["delivery"],
    LAB_DELIVERY_SETTINGS: lambda row: row["delivery"],
    LAB_PREVIEW_LOG: lambda row: row["file"],
}


# Creates a story's work folder from its raw text, which becomes original.txt for clean to read; never replaces a story.
def import_story(work_root: Path, name: str, text: str, fix_encoding: bool = False) -> "Story":
    if not re.search(r"[A-Za-z0-9]", name):
        raise ValueError("Give the story a name with at least one letter or digit.")
    if not text.strip():
        raise ValueError("That file is empty. Pick the story's .txt file.")
    story = Story(work_root / slug(name))
    if story.work.exists():
        raise ValueError(f"A story named {story.name} already exists. Pick another name.")
    story.work.mkdir(parents=True)
    story.write_original(ftfy.fix_text(text, uncurl_quotes=False) if fix_encoding else text)
    return story


def _latest_by_paragraph(rows: list[P]) -> list[P]:
    latest = {row.paragraph: row for row in rows}
    return [latest[p] for p in sorted(latest)]


# A record naming a file that's gone from its folder: one row of a collection, or the whole collection when key is None.
@dataclass(frozen=True)
class Orphan:
    collection: str
    key: str | None
    missing: str


# A folder whose records (schema documents and rows) live in its SQLite file and whose inputs and assets stay files.
# A bad row or document is skipped and noted instead of failing. A folder from before the database takes in its record
# files the first time it's opened.
class RecordFolder:
    DB = "records.db"
    FILES: frozenset[str] = frozenset()
    LEGACY: tuple[str, ...] = (FOLDER_META,)

    def __init__(self, root: Path):
        self.root = root
        self.skipped: list[str] = []
        self._db: RecordDb | None = None

    @property
    def _records(self) -> RecordDb:
        if self._db is None:
            db = RecordDb(self.root / self.DB, ROW_KEYS)
            legacy = [] if db.path.exists() else [n for n in self._legacy_names() if self.path(n).is_file()]
            if legacy:
                db.import_files(self.root, legacy)
            self._db = db
        return self._db

    # The record files a folder from before the database may hold, by name.
    def _legacy_names(self) -> list[str]:
        return list(self.LEGACY)

    # Notes something unreadable that was left out, so the folder keeps working and the UI or pass can say what's missing.
    def skip(self, error: StoryError):
        if str(error) not in self.skipped:
            self.skipped.append(str(error))

    @property
    def name(self) -> str:
        return self.root.name

    # Where a file the folder holds lives on disk: inputs, audio, logs and other assets. Records go through the methods below.
    def path(self, name: str) -> Path:
        return self.root / name

    # The storage primitives: everything the folder keeps is read and written through these, by name. Names in FILES are
    # files in the folder; every other name is a record in its database.
    def has(self, name: str) -> bool:
        return self.path(name).is_file() if name in self.FILES else self._records.has(name)

    def remove(self, name: str):
        if name in self.FILES:
            self.path(name).unlink(missing_ok=True)
        else:
            self._records.remove(name)

    # When a record last changed, as a timestamp; None when there is none.
    def changed_at(self, name: str) -> float | None:
        if name in self.FILES:
            return self.path(name).stat().st_mtime if self.path(name).is_file() else None
        return self._records.changed_at(name)

    def _text(self, name: str) -> str:
        if name in self.FILES:
            return self.path(name).read_text(encoding="utf-8")
        text = self._records.document(name)
        if text is None:
            raise StoryError(f"{self.name} has no {name}. Run the pass that makes it first.")
        return text

    def _put_text(self, name: str, text: str):
        if name in self.FILES:
            self.path(name).parent.mkdir(parents=True, exist_ok=True)
            self.path(name).write_text(text, encoding="utf-8")
        else:
            self._records.put_document(name, text)

    # A collection's rows; one that doesn't match the schema is skipped and noted, and one `obsolete` matches is dropped quietly.
    def _read(self, name: str, model: type[R], obsolete: Callable[[str], bool] = lambda body: False) -> list[R]:
        rows = []
        for key, body in self._records.rows(name):
            if obsolete(body):
                continue
            try:
                rows.append(model.model_validate_json(body))
            except ValidationError as e:
                self.skip(StoryError(f"{self.name}'s {name} record {key} doesn't match {model.__name__} ({_problem(e)}), "
                                     "so it was skipped. Saving that record again replaces it."))
        return rows

    # Replaces a collection's rows with these, in this order.
    def _write(self, name: str, rows: Sequence[BaseModel]):
        self._records.replace_rows(name, [row.model_dump_json() for row in rows])

    # Saves one row of a keyed collection, replacing the row with the same key.
    def _save(self, name: str, row: BaseModel):
        self._records.save_row(name, row.model_dump_json())

    # A record the caller needs: a missing or unreadable one raises, naming the pass that rebuilds it.
    def _load(self, model: type[R], name: str) -> R:
        try:
            return model.model_validate_json(self._text(name))
        except ValidationError as e:
            rebuild = f" Rerun `{FILE_PASS[name]}` to rebuild it." if name in FILE_PASS else ""
            raise StoryError(f"{self.name}'s {name} doesn't match {model.__name__} ({_problem(e)}).{rebuild}") from None

    # A record that's fine to do without: None when it's missing or unreadable (noted as skipped).
    def _optional(self, model: type[R], name: str) -> R | None:
        if not self.has(name):
            return None
        try:
            return self._load(model, name)
        except StoryError as e:
            self.skip(e)
            return None

    def _put(self, name: str, record: BaseModel):
        self._put_text(name, record.model_dump_json())

    # When each piece of the folder's own work last changed: its records and the files beside them (the story's text, a
    # voice's clips). Logs, audio and other subfolders don't count, and neither does the database file itself.
    def _own_times(self) -> list[float]:
        records = [t for name in self._records.names() if name != FOLDER_META and (t := self._records.changed_at(name)) is not None]
        files = [p.stat().st_mtime for p in self.root.iterdir() if p.is_file() and not p.name.startswith(self.DB)] if self.root.is_dir() else []
        return records + files

    # When the folder was started, as a timestamp: kept the first time it's asked for, from its oldest work for a folder
    # that began before there was any metadata. None for a folder with nothing in it.
    def created(self) -> float | None:
        kept = self._optional(FolderMeta, FOLDER_META)
        if kept:
            return kept.created
        times = self._own_times()
        if not times:
            return None
        self._put(FOLDER_META, FolderMeta(created=min(times)))
        return min(times)

    # When the folder's own work last changed, as a timestamp; None for a folder with nothing in it.
    def updated(self) -> float | None:
        return max(self._own_times(), default=None)

    # The folder's database, for the debug page to inspect.
    @property
    def database(self) -> RecordDb:
        return self._records

    # Records naming a file deleted by hand; a folder whose records name no files has none.
    def orphans(self) -> list[Orphan]:
        return []

    # Removes the records orphans() finds and says how many.
    def clear_orphans(self) -> int:
        found = self.orphans()
        for orphan in found:
            if orphan.key is None:
                self._records.remove(orphan.collection)
            else:
                self._records.remove_row(orphan.collection, orphan.key)
        return len(found)


# A story's work folder: every pass and the server read and write its records through here. Its text stays a file.
class Story(RecordFolder):
    DB = "story.db"
    FILES = frozenset({ORIGINAL})
    LEGACY = (CLEANED, CLEANED_TEXT, CLEAN_OPTIONS, SEGMENTS, SEGMENT_EDITS, CAST, ATTRIBUTED, CHUNKS, QUESTIONS,
              RENDER_SETTINGS, RENDER_OPTIONS, PRONUNCIATIONS, VOICE_CHANGES, CHAPTERS, CHAPTER_SUGGESTIONS, FOLDER_META,
              BRANCH)

    # Besides the fixed names: each take's render record and any kept copy of the script.
    def _legacy_names(self) -> list[str]:
        takes = [f"{AUDIO}/{p.name}" for p in sorted(self.path(AUDIO).glob("*.json"))] if self.path(AUDIO).is_dir() else []
        copies = [p.name for p in sorted(self.root.glob(f"{ATTRIBUTED}.*"))] if self.root.is_dir() else []
        return list(dict.fromkeys([*self.LEGACY, *takes, *copies]))

    @property
    def work(self) -> Path:
        return self.root

    def require(self, pass_name: str):
        missing = [name for name in PASS_BY_NAME[pass_name].outputs if not self.has(name)]
        if missing:
            raise StoryError(f"{self.name} has no {missing[0]}. Run the `{pass_name}` pass first.")

    # Whether a pass has work to do. Attribute and chunk check every paragraph's content against what they made, so that
    # alone decides: a newer timestamp only says something was saved again, and when it's the same text they have
    # nothing to redo, never save, and would stay out of date for good. Other passes go by when their inputs last
    # changed.
    def status(self, pass_name: str) -> PassStatus:
        step = PASS_BY_NAME[pass_name]
        made = [self.changed_at(name) for name in step.outputs]
        if None in made:
            return "current" if step.optional else "not run"
        exact = {"attribute": self.unattributed, "chunk": self.unchunked}.get(pass_name)
        if exact:
            return "incomplete" if exact() else "current"
        oldest = min(t for t in made if t is not None)
        if any((t := self.changed_at(name)) is not None and t > oldest for name in step.depends_on):
            return "stale"
        return "incomplete" if pass_name == "clean" and self.recleanable() else "current"

    # Paragraphs whose script has no attribution yet, whose spans changed since (a hand edit, say), or that are marked to
    # attribute again.
    def unattributed(self) -> list[int]:
        done = {row.paragraph: None if row.reattribute else [(s.id, s.kind, s.source) for s in row.spans] for row in self.attributed()}
        return [row.paragraph for row in self.script_segments() if done.get(row.paragraph) != [(s.id, s.kind, s.text) for s in row.spans]]

    # What a full run does with a pass: skip it when current, run it when missing or unfinished, else its stale policy.
    def next_action(self, pass_name: str) -> PassAction:
        status = self.status(pass_name)
        if status == "current":
            return "skip"
        if status in ("not run", "incomplete"):
            return "run"
        return PASS_BY_NAME[pass_name].when_stale

    def original(self) -> str:
        return self._text(ORIGINAL)

    def write_original(self, text: str):
        self._put_text(ORIGINAL, text)

    def cleaned(self) -> list[CleanedParagraph]:
        return _latest_by_paragraph(self._read(CLEANED, CleanedParagraph))

    def save_cleaned(self, row: CleanedParagraph):
        self._save(CLEANED, row)

    def write_cleaned(self, rows: list[CleanedParagraph]):
        self._write(CLEANED, rows)

    # Paragraphs cleaned with the other choice of toning down exclamations than the story's now.
    def recleanable(self) -> list[int]:
        tone = self.clean_options().tone_exclamations
        return [row.paragraph for row in self.cleaned() if row.exclamations_toned != tone]

    def clean_options(self) -> CleanOptions:
        return self._optional(CleanOptions, CLEAN_OPTIONS) or CleanOptions()

    def write_clean_options(self, options: CleanOptions):
        self._put(CLEAN_OPTIONS, options)

    # Which original paragraph each segment paragraph came from (clean_of), and the first segment paragraph of each
    # original one (segment_of): clean can split a paragraph in two, so segment, script and chunk numbers drift from
    # the original's.
    def paragraph_map(self) -> dict[str, dict[int, int]]:
        clean_of, segment_of, number = {}, {}, 0
        for row in self.cleaned():
            segment_of[row.paragraph] = number
            for text in row.cleaned:
                if text.strip():
                    clean_of[number] = row.paragraph
                    number += 1
        return {"clean_of": clean_of, "segment_of": segment_of}

    def cleaned_text(self) -> str:
        return self._text(CLEANED_TEXT)

    # Leaves the text alone when it's unchanged, so accepting a flagged paragraph as it is doesn't make segment stale.
    def write_cleaned_text(self):
        text = "\n\n".join(p for row in self.cleaned() for p in row.cleaned) + "\n"
        if not self.has(CLEANED_TEXT) or self.cleaned_text() != text:
            self._put_text(CLEANED_TEXT, text)

    def segments(self) -> list[SegmentedParagraph]:
        return self._read(SEGMENTS, SegmentedParagraph)

    def write_segments(self, rows: list[SegmentedParagraph]):
        self._write(SEGMENTS, rows)

    # The hand edits that still change something, by paragraph; an edit made before segment gave the paragraph new text is
    # dropped, and an undone edit matches its paragraph again.
    def segment_edits(self) -> dict[int, SegmentEdit]:
        rows = {row.paragraph: row for row in self.segments()}
        return {
            e.paragraph: e for e in _latest_by_paragraph(self._read(SEGMENT_EDITS, SegmentEdit))
            if e.paragraph in rows and rows[e.paragraph].text == e.based_on and (e.skipped or e.spans != rows[e.paragraph].spans)
        }

    def save_segment_edit(self, row: SegmentEdit):
        self._save(SEGMENT_EDITS, row)

    # The segments the script is built from: each paragraph as written or hand edited.
    def script_segments(self) -> list[SegmentedParagraph]:
        edits = self.segment_edits()
        return [edits[row.paragraph].applied() if row.paragraph in edits else row for row in self.segments()]

    def cast(self) -> Cast:
        self.require("cast")
        return self._load(Cast, CAST)

    def write_cast(self, cast: Cast):
        self._put(CAST, cast)

    def attributed(self) -> list[AttributedParagraph]:
        return _latest_by_paragraph(self._read(ATTRIBUTED, AttributedParagraph))

    def save_attributed(self, row: AttributedParagraph):
        self._save(ATTRIBUTED, row)

    def write_attributed(self, rows: list[AttributedParagraph]):
        self._write(ATTRIBUTED, rows)

    # Keeps the script as it is now under a label, to go back to by hand if a bulk change goes wrong.
    def keep_attributed_copy(self, label: str):
        if self.has(ATTRIBUTED):
            self._write(f"{ATTRIBUTED}.{label}", self.attributed())

    def attributed_copy(self, label: str) -> list[AttributedParagraph]:
        return self._read(f"{ATTRIBUTED}.{label}", AttributedParagraph)

    def chunk_plan(self) -> ChunkPlan:
        self.require("chunk")
        return self._load(ChunkPlan, CHUNKS)

    # The chunk plan to build on, or None when there isn't one or it can't be read (then everything is chunked again).
    def previous_chunk_plan(self) -> ChunkPlan | None:
        return self._optional(ChunkPlan, CHUNKS)

    # Paragraphs whose chunks are outdated because their script changed or went away since chunking.
    def unchunked(self) -> list[int]:
        from story_speak.text.text_prep import paragraphs_to_chunk

        plan = self.previous_chunk_plan()
        return paragraphs_to_chunk(plan, self.attributed(), plan.text_plan) if plan else []

    def write_chunk_plan(self, plan: ChunkPlan):
        self._put(CHUNKS, plan)

    def render_settings(self) -> EngineSettings:
        return self._optional(EngineSettings, RENDER_SETTINGS) or EngineSettings()

    def write_render_settings(self, settings: EngineSettings):
        self._put(RENDER_SETTINGS, settings)

    def render_options(self) -> RenderOptions:
        return self._optional(RenderOptions, RENDER_OPTIONS) or RenderOptions()

    def write_render_options(self, options: RenderOptions):
        self._put(RENDER_OPTIONS, options)

    # A take's record is named for its wav: audio/0001_x.wav has audio/0001_x.json.
    def _render_record_name(self, wav: Path) -> str:
        return os.path.relpath(wav.with_suffix(".json"), self.root)

    def render_record(self, wav: Path) -> RenderRecord | None:
        return self._optional(RenderRecord, self._render_record_name(wav))

    def write_render_record(self, wav: Path, record: RenderRecord):
        self._put(self._render_record_name(wav), record)

    def remove_render_record(self, wav: Path):
        self.remove(self._render_record_name(wav))

    # Render records whose take's wav is gone.
    def orphans(self) -> list[Orphan]:
        takes = [name for name in self._records.names() if name.startswith(f"{AUDIO}/") and name.endswith(".json")]
        return [Orphan(name, None, wav) for name in takes if not self.path(wav := name.removesuffix(".json") + ".wav").is_file()]

    # A take reused under a new name brings its record along; keep_source leaves the old one for the take still using it.
    def move_render_record(self, source: Path, target: Path, keep_source: bool):
        record = self.render_record(source)
        if record is None:
            return
        self.write_render_record(target, record)
        if not keep_source:
            self.remove_render_record(source)

    def pronunciations(self) -> Pronunciations:
        return self._optional(Pronunciations, PRONUNCIATIONS) or Pronunciations()

    def write_pronunciations(self, pronunciations: Pronunciations):
        self._put(PRONUNCIATIONS, pronunciations)

    def _voice_changes_file(self) -> VoiceChanges:
        return self._optional(VoiceChanges, VOICE_CHANGES) or VoiceChanges()

    def voice_changes(self) -> list[VoiceChange]:
        changes = self._voice_changes_file().changes
        if not any(c.glide == "next" for c in changes):
            return changes
        lines = [(row.paragraph, span.id, span.speaker, span.kind) for row in self.attributed() for span in row.spans]
        return ended_glides(changes, lines)

    def write_voice_changes(self, changes: list[VoiceChange]):
        ordered = sorted(changes, key=lambda c: (c.paragraph, c.span_id, c.speaker))
        self._put(VOICE_CHANGES, self._voice_changes_file().model_copy(update={"changes": ordered}))

    def line_overlays(self) -> list[LineOverlay]:
        return self._voice_changes_file().overlays

    def write_line_overlays(self, overlays: list[LineOverlay]):
        ordered = sorted(overlays, key=lambda o: (o.paragraph, o.span_id))
        self._put(VOICE_CHANGES, self._voice_changes_file().model_copy(update={"overlays": ordered}))

    # The story's chapters; a story without chapters is one chapter.
    def chapters(self) -> Chapters:
        return self._optional(Chapters, CHAPTERS) or Chapters(chapters=[Chapter(start=0)])

    def write_chapters(self, chapters: Chapters):
        self._put(CHAPTERS, chapters)

    # The model's proposed chapters, waiting for you to accept them; None when there are none.
    def chapter_suggestions(self) -> ChapterSuggestions | None:
        return self._optional(ChapterSuggestions, CHAPTER_SUGGESTIONS)

    def write_chapter_suggestions(self, suggestions: ChapterSuggestions):
        self._put(CHAPTER_SUGGESTIONS, suggestions)

    # The current record of each question, in the order questions were first asked.
    def questions(self) -> list[QuestionRecord]:
        latest = {record.question.id: record for record in self._read(QUESTIONS, QuestionRecord, retired_question)}
        return list(latest.values())

    def open_questions(self, kind: QuestionKind | None = None) -> list[ReviewQuestion]:
        return [r.question for r in self.questions() if r.status == "open" and kind in (None, r.question.kind)]

    def record_question(self, question: ReviewQuestion, status: QuestionStatus, answer: Answer | None = None):
        self._save(QUESTIONS, QuestionRecord(status=status, question=question, answer=answer))

    def discard_questions(self, kind: QuestionKind):
        for question in self.open_questions(kind):
            self.record_question(question, "discarded")

    def branches(self) -> list["Branch"]:
        folder = self.path(BRANCHES)
        return [Branch(p) for p in sorted(folder.iterdir()) if is_branch(p)] if folder.is_dir() else []

    # The story at the top of the ancestry, whose cast every branch below it uses.
    @property
    def story(self) -> "Story":
        return self


# A story folder made in the Narrative Lab, in its parent's branches/ folder. Its name is its path below work/ with
# /branches/ written as ~, and its cast.json is always its story's, copied again on open whenever that one changed.
class Branch(Story):
    def __init__(self, root: Path):
        super().__init__(root)
        self.sync_cast()

    @property
    def parent(self) -> Story:
        return story_at(self.root.parent.parent)

    @property
    def story(self) -> Story:
        return self.parent.story

    @property
    def name(self) -> str:
        return f"{self.parent.name}{BRANCH_SEP}{self.root.name}"

    def info(self) -> BranchInfo:
        return self._load(BranchInfo, BRANCH)

    def write_info(self, info: BranchInfo):
        self._put(BRANCH, info)

    # The branch's scenes in story order, which is the order they were started in.
    def scenes(self) -> list[Scene]:
        return self._read(SCENES, Scene)

    def save_scene(self, scene: Scene):
        self._save(SCENES, scene)

    def delete_scene(self, scene_id: str):
        self._records.remove_row(SCENES, scene_id)

    def write_cast(self, cast: Cast):
        raise ValueError(f"{self.name} uses {self.story.name}'s cast. Edit it on {self.story.name}'s Cast tab.")

    # Copies the story's cast here, with its voice library made relative to this folder; leaves an unchanged copy alone.
    def sync_cast(self):
        story = self.story
        if not story.has(CAST):
            return
        cast = story._load(Cast, CAST)
        library = os.path.relpath((story.work / cast.voice_library).resolve(), self.work.resolve())
        copy = cast.model_copy(update={"voice_library": library})
        if self._optional(Cast, CAST) != copy:
            self._put(CAST, copy)


def is_branch(folder: Path) -> bool:
    return Story(folder).has(BRANCH)


# Starts a branch in a new folder; the folder must not exist yet.
def new_branch(folder: Path, info: BranchInfo) -> "Branch":
    folder.mkdir(parents=True)
    Story(folder)._put(BRANCH, info)
    return Branch(folder)


# The story or branch in a work folder.
def story_at(folder: Path) -> Story:
    return Branch(folder) if is_branch(folder) else Story(folder)


# The story or branch a name addresses: a folder under work_root, then one branches/ folder per ~.
def story_named(work_root: Path, name: str) -> Story:
    first, *rest = name.split(BRANCH_SEP)
    folder = work_root / first
    if first in ("", ".", "..") or "/" in first or not folder.is_dir():
        raise StoryError(f"No story “{first}” in {work_root}. Pick one from the list or import it.")
    for part in rest:
        folder = folder / BRANCHES / part
        if slug(part) != part or not is_branch(folder):
            raise StoryError(f"No branch “{part}” in {folder.parent.parent.name}. Pick one from the story list.")
    return story_at(folder)


# A voice's library folder: the delivery clips Turbo reads (default.wav, tender.wav, …) beside its lab's records, and the
# lab's recordings and work audio in lab/.
class VoiceLab(RecordFolder):
    DB = "voice.db"
    LEGACY = (VOICE_PROFILE, LAB_SOURCES, LAB_DELIVERIES, LAB_DELIVERY_SETTINGS, LAB_PREVIEW_LOG, FOLDER_META)

    # Besides the fixed names: each source's segments.
    def _legacy_names(self) -> list[str]:
        folder = self.path(LAB_SOURCE_DIR)
        segments = [f"{LAB_SOURCE_DIR}/{p.parent.name}/{LAB_SEGMENTS}" for p in sorted(folder.glob(f"*/{LAB_SEGMENTS}"))] if folder.is_dir() else []
        return [*self.LEGACY, *segments]

    def profile(self) -> VoiceProfile:
        return next(iter(self._read(VOICE_PROFILE, VoiceProfile)), VoiceProfile())

    def save_profile(self, profile: VoiceProfile):
        self._write(VOICE_PROFILE, [profile])

    def sources(self) -> list[Source]:
        return self._read(LAB_SOURCES, Source)

    def source(self, source_id: str) -> Source:
        found = next((s for s in self.sources() if s.id == source_id), None)
        if found is None:
            raise StoryError(f"No source {source_id} in {self.name}'s lab. Pick one from the lab's source list.")
        return found

    # Copies an imported recording into lab/sources/<id>/ as it came; decoding and analysis happen in a job.
    def add_source(self, name: str, data: bytes) -> Source:
        if not data:
            raise ValueError(f"{name} is empty. Pick the recording again.")
        source_id = f"s{len(self.sources()) + 1}"
        original = f"original{Path(name).suffix.lower() or '.audio'}"
        folder = self.source_dir(source_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / original).write_bytes(data)
        source = Source(id=source_id, name=name, original=original, sha1=hashlib.sha1(data).hexdigest(),
                        imported_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        self._save(LAB_SOURCES, source)
        return source

    def source_dir(self, source_id: str) -> Path:
        return self.path(LAB_SOURCE_DIR) / source_id

    def audio(self, source_id: str) -> Path:
        return self.source_dir(source_id) / "audio.wav"

    def peaks(self, source_id: str) -> Path:
        return self.source_dir(source_id) / "peaks.json"

    def segments(self, source_id: str) -> list[Segment]:
        return self._read(f"{LAB_SOURCE_DIR}/{source_id}/{LAB_SEGMENTS}", Segment)

    def all_segments(self) -> list[Segment]:
        return [s for source in self.sources() for s in self.segments(source.id)]

    def write_segments(self, source_id: str, rows: list[Segment]):
        self._write(f"{LAB_SOURCE_DIR}/{source_id}/{LAB_SEGMENTS}", rows)

    # Segment ids are <source>r<n>, so the id alone finds its source's file.
    def segment(self, segment_id: str) -> Segment:
        source_id = segment_id.rsplit("r", 1)[0]
        found = next((s for s in self.segments(source_id) if s.id == segment_id), None)
        if found is None:
            raise ValueError(f"No segment {segment_id} in this voice's lab. Refresh the page.")
        return found

    def update_segment(self, segment: Segment) -> Segment:
        self.segment(segment.id)
        self.write_segments(segment.source, [segment if s.id == segment.id else s for s in self.segments(segment.source)])
        return segment

    def next_segment_id(self, source_id: str) -> str:
        numbers = [int(s.id.rsplit("r", 1)[1]) for s in self.segments(source_id) if s.id.rsplit("r", 1)[-1].isdigit()]
        return f"{source_id}r{max(numbers, default=0) + 1}"

    def analysed(self, source_id: str) -> bool:
        return self.has(f"{LAB_SOURCE_DIR}/{source_id}/{LAB_SEGMENTS}")

    # Each delivery's latest saved clip and what it was joined from.
    def delivery_clips(self) -> dict[str, DeliveryClip]:
        return {row.delivery: row for row in self._read(LAB_DELIVERIES, DeliveryClip)}

    def save_delivery_clip(self, row: DeliveryClip):
        self._save(LAB_DELIVERIES, row)

    # A delivery's settings, flat EQ and no notes until something is set.
    def delivery_settings(self, delivery: str) -> DeliverySettings:
        rows = {row.delivery: row for row in self._read(LAB_DELIVERY_SETTINGS, DeliverySettings)}
        return rows.get(delivery) or DeliverySettings(delivery=cast(Delivery, delivery))

    def delivery_eq(self, delivery: str) -> Eq:
        return self.delivery_settings(delivery).eq

    # Changes some of a delivery's settings, keeping the rest.
    def update_delivery_settings(self, delivery: str, **changes):
        self._save(LAB_DELIVERY_SETTINGS, self.delivery_settings(delivery).model_copy(update=changes))

    # A delivery's Turbo previews, newest first; a file spoken again is listed once, at its latest.
    def previews(self, delivery: str) -> list[DeliveryPreview]:
        rows = [row for row in self._read(LAB_PREVIEW_LOG, DeliveryPreview) if row.delivery == delivery]
        return sorted(reversed(rows), key=lambda row: row.made_at, reverse=True)

    def save_preview(self, row: DeliveryPreview):
        self._save(LAB_PREVIEW_LOG, row)

    # Sources whose imported recording is gone (with their segments), and delivery clips and previews whose wav is gone.
    def orphans(self) -> list[Orphan]:
        found = []
        for source in self.sources():
            original = f"{LAB_SOURCE_DIR}/{source.id}/{source.original}"
            if not self.path(original).is_file():
                found.append(Orphan(LAB_SOURCES, source.id, original))
                segments = f"{LAB_SOURCE_DIR}/{source.id}/{LAB_SEGMENTS}"
                found += [Orphan(segments, None, original)] if self.has(segments) else []
        found += [Orphan(LAB_DELIVERIES, clip.delivery, clip.file) for clip in self.delivery_clips().values()
                  if not self.path(clip.file).is_file()]
        found += [Orphan(LAB_PREVIEW_LOG, row.file, f"{LAB_PREVIEWS}/{row.file}") for row in self._read(LAB_PREVIEW_LOG, DeliveryPreview)
                  if not (self.path(LAB_PREVIEWS) / row.file).is_file()]
        return found

    def remove_preview(self, file: str):
        self._write(LAB_PREVIEW_LOG, [row for row in self._read(LAB_PREVIEW_LOG, DeliveryPreview) if row.file != file])
