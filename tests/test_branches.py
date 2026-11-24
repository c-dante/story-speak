from types import SimpleNamespace

import pytest
from story_speak.narrative.branches import branch_state, create_branch, set_up
from story_speak.web import narrative_views
from story_speak.text.chapters import tally
from story_speak.runtime.jobs import Job, Progress, Step
from story_speak.narrative.harness import prose_paragraphs, prose_problems
from story_speak.core.schema import (
    BRANCH, ORIGINAL, AttributedParagraph, BranchInfo, Cast, Chapter, Chapters, Character, CleanedParagraph, Narrator,
    SegmentedParagraph,
)
from story_speak.text.segment import split_spans
from story_speak.core.store import Branch, Story, StoryError, story_named
from story_speak.cast.summarize import summarize_chapters
from story_speak.web.views import chapter_ranges_of, story_picker

PARAGRAPHS = ["Holmes knocked at the door.", '"Who is it?" Watson asked.', "The door was locked.",
              '"Locked," Holmes said. "Locked from the inside."']


class Summarizer:
    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        return {"beats": ["Holmes arrives."], "blurb": "Holmes at the door."}


def make_story(work, name="bohemia") -> Story:
    story = Story(work / name)
    story.work.mkdir(parents=True)
    story.path(ORIGINAL).write_text("\n\n".join(PARAGRAPHS), encoding="utf-8")
    story.write_cleaned([CleanedParagraph(paragraph=n, original=p, cleaned=[p]) for n, p in enumerate(PARAGRAPHS)])
    story.write_cleaned_text()
    rows = [SegmentedParagraph(paragraph=n, text=p, spans=split_spans(p, n)) for n, p in enumerate(PARAGRAPHS)]
    story.write_segments(rows)
    story.write_cast(Cast(voice_library="../../voices", narrator=Narrator(), characters=[Character(name="Holmes"), Character(name="Watson")]))
    for row in rows:
        speaker = {1: "Watson", 3: "Holmes"}
        story.save_attributed(AttributedParagraph.model_validate({"paragraph": row.paragraph, "spans": [
            {"id": s.id, "kind": s.kind, "source": s.text, "text": s.text, "delivery": "neutral", "action": "keep", "needs_review": False,
             "speaker": speaker[row.paragraph] if s.kind == "dialogue" else "narrator"} for s in row.spans]}))
    story.write_chapters(Chapters(chapters=[Chapter(start=0, title="Baker Street"), Chapter(start=2, title="The Locked Room")]))
    summarize_chapters(story, Summarizer())
    return story


def first_chapter(story: Story):
    return chapter_ranges_of(story)[0]


# Catches a branch name that doesn't map back to its folder, a path escaping work/ through a name, a branch's cast
# that keeps the story's relative voice library (pointing nowhere from the branch folder) or misses a later cast edit,
# a cast edit made on a branch instead of its story, and branches missing from the story picker.
def test_branch_names_map_to_folders_and_share_the_storys_cast(tmp_path):
    work = tmp_path / "work"
    story = make_story(work)
    branch = create_branch(story, "The Second Stain", first_chapter(story))
    deeper = create_branch(branch, "After the Wedding", first_chapter(story))

    assert (branch.name, deeper.name) == ("bohemia~the-second-stain", "bohemia~the-second-stain~after-the-wedding")
    assert story_named(work, deeper.name).work == work / "bohemia/branches/the-second-stain/branches/after-the-wedding"
    assert isinstance(story_named(work, "bohemia"), Story) and not isinstance(story_named(work, "bohemia"), Branch)
    for bad in ["bohemia~..", "bohemia~nope", "../bohemia", "nope"]:
        with pytest.raises(StoryError):
            story_named(work, bad)

    copied = story_named(work, deeper.name).cast()
    assert (deeper.work / copied.voice_library).resolve() == (tmp_path / "voices").resolve()
    story.write_cast(story.cast().model_copy(update={"characters": [Character(name="Holmes")]}))
    assert [c.name for c in story_named(work, deeper.name).cast().characters] == ["Holmes"]
    with pytest.raises(ValueError, match="bohemia's Cast tab"):
        branch.write_cast(story.cast())

    assert [name for name, _ in story_picker(work)] == ["bohemia", branch.name, deeper.name]


