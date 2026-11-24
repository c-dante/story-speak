import re
from dataclasses import dataclass
from functools import cached_property

from story_speak.text.chapters import ChapterRange, Tally, summary_is_current, tally
from story_speak.core.schema import BRANCHES, AttributedParagraph, BranchInfo, BranchPoint, ChapterSummary, SegmentedParagraph
from story_speak.core.store import Branch, Story, new_branch, slug
from story_speak.web.views import cast_of, chapter_ranges_of


# One chapter of the story so far: a chapter of the story or of a branch along the ancestry, with its script and prose.
@dataclass(eq=False)
class SoFarChapter:
    owner: Story
    range: ChapterRange
    number: int

    @cached_property
    def script(self) -> list[AttributedParagraph]:
        return [r for r in self.owner.attributed() if r.paragraph in self.range.segments]

    @cached_property
    def prose(self) -> list[SegmentedParagraph]:
        return [r for r in self.owner.segments() if r.paragraph in self.range.segments]

    @property
    def summary(self) -> ChapterSummary | None:
        return self.range.chapter.summary

    @cached_property
    def tally(self) -> Tally:
        return tally(self.prose)

    @property
    def current(self) -> bool:
        return summary_is_current(self.summary, self.script)

    @property
    def label(self) -> str:
        return f"chapter {self.number} ({self.range.title})" if self.range.chapter.title else f"chapter {self.number}"



# Every chapter from the story's start to the end of the chapter the branch follows: the parent's story so far when it is
# a branch, then the parent's chapters up to the branch point.
def story_so_far(branch: Branch) -> list[SoFarChapter]:
    parent = branch.parent
    earlier = story_so_far(parent) if isinstance(parent, Branch) else []
    end = branch.info().after.chapter_end
    mine = [r for r in chapter_ranges_of(parent) if r.end <= end]
    return earlier + [SoFarChapter(parent, r, len(earlier) + n) for n, r in enumerate(mine, 1)]


# A branch's standing against its parent: the story so far, the parent chapter it follows (None once none ends at its
# branch point), why it is out of date, and the chapters still needing a current summary.
@dataclass
class BranchState:
    info: BranchInfo
    so_far: list[SoFarChapter]
    follows: ChapterRange | None
    reasons: list[str]
    unsummarized: list[SoFarChapter]

    @property
    def out_of_date(self) -> bool:
        return bool(self.reasons)


def branch_state(branch: Branch) -> BranchState:
    info = branch.info()
    so_far = story_so_far(branch)
    end = info.after.chapter_end
    follows = next((r for r in chapter_ranges_of(branch.parent) if r.end == end), None)
    reasons = [] if follows else [f"the chapter it branched after no longer ends at ¶ {end - 1}"]
    cast = cast_of(branch.story)
    known = {c.name for c in cast.characters} if cast else set()
    reasons += [f"{name} is no longer in the cast" for name in info.characters if name not in known]
    parent = branch.parent
    if isinstance(parent, Branch) and branch_state(parent).out_of_date:
        reasons.append(f"the branch it follows, “{parent.info().title}”, is out of date")
    return BranchState(info, so_far, follows, reasons, [c for c in so_far if not c.current])


# Starts a branch after one of the parent's chapters, in a folder named for its title under the parent's branches/.
def create_branch(parent: Story, title: str, after: ChapterRange) -> Branch:
    title = " ".join(title.split())
    if not re.search(r"[A-Za-z0-9]", title):
        raise ValueError("Give the branch a title with at least one letter or digit.")
    folder = parent.path(BRANCHES) / slug(title)
    if folder.exists():
        raise ValueError(f"{parent.name} already has a branch called {slug(title)}. Pick another title.")
    return new_branch(folder, BranchInfo(title=title, after=BranchPoint(chapter_start=after.start, chapter_end=after.end)))


# Changes what the Set up stage holds; characters must be in the story's cast and follows (a chapter start) one of the
# parent's chapters.
def set_up(branch: Branch, title: str, premise: str, characters: list[str], follows: int | None) -> BranchInfo:
    info = branch.info()
    cast = cast_of(branch.story)
    known = {c.name for c in cast.characters} if cast else set()
    unknown = [name for name in characters if name not in known]
    if unknown:
        raise ValueError(f"{', '.join(unknown)} isn't in {branch.story.name}'s cast. Add them on its Cast tab first.")
    after = info.after
    if follows is not None:
        chapter = next((r for r in chapter_ranges_of(branch.parent) if r.start == follows), None)
        if chapter is None:
            raise ValueError(f"No chapter of {branch.parent.name} starts at ¶ {follows}. Pick one from the list.")
        after = BranchPoint(chapter_start=chapter.start, chapter_end=chapter.end)
    title = " ".join(title.split()) or info.title
    updated = info.model_copy(update={"title": title, "premise": premise.strip(), "characters": characters, "after": after})
    branch.write_info(updated)
    return updated


# The branches of a story whose branch point is the end of this chapter.
def branches_after(story: Story, chapter: ChapterRange) -> list[Branch]:
    return [b for b in story.branches() if b.info().after.chapter_end == chapter.end]
