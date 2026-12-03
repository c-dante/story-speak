from argparse import Namespace

from story_speak import pipeline
import pytest
from story_speak.text.cleanup import TONE_EXCLAMATIONS_RULE
from story_speak.core.schema import Answer, Cast, CleanOptions, Narrator, SegmentedParagraph, Span
from story_speak.core.store import Story
from story_speak.cast.reviews import edit_cleaned


class FakeCleaner:
    def __init__(self):
        self.cleaned = []
        self.systems = []
        self.cut = False

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        paragraph = user.split("Current paragraph:\n", 1)[1].split("\n\nYour last rewrite", 1)[0]
        self.cleaned.append(paragraph)
        self.systems.append(system)
        cleaned = paragraph.replace("teh", "the")
        return {"paragraphs": [" ".join(cleaned.split()[:2]) if self.cut else cleaned]}


def clean(story_file, work, only=None, from_cleaned=False):
    pipeline.run_clean(Namespace(story=story_file, work=work, fresh=False, ask_timeout=0, llm_url="", model="m",
                                 only=only, from_cleaned=from_cleaned))


# Catches Clean again redoing other paragraphs or skipping a finished one, a re-clean of your edit starting from the
# story's text instead, or one that fails its checks throwing your edit away for the original.
def test_one_paragraph_cleans_again_from_the_original_or_from_its_edited_text(tmp_path, monkeypatch):
    cleaner = FakeCleaner()
    monkeypatch.setattr(pipeline, "client_from", lambda args: cleaner)
    story_file, work = tmp_path / "story.txt", tmp_path / "work"
    story_file.write_text("teh cat sat.\n\nteh dog ran.\n")
    clean(story_file, work)
    story = Story(work)

    clean(story_file, work, only="1")
    story.save_cleaned(story.cleaned()[1].model_copy(update={"cleaned": ["teh dog ran far away from teh yard."]}))
    clean(story_file, work, only="1", from_cleaned=True)
    after_reclean = story.cleaned()[1]
    story.save_cleaned(after_reclean.model_copy(update={"cleaned": ["teh dog ran far away from teh big yard."]}))
    cleaner.cut = True
    clean(story_file, work, only="1", from_cleaned=True)

    assert cleaner.cleaned[2:] == ["teh dog ran.", "teh dog ran far away from teh yard."] + ["teh dog ran far away from teh big yard."] * 2
    assert (after_reclean.original, after_reclean.cleaned) == ("teh dog ran.", ["the dog ran far away from the yard."])
    assert story.cleaned()[1].cleaned == ["teh dog ran far away from teh big yard."] and story.open_questions() == []
    assert story.cleaned()[0].cleaned == ["the cat sat."]


# Catches a flagged rewrite being thrown away when the run keeps the original, which left the card comparing the
# original with itself and Accept accepting the original.
def test_a_flagged_rewrite_waits_beside_the_original_until_accepted(tmp_path, monkeypatch):
    cleaner = FakeCleaner()
    cleaner.cut = True
    monkeypatch.setattr(pipeline, "client_from", lambda args: cleaner)
    story_file, work = tmp_path / "story.txt", tmp_path / "work"
    story_file.write_text("teh cat sat on the mat in teh hall.\n")
    clean(story_file, work)
    story = Story(work)
    flagged = story.cleaned()[0]

    edit_cleaned(story, 0, Answer(choice="a"))

    assert (flagged.cleaned, flagged.rewrite) == (["teh cat sat on the mat in teh hall."], ["the cat"]) and flagged.problems
    assert (story.cleaned()[0].cleaned, story.cleaned()[0].rewrite, story.cleaned()[0].problems) == (["the cat"], [], [])


# Catches a resume that re-cleans everything, or one that leaves cleaned.txt and segments out of step with an edit.
def test_editing_the_story_recleans_only_changed_paragraphs(tmp_path, monkeypatch):
    cleaner = FakeCleaner()
    monkeypatch.setattr(pipeline, "client_from", lambda args: cleaner)
    story_file, work = tmp_path / "story.txt", tmp_path / "work"

    story_file.write_text("teh cat sat.\n\nteh dog ran.\n")
    clean(story_file, work)
    story_file.write_text("teh cat sat.\n\nteh dog ran far.\n")
    clean(story_file, work)
    pipeline.run_segment(Namespace(work=work))

    story = Story(work)
    assert cleaner.cleaned == ["teh cat sat.", "teh dog ran.", "teh dog ran far."]
    assert story.cleaned_text() == "the cat sat.\n\nthe dog ran far.\n"
    assert [s.text for row in story.segments() for s in row.spans] == ["the cat sat.", "the dog ran far."]
    assert story.status("segment") == "current"


# Catches turning on toned-down exclamations leaving already cleaned paragraphs as they were, or the clean pass not
# showing as out of date until it runs again.
def test_toning_down_exclamations_recleans_every_paragraph_with_the_rule(tmp_path, monkeypatch):
    cleaner = FakeCleaner()
    monkeypatch.setattr(pipeline, "client_from", lambda args: cleaner)
    story_file, work = tmp_path / "story.txt", tmp_path / "work"
    story_file.write_text("teh cat sat!\n\nteh dog ran!\n")
    clean(story_file, work)
    story = Story(work)

    story.write_clean_options(CleanOptions(tone_exclamations=True))
    before = story.status("clean")
    clean(story_file, work)
    clean(story_file, work)

    assert before == "incomplete" and story.status("clean") == "current"
    assert cleaner.cleaned == ["teh cat sat!", "teh dog ran!"] * 2
    assert [TONE_EXCLAMATIONS_RULE in system for system in cleaner.systems] == [False, False, True, True]
    assert all(row.exclamations_toned for row in story.cleaned())


def attribute(work, only=None):
    pipeline.run_attribute(Namespace(work=work, fresh=False, only=only, ask_timeout=0, llm_url="", model="m", services="external"))


# Catches re-attributing one paragraph redoing the whole script, or quietly accepting a paragraph that doesn't exist.
def test_attribute_redoes_only_the_paragraphs_asked_for(tmp_path, monkeypatch):
    saved = []
    save = Story.save_attributed
    monkeypatch.setattr(Story, "save_attributed", lambda self, row: saved.append(row.paragraph) or save(self, row))
    story = Story(tmp_path)
    story.write_segments([
        SegmentedParagraph(paragraph=i, text=f"Line {i}.", spans=[Span(id=f"p{i}s0", kind="narration", text=f"Line {i}.")])
        for i in range(3)
    ])
    story.write_cast(Cast(voice_library="", narrator=Narrator()))

    attribute(tmp_path)
    attribute(tmp_path)
    attribute(tmp_path, only="1-2")

    assert saved == [0, 1, 2, 1, 2]
    with pytest.raises(SystemExit, match="Paragraph 7 is outside 0-2"):
        attribute(tmp_path, only="7")