# Catches the story so far taken from the wrong chapters along the ancestry, each way the parent can break a branch
# going unreported (a character gone from the cast, the chapter it follows split, a parent branch that is itself out of
# date), and a branch from the beats Lab no longer opening over what its beats were made from.
def test_story_so_far_follows_the_ancestry_and_names_what_broke(tmp_path):
    story = make_story(tmp_path / "work")
    branch = create_branch(story, "Window", first_chapter(story))
    set_up(branch, "Window", "Holmes picks the lock.", ["Holmes"], None)

    state = branch_state(branch)
    assert [(c.owner.name, c.range.start) for c in state.so_far] == [("bohemia", 0)]
    assert not state.out_of_date and not state.unsummarized

    story.write_cast(story.cast().model_copy(update={"characters": [Character(name="Watson")]}))
    assert branch_state(branch).reasons == ["Holmes is no longer in the cast"]

    deeper = create_branch(branch, "Deeper", first_chapter(story))
    assert any("“Window”, is out of date" in r for r in branch_state(deeper).reasons)

    story.write_chapters(Chapters(chapters=[Chapter(start=0), Chapter(start=3)]))
    state = branch_state(branch)
    assert state.follows is None and "no longer ends at ¶ 1" in state.reasons[0]
    set_up(branch, "Window", "Holmes picks the lock.", [], 0)
    assert branch_state(branch).reasons == []

    old = branch.info().model_dump() | {"made_from": {"story_so_far": "abc", "chapters": []}}
    assert BranchInfo.model_validate(old) == branch.info() and branch.has(BRANCH)


# Catches the Lab showing the wrong turn as being written (progress counts from 1), a plan-and-write job shown as
# writing before it has planned, and another branch's jobs shown on this one.
def test_lab_jobs_show_what_each_scene_is_waiting_for(tmp_path):
    runner = SimpleNamespace(jobs=[
        Job(1, "story", "bohemia~window", tmp_path, [Step("populate", "writer", lambda: None, ("s1",))], status="running",
            current="populate", progress=Progress("Writing turn", 2, 3)),
        Job(2, "story", "bohemia~window", tmp_path, [Step("plan", "llama", lambda: None, ("s2",)), Step("populate", "writer", lambda: None, ("s2",))]),
        Job(3, "story", "bohemia~other", tmp_path, [Step("plan", "llama", lambda: None, ("s9",))]),
    ])

    assert narrative_views.lab_progress(runner, "bohemia~window") == {"s1": "writing turn 2 of 3…", "s2": "queued to plan"}


# Catches the writer's single-quoted or curly dialogue kept as it came: segment splits spans only at straight double
# quotes, so those lines would be voiced as narration, and the check would say there's no dialogue. Apostrophes stay.
def test_written_dialogue_is_put_in_straight_double_quotes():
    paragraphs = prose_paragraphs("'Watson, the game is afoot,' the detective said.\n\n“Ours?” I asked, holding Holmes's coat.")

    assert paragraphs == ['"Watson, the game is afoot," the detective said.', '"Ours?" I asked, holding Holmes\'s coat.']
    assert [s.kind for s in split_spans(paragraphs[0], 0)] == ["dialogue", "narration"]
    assert prose_problems(paragraphs) == []


# Catches dialogue lines (a paragraph each, as segment makes them) counted as narration, and spoken words taken from
# whole paragraphs instead of the quoted spans.
def test_a_chapter_tallies_narration_and_dialogue_apart(tmp_path):
    story = make_story(tmp_path / "work")

    counted = tally(story.segments())

    assert (counted.narration, counted.dialogue, counted.narration_words, counted.spoken_words) == (2, 2, 9, 8)
    assert counted.per_beat(2) == (1.0, 1.0)
