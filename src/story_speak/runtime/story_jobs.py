import sys
from collections.abc import Callable
from pathlib import Path

from story_speak.core.util import parse_numbers
from story_speak.runtime.jobs import Job, JobRunner, Step
from story_speak.core.schema import CHUNKS, ORIGINAL, PASS_BY_NAME
from story_speak.core.store import Story, story_at

PIPELINE = [sys.executable, "-m", "story_speak.pipeline"]
SERVER_RUN = ["--ask-timeout", "0", "--services", "external"]


def _fresh(options: dict) -> list[str]:
    return ["--fresh"] if options.get("fresh") else []


def _only(options: dict) -> list[str]:
    return ["--only", options["only"]] if options.get("only") else []


def _render_options(options: dict) -> list[str]:
    limit = ["--limit", str(options["limit"])] if options.get("limit") else []
    retry = ["--retry"] if options.get("retry") else []
    return [*SERVER_RUN, "--continuity", options.get("continuity", "rolling"), *limit, *_only(options), *retry]


PASS_ARGUMENTS: dict[str, Callable[[Path, dict], list[str]]] = {
    "clean": lambda work, o: [str(o["story"]), str(work), *SERVER_RUN, *_fresh(o), *_only(o),
                              *(["--from-cleaned"] if o.get("from_cleaned") else [])],
    "segment": lambda work, o: [str(work)],
    "cast": lambda work, o: [str(work), *SERVER_RUN, *_fresh(o), *(["--cast-style", o["cast_style"]] if o.get("cast_style") else [])],
    "carry": lambda work, o: [str(work)],
    "attribute": lambda work, o: [str(work), *SERVER_RUN, *_fresh(o), *_only(o)],
    "chunk": lambda work, o: [str(work), *_fresh(o), *_only(o)],
    "render": lambda work, o: [str(work), *_render_options(o)],
    "chapters": lambda work, o: [str(work), "--services", "external"],
    "summarize": lambda work, o: [str(work), "--services", "external", *(["--only", o["only"]] if o.get("only") else [])],
    "describe": lambda work, o: [str(work), "--services", "external", "--speaker", o["speaker"]],
    "plan": lambda work, o: [str(work), "--services", "external", "--scene", o["scene"],
                             *(["--from", o["start"]] if o.get("start") else [])],
    "populate": lambda work, o: [str(work), "--services", "external", "--scene", o["scene"], *_only(o),
                                 *(["--extend"] if o.get("extend") else [])],
}


def job_command(pass_name: str, work: Path, options: dict) -> list[str]:
    return [*PIPELINE, pass_name, *PASS_ARGUMENTS[pass_name](work, options)]


# One pass as a job step; with stale_only it's checked just before it runs, and skipped when up to date or when its stale
# policy keeps its output.
def pass_step(story: Story, pass_name: str, options: dict, stale_only: bool,
              command: Callable[[str, Path, dict], list[str]] = job_command) -> Step:
    def prepare() -> list[str] | None:
        action = story_at(story.work).next_action(pass_name) if stale_only else "run"
        if action in ("skip", "keep"):
            return None
        return command(pass_name, story.work, options)

    targets = {"clean": clean_targets, "chunk": chunk_targets, "render": render_targets, "plan": scene_targets,
               "populate": scene_targets, "describe": lambda s, o: (o["speaker"],)}.get(pass_name, lambda s, o: ())(story, options)
    needs = render_needs_chatterbox if pass_name == "render" else None
    return Step(pass_name, PASS_BY_NAME[pass_name].service, prepare, targets, needs)


# Whether a render job command (python -m story_speak.pipeline, then the pass's arguments) has chunks to generate; one
# with every chunk rendered only stitches, so it runs without Chatterbox.
def render_needs_chatterbox(command: list[str]) -> bool:
    from story_speak.pipeline import render_needs_chatterbox as needs

    return needs(command[len(PIPELINE):])


# The paragraphs a chunk step will redo, as targets: the ones named, every one when starting over, else those whose
# script changed since chunking.
def chunk_targets(story: Story, options: dict) -> tuple[str, ...]:
    numbers = [row.paragraph for row in story.attributed()]
    if options.get("only") and numbers:
        picked = parse_numbers(options["only"], min(numbers), max(numbers), "paragraph")
    else:
        picked = set(numbers) if options.get("fresh") else set(story.unchunked())
    return tuple(str(p) for p in sorted(picked))


# The chunk numbers a render step was named to render; a full render names none, its chunks only show once it reaches them.
def render_targets(story: Story, options: dict) -> tuple[str, ...]:
    if not options.get("only") or not story.has(CHUNKS):
        return ()
    total = len(story.chunk_plan().chunks)
    return tuple(str(n) for n in sorted(parse_numbers(options["only"], 1, total, "chunk")))


# The chunk numbers this story's queued and running render steps were named to render, with the job for each.
def rendering(runner: JobRunner, story: str) -> dict[int, Job]:
    return {int(target): job for job in runner.jobs if job.scope == "story" and job.subject == story
            and job.status in ("queued", "running") for step in job.steps if step.name == "render" for target in step.targets}


# The scene a plan or populate step works on.
def scene_targets(story: Story, options: dict) -> tuple[str, ...]:
    return (options["scene"],)


# What this story's queued and running steps of one pass were named to work on.
def queued_targets(runner: JobRunner, story: str, pass_name: str) -> set[str]:
    return {target for job in runner.jobs if job.scope == "story" and job.subject == story
            and job.status in ("queued", "running") for step in job.steps if step.name == pass_name for target in step.targets}


# The paragraphs this story's queued and running chunk steps will redo.
def chunking(runner: JobRunner, story: str) -> set[int]:
    return {int(target) for target in queued_targets(runner, story, "chunk")}


# The paragraphs (Clean numbers) this story's queued and running clean steps were named to clean again.
def cleaning(runner: JobRunner, story: str) -> set[int]:
    return {int(target) for target in queued_targets(runner, story, "clean")}


# The paragraphs a clean step was named to clean again; a whole-story clean names none.
def clean_targets(story: Story, options: dict) -> tuple[str, ...]:
    if not options.get("only"):
        return ()
    last = max((row.paragraph for row in story.cleaned()), default=0)
    return tuple(str(p) for p in sorted(parse_numbers(options["only"], 0, last, "paragraph")))


# Queues passes on a story, each logged under the story's logs/ folder.
def submit_passes(runner: JobRunner, story: Story, passes: list[str], options: dict, stale_only: bool = False,
                  command: Callable[[str, Path, dict], list[str]] = job_command) -> Job:
    unknown = [p for p in passes if p not in PASS_BY_NAME]
    if unknown:
        raise ValueError(f"No pass named {', '.join(unknown)}. Use {', '.join(PASS_BY_NAME)}.")
    options = {"story": story.path(ORIGINAL), **options}
    steps = [pass_step(story, pass_name, options, stale_only, command) for pass_name in passes]
    return runner.submit("story", story.name, story.path("logs"), steps)
