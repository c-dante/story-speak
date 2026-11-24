import shutil
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from story_speak.core.record_db import LEGACY_DIR
from story_speak.core.schema import AUDIO, BRANCHES, HEARD, ORIGINAL, PARTS, STORY_AUDIO
from story_speak.core.store import Story
from story_speak.web.views import cast_of, chunks_of, story_chunk_states

LOGS = "logs"
PREVIEWS = "previews"


# A story folder's files as the breakdown sees them, with the takes its chunks play worked out once.
class Folder:
    def __init__(self, story: Story):
        self.story = story

    @cached_property
    def takes(self) -> list[Path]:
        folder = self.story.path(AUDIO)
        return sorted(folder.glob("*.wav")) if folder.is_dir() else []

    # Takes no chunk plays. Empty while the chunks can't say which they play (no plan or cast yet, or a script changed
    # since chunking, whose new chunks may reuse a take the old plan doesn't).
    @cached_property
    def unused_takes(self) -> list[Path]:
        chunks, cast = chunks_of(self.story), cast_of(self.story)
        if not chunks or not cast or self.story.unchunked():
            return []
        played = {path for _, path in story_chunk_states(self.story, chunks, cast) if path}
        return [take for take in self.takes if take not in played]


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    about: str
    files: Callable[[Folder], list[Path]]
    clear: Callable[[Folder], None] | None = None


@dataclass(frozen=True)
class Usage:
    key: str
    label: str
    about: str
    count: int
    bytes: int
    clearable: bool


def _under(folder: Path) -> list[Path]:
    return [p for p in folder.rglob("*") if p.is_file()] if folder.is_dir() else []


def _folder(key: str, label: str, about: str, name: str, clearable: bool = True) -> Category:
    remove = lambda f: shutil.rmtree(f.story.path(name), ignore_errors=True)
    return Category(key, label, about, lambda f: _under(f.story.path(name)), remove if clearable else None)


def _file(key: str, label: str, about: str, name: str) -> Category:
    return Category(key, label, about, lambda f: [p] if (p := f.story.path(name)).is_file() else [],
                    lambda f: f.story.path(name).unlink(missing_ok=True))


def _records(f: Folder) -> list[Path]:
    return [p for p in [f.story.path(ORIGINAL), *f.story.root.glob(f"{f.story.DB}*")] if p.is_file()]


def _remove_unused_takes(f: Folder):
    for take in f.unused_takes:
        take.unlink(missing_ok=True)
        f.story.remove_render_record(take)


CATEGORIES = [
    Category("records", "Text and records", "The story's text and its database: cleaned text, script, cast, chunks and reviews.",
             _records),
    Category("takes", "Takes", "Rendered audio the chunks play now. Making them again takes Chatterbox.",
             lambda f: [t for t in f.takes if t not in f.unused_takes]),
    Category("unused-takes", "Unused takes", "Rendered audio no chunk plays any more: older takes of lines rechunked or "
             "rendered again. A full render removes them too. Counted once the story is chunked and up to date.",
             lambda f: f.unused_takes, _remove_unused_takes),
    _folder("heard", "Heard audio", "Takes denoised and through their voice effects as the story plays them, made again when a chunk plays "
            "or the story is stitched.", HEARD),
    _folder("previews", "Line previews", "Lines spoken from the Cast tab, spoken again when you ask for them.", PREVIEWS),
    _file("story-mp3", "story.mp3", "The whole story stitched; a render run stitches it again, with no model once every "
          "chunk has its audio.", STORY_AUDIO),
    _folder("parts", "Stitched parts", "Chunk ranges stitched on the Output tab; stitch them again there.", PARTS),
    _folder("logs", "Job logs", "What each pass run on this story printed.", LOGS),
    _folder("pre-sqlite", "Files from before the database", "The record files this story had before it moved to its "
            "database, kept as they were when it was taken in.", LEGACY_DIR),
    _folder("branches", "Branches", "Each branch's own folder; clear a branch's files from its own Storage tab.",
            BRANCHES, clearable=False),
]
CATEGORY_BY_KEY = {c.key: c for c in CATEGORIES}


# What a story folder holds by category, with anything no category claims counted as Other, so the sizes add up.
def usage(story: Story) -> list[Usage]:
    folder, claimed, rows = Folder(story), set(), []
    for category in CATEGORIES:
        files = [p for p in category.files(folder) if p not in claimed]
        claimed.update(files)
        rows.append(_usage(category, files))
    other = [p for p in _under(story.root) if p not in claimed]
    rows.append(_usage(Category("other", "Other", "Anything else in the story's folder.", lambda _: other), other))
    return rows


def _usage(category: Category, files: list[Path]) -> Usage:
    return Usage(category.key, category.label, category.about, len(files), sum(p.stat().st_size for p in files),
                 category.clear is not None)


# Removes one clearable category's files and says what went.
def clear(story: Story, key: str) -> str:
    category = CATEGORY_BY_KEY.get(key)
    if not category or not category.clear:
        clearable = ", ".join(c.key for c in CATEGORIES if c.clear)
        raise ValueError(f"“{key}” can't be cleared here. Clear one of: {clearable}.")
    folder = Folder(story)
    before = _usage(category, category.files(folder))
    category.clear(folder)
    return f"Cleared {category.label.lower()}: {before.count} files, {format_bytes(before.bytes)}."


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.2f} GB"
