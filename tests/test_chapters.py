import pytest

from story_speak.text import chapter_finder
from story_speak.text.chapters import (
    add_suggested, chapter_ranges, edit_summary, merge_with_previous, start_chapter, suggest_chapters, use_suggestions,
)
from story_speak.core.schema import (
    ORIGINAL, AttributedParagraph, Cast, Chapter, ChapterSuggestion, ChapterSuggestions, Chapters, Character, CleanedParagraph, Narrator,
)
from story_speak.core.store import Story
from story_speak.cast.summarize import summarize_chapters


# Catches a sentence that happens to start with "Chapter" taken for a heading, a break mark starting the chapter
# itself instead of the paragraph after it, and a heading after a break making two chapters.
def test_suggest_starts_chapters_after_breaks_and_at_headings_only():
    paragraphs = [
        "Watson waited.",
        "***",
        "Chapter 2: Baker Street",
        "Irene called.",
        "Chapter one of my life ended when I first met Holmes, and nobody noticed.",
        "* * *",
        "The end.",
    ]

    chapters = suggest_chapters(paragraphs).chapters

    assert [(c.start, c.title) for c in chapters] == [(0, ""), (2, "Chapter 2: Baker Street"), (6, "")]


# Catches a chapter's segment paragraphs taken from the original numbers, which go wrong once clean splits a paragraph.
def test_ranges_follow_clean_splits_into_segment_numbers():
    chapters = Chapters(chapters=[Chapter(start=0), Chapter(start=2, title="After")])
    clean_of = {0: 0, 1: 0, 2: 1, 3: 2, 4: 3}

    first, second = chapter_ranges(chapters, paragraph_count=4, clean_of=clean_of)

    assert (list(first.originals), sorted(first.segments)) == ([0, 1], [0, 1, 2])
    assert (list(second.originals), sorted(second.segments), second.title) == ([2, 3], [3, 4], "After")
    assert first.title == "Chapter 1"


def test_chapters_must_start_at_zero_and_never_repeat_a_start():
    with pytest.raises(ValueError, match="start at paragraph 0"):
        Chapters(chapters=[Chapter(start=3)])
    chapters = start_chapter(Chapters(chapters=[Chapter(start=0)]), 4)
    with pytest.raises(ValueError, match="already starts"):
        start_chapter(chapters, 4)
    with pytest.raises(ValueError, match="no chapter before it"):
        merge_with_previous(chapters, 0)
    assert [c.start for c in merge_with_previous(chapters, 4).chapters] == [0]


class FakeModel:
    def __init__(self):
        self.prompts: list[str] = []

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        self.prompts.append(user)
        return {"beats": [f"beat {len(self.prompts)}", "  "], "blurb": "Holmes  visits. He knocks. Who knows? Then he leaves."}


def summarized_story(tmp_path) -> Story:
    story = Story(tmp_path)
    story.path(ORIGINAL).write_text("Who is it?\n\nJust me.\n\nLater.", encoding="utf-8")
    for n, text in enumerate(["Who is it?", "Just me.", "Later."]):
        story.save_cleaned(CleanedParagraph(paragraph=n, original=text, cleaned=[text]))
    story.write_cast(Cast(voice_library="", narrator=Narrator(), characters=[Character(name="Holmes")]))
    story.write_chapters(Chapters(chapters=[Chapter(start=0), Chapter(start=1), Chapter(start=2)]))
    for n, (kind, speaker, text) in enumerate([("dialogue", "Holmes", "Who is it?"), ("narration", "narrator", "Just me.")]):
        story.save_attributed(AttributedParagraph.model_validate({"paragraph": n, "spans": [
            {"id": f"p{n}s0", "kind": kind, "text": text, "source": text, "speaker": speaker, "delivery": "neutral",
             "tags": [], "action": "keep", "needs_review": False}]}))
    return story


