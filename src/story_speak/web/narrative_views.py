from urllib.parse import quote

from story_speak.narrative.branches import branch_state
from story_speak.runtime.jobs import JobRunner
from story_speak.narrative.harness import scene_mix, story_context, text_out_of_date, written
from story_speak.core.schema import DELIVERIES, NARRATOR, ORIGINAL
from story_speak.core.store import Branch, StoryError
from story_speak.web.views import cast_of, chapter_ranges_of, on_story, speakers_of

LAB_PASSES = ("plan", "populate")
WAITING = {"plan": "queued to plan", "populate": "queued to write"}


# What each scene's queued and running Lab job is doing, by scene id, so every redraw shows it: planning, writing turn
# n of m, or queued for either. A job that plans and then writes shows its planning first.
def lab_progress(runner: JobRunner, name: str) -> dict[str, str]:
    progress: dict[str, str] = {}
    for job in runner.jobs:
        if not on_story(job, name) or job.status not in ("queued", "running"):
            continue
        for step in job.steps:
            if step.name not in LAB_PASSES or not step.targets or step.targets[0] in progress:
                continue
            if job.status == "running" and job.current == step.name:
                writing = f"writing turn {job.progress.n} of {job.progress.of}…" if job.progress else "writing…"
                progress[step.targets[0]] = "planning…" if step.name == "plan" else writing
            else:
                progress[step.targets[0]] = WAITING[step.name]
    return progress


# A branch's Lab stages as status chips above its tabs, each linking to its stage: whether the branch is out of date or
# its story so far needs summaries, its scenes, and whether its script still matches them.
def lab_chips(branch: Branch) -> list[dict]:
    base = f"/story/{quote(branch.name)}/lab"
    state = branch_state(branch)
    scenes = branch.scenes()
    done = sum(written(s) for s in scenes)
    text_stale = text_out_of_date(branch)
    lab_detail = (f"out of date: {len(state.reasons)} reason{'s' if len(state.reasons) != 1 else ''}" if state.reasons
                  else f"{len(state.unsummarized)} chapters need summaries" if state.unsummarized else "current")
    chips = [
        ("lab", "stale" if state.reasons else "attention" if state.unsummarized else "", lab_detail,
         "#out-of-date" if state.reasons else "#needs-summaries" if state.unsummarized else ""),
        ("scenes", "missing" if not scenes else "attention" if done < len(scenes) else "",
         f"{done}/{len(scenes)} written" if scenes else "none yet", "#scenes"),
        ("script", "missing" if not branch.has(ORIGINAL) else "stale" if text_stale else "",
         "not made yet" if not branch.has(ORIGINAL) else "older than the scenes" if text_stale else "in use", "#into-pipeline"),
    ]
    return [{"name": name, "state": chip_state, "detail": detail, "href": base + anchor}
            for name, chip_state, detail, anchor in chips]


# What the branch's Lab jobs are doing, for the line above the stages; "" when none is queued or running.
def lab_busy(runner: JobRunner, name: str) -> str:
    for job in runner.jobs:
        lab = [s for s in job.step_names if s in LAB_PASSES]
        if not on_story(job, name) or job.status not in ("queued", "running") or not lab:
            continue
        if job.status == "queued":
            return f"{'Planning' if lab[0] == 'plan' else 'Writing'} is queued behind another job."
        if job.current == "populate" and job.progress:
            return f"Writing turn {job.progress.n} of {job.progress.of}…"
        return "Planning turns…" if job.current == "plan" else f"Running {job.current}…"
    return ""


# Everything the Lab's stages show: Set up, the story so far and why the branch is out of date, the scenes with what
# each is waiting for, and the hand-off to the pipeline.
def lab_context(runner: JobRunner, branch: Branch) -> dict:
    state = branch_state(branch)
    cast = cast_of(branch.story)
    try:
        pace = story_context(branch).pace if cast and state.so_far else None
    except StoryError as e:
        branch.skip(e)
        pace = None
    scenes = branch.scenes()
    progress = lab_progress(runner, branch.name)
    names = cast.narrator.names if cast else []
    narrator_label = f"{NARRATOR} ({names[0]})" if names else NARRATOR
    return {
        "narrator_label": narrator_label, "narrator_names": ", ".join(names),
        "narrator_description": cast.narrator.description if cast else "",
        "speaker_labels": {NARRATOR: narrator_label, **{c: c for c in state.info.characters}},
        "info": state.info, "state": state, "parent_chapters": chapter_ranges_of(branch.parent),
        "characters": [c.name for c in cast.characters] if cast else [], "story_name": branch.story.name,
        "cast_in_branch": [c for c in cast.characters if c.name in state.info.characters] if cast else [],
        "narrator": NARRATOR, "cast_speakers": speakers_of(cast),
        "speakers": [NARRATOR, *state.info.characters], "deliveries": DELIVERIES, "mix": scene_mix(pace) if pace else None,
        "scenes": [{"n": n, "scene": s, "written": written(s), "progress": progress.get(s.id, "")} for n, s in enumerate(scenes, 1)],
        "can_start": not scenes or written(scenes[-1]),
        "all_written": bool(scenes) and all(written(s) for s in scenes),
        "has_text": branch.has(ORIGINAL), "text_stale": text_out_of_date(branch),
        "busy": lab_busy(runner, branch.name),
    }