# Catches a summary taking its cast from the model instead of the script, a chapter not yet attributed being summarized
# from half a script, the next chapter not seeing the beats before it, a summary staying current after its script
# changed, and no progress per chapter (the Chapters tab redraws on it as summaries land).
def test_summaries_come_from_the_script_and_go_out_of_date_with_it(tmp_path):
    story = summarized_story(tmp_path)
    model = FakeModel()

    ticks = []
    report = summarize_chapters(story, model, progress=lambda n, total: ticks.append((n, total)))
    first, second, third = story.chapters().chapters

    assert first.summary.cast == ["Holmes"] and first.summary.beats == ["beat 1"]
    assert first.summary.blurb == "Holmes visits. He knocks. Who knows?"
    assert 'Holmes: "Who is it?"' in model.prompts[0] and "- beat 1" in model.prompts[1]
    assert third.summary is None and "not every paragraph is attributed" in report[2]
    assert ticks == [(1, 3), (2, 3)]
    assert summarize_chapters(story, model) == [report[2]] and len(model.prompts) == 2
    row = story.attributed()[1]
    story.save_attributed(row.model_copy(update={"spans": [row.spans[0].model_copy(update={"text": "Only me."})]}))
    summarize_chapters(story, model)
    assert len(model.prompts) == 3 and story.chapters().chapters[1].summary.beats == ["beat 3"]


class SceneModel:
    def __init__(self, replies):
        self.replies, self.prompts = replies, []

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        self.prompts.append(user)
        return {"chapters": self.replies[len(self.prompts) - 1]}


# Catches windows that skip paragraphs, the same scene change found twice where windows overlap, a start the model
# put outside its window, and suggestions whose first chapter doesn't start at paragraph 0.
def test_found_chapters_join_overlapping_windows_into_one_list(monkeypatch):
    monkeypatch.setattr(chapter_finder, "WINDOW_CHARS", 80)
    rows = [CleanedParagraph(paragraph=n, original=f"p{n}", cleaned=[f"Paragraph {n} of the story."]) for n in range(10)]
    spans = chapter_finder.windows(rows)
    model = SceneModel([
        [{"start": 1, "title": "Arrival", "reason": "opening"}],
        [{"start": 4, "title": "Baker  Street", "reason": "next day"}, {"start": 99, "title": "Nowhere", "reason": "x"}],
        [{"start": 5, "title": "Baker Street again", "reason": "same change"}],
        [{"start": 8, "title": "Home", "reason": "evening"}],
    ] + [[]] * 10)

    found = chapter_finder.find_chapters(model, rows, None, {1: ["Holmes"]}).suggestions

    assert sorted({r.paragraph for w in spans for r in w.paragraphs}) == list(range(10))
    assert all(a.last >= b.first for a, b in zip(spans, spans[1:]))
    assert [(s.start, s.title) for s in found] == [(0, "Opening"), (1, "Arrival"), (4, "Baker Street"), (8, "Home")]
    assert "[1] (speaking: Holmes)" in model.prompts[0] and "opens the story" in model.prompts[0]
    assert "“Baker Street”" in model.prompts[2]


def test_adding_a_suggestion_keeps_a_title_you_gave_and_using_them_all_starts_at_zero():
    mine = Chapters(chapters=[Chapter(start=0), Chapter(start=4, title="Mine")])
    suggestion = ChapterSuggestion(start=0, title="Arrival", reason="opening")

    assert add_suggested(mine, suggestion).chapters[0].title == "Arrival"
    with pytest.raises(ValueError, match="already starts"):
        add_suggested(mine, ChapterSuggestion(start=4, title="Theirs", reason="x"))
    used = use_suggestions(ChapterSuggestions(suggestions=[ChapterSuggestion(start=6, title="Late", reason="x")]))
    assert [(c.start, c.title) for c in used.chapters] == [(0, ""), (6, "Late")]


# Catches a hand edit marking the summary outdated (so "Summarize what's out of date" overwrites it), the next chapter
# not being summarized from the corrected beats, and blank lines kept as beats.
def test_an_edited_summary_stays_current_and_feeds_the_next_chapter(tmp_path):
    story = summarized_story(tmp_path)
    model = FakeModel()
    summarize_chapters(story, model, {1})

    story.write_chapters(edit_summary(story.chapters(), 0, " Holmes  answers. ", "Holmes answers the door.\n\n  They are strangers.  \n"))
    first = story.chapters().chapters[0].summary

    assert (first.blurb, first.beats, first.edited) == ("Holmes answers.", ["Holmes answers the door.", "They are strangers."], True)
    summarize_chapters(story, model)
    assert len(model.prompts) == 2 and "- They are strangers." in model.prompts[1]
    with pytest.raises(ValueError, match="at least one beat"):
        edit_summary(story.chapters(), 0, "Fine.", " \n ")
    with pytest.raises(ValueError, match="Summarize it first"):
        edit_summary(story.chapters(), 2, "Fine.", "A beat.")
