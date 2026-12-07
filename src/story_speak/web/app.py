import argparse
import os
import time
from dataclasses import replace
from html import escape
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import quote, urlencode

from story_speak.web import db_views, effects_views
from story_speak.lab import views as lab_views
from story_speak.web import narrative_views
from story_speak.web import storage
import uvicorn
from story_speak.web import views
from story_speak.web.api import router
from story_speak.audio.processing import MAX_PAUSE_SECONDS
from story_speak.narrative.branches import branch_state, create_branch, set_up
from story_speak.narrative.harness import edit_turn, scene_at, start_scene, use_as_script, writer_prompt
from story_speak.text.chapters import (
    ChapterRange, add_suggested, edit_summary, merge_with_previous, rename_chapter, start_chapter, suggest_chapters,
    use_suggestions,
)
from story_speak.cast.cast_edits import (
    add_character, copy_cast, fold_into_narrator, merge_into, parse_sampling, remove_character, rename_character, set_color,
    update_speaker,
)
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from story_speak.core.util import format_numbers, parse_numbers
from story_speak.audio.render import (
    accept_take, add_sound_alike, dismiss_mismatches, recheck_takes, format_chunk_numbers, format_sound_alikes, format_word_pairs, parse_chunk_numbers,
    parse_sound_alikes, parse_word_pairs, trim_chunk_pauses,
)
from story_speak.audio.effects import (
    TRANSFORMS, delete_effect, effect_named, effects_path, load_library, save_effect, save_library,
)
from story_speak.audio.voice_changes import (
    remove_line_overlay, remove_voice_change, rename_voice_changes, set_line_overlay, set_voice_change,
)
from story_speak.core.profiler import SLOW_REQUEST_SECONDS, slug as profiler_slug
from story_speak.cast.reviews import REVIEWS, StoryFiles, answer_question, edit_cleaned, settle_questions
from story_speak.core.schema import (
    BRANCH_SEP, CAST, CHAPTER_SUGGESTIONS, DELIVERIES, EQ_PRESET_NOTES, EVENT_TAGS, NARRATOR, ORIGINAL, PASSES, STORY_AUDIO, UNKNOWN, Answer, AttributedParagraph, Cast, Chapters, CleanOptions, Eq, Narrator,
    GLIDES, MAX_STRENGTH, NO_EFFECT, Pronunciations, SegmentEdit, SegmentedParagraph, SpanKind, VoiceEffect,
)
from story_speak.cast.carry_over import carry_script
from story_speak.cast.script_edits import answer_suggestion, edit_segment, edit_span, is_speech, not_speech, reassign_lines, resplit, set_sound, set_speaker
from story_speak.text.segment import split_paragraphs
from story_speak.web.server import open_story, profiler, root, runner, services, settings
from story_speak.runtime.services import BIND_HOST_ENV, SERVICES, ServiceBusy
from story_speak.core.settings import SETTINGS_PATH, save_settings, settings_from_form, settings_problems
from story_speak.cast.speakers import SPEAKER_CONFIDENCE
from starlette.exceptions import HTTPException as StarletteHTTPException
from story_speak.lab.jobs import in_progress, submit_prepare, submit_speak, submit_transcribe, submit_transcribe_clip
from story_speak.core.store import Branch, RecordFolder, Story, StoryError, VoiceLab, import_story, slug, story_named
from story_speak.runtime.story_jobs import cleaning, queued_targets, submit_passes
from story_speak.audio.voices import library_voices, voice_library, voice_named_for

HERE = Path(__file__).resolve().parent
SHUTDOWN_GRACE_SECONDS = 1
PASS_NAMES = [p.name for p in PASSES if p.on_run_page]
FRESH_PASSES = {"clean", "cast", "attribute", "chunk"}
TAB_PASSES = {"clean": "clean", "segments": "segment", "cast": "cast", "script": "attribute", "chunks": "chunk", "output": "render"}
ERROR_TITLES = {400: "Bad request", 404: "Not found", 409: "Conflict", 422: "Missing or bad values", 500: "Something broke"}
SETTING_LABELS = {
    "work_root": "Work directory (one folder per story)",
    "voices": "Voice library",
    "llm_url": "Llama URL",
    "llm_model": "Llama model name (the server's -a alias)",
    "llm_model_path": "Llama model file (.gguf)",
    "llm_chat_template": "Llama chat template file (.jinja), optional",
    "llm_context": "Llama context size in tokens",
    "llm_args": "Llama's own extra llama-server flags, optional",
    "writer_url": "Writer URL: the model the Narrative Lab writes prose with (its own port)",
    "writer_model": "Writer model name (the server's -a alias)",
    "writer_model_path": "Writer model file (.gguf)",
    "writer_chat_template": "Writer chat template file (.jinja), optional; blank uses the one in the model",
    "writer_context": "Writer context size in tokens (16k leaves room for llama beside it on 24 GB)",
    "writer_args": "Writer's own extra llama-server flags, optional",
    "writer_temperature": "Writer temperature (0.7–0.9 for prose; every other pass runs at 0)",
    "llama_server": "llama-server command both models are served with (a name on PATH or a full path)",
    "llama_args": "llama-server flags for every model, e.g. --device Vulkan0 -fit off",
    "tts_url": "Chatterbox URL",
    "chatterbox_server": "Chatterbox server command that starts its HTTP server (a name on PATH or a full path, with its script if it needs one)",
    "chatterbox_args": "Chatterbox server flags, optional; --host and --port are added",
    "render_seed": "Render seed (changing it makes every chunk outdated)",
    "render_temperature": "Render temperature (Turbo's default 0.8; lower makes mispronounced words rarer and delivery flatter)",
    "render_top_p": "Render top-p (Turbo's default 0.95)",
    "render_top_k": "Render top-k (Turbo's default 1000; lower is steadier)",
    "render_repetition_penalty": "Render repetition penalty (Turbo's default 1.2; higher discourages repeated sounds)",}

# Samples each request in the thread serving it while profiling is on; the Profiling page's own routes aren't sampled.
class ProfiledRoute(APIRoute):
    def __init__(self, path: str, endpoint: Callable, **kwargs):
        if not path.startswith("/profiling"):
            label = profiler_slug(f"{'-'.join(sorted(kwargs.get('methods') or ['GET']))}-{path}")
            endpoint = profiler.wrap(endpoint, label)
        super().__init__(path, endpoint, **kwargs)


app = FastAPI(title="Story pipeline")
app.router.route_class = ProfiledRoute
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.include_router(router)
templates = Jinja2Templates(directory=HERE / "templates")


def media_url(path: Path) -> str:
    version = int(path.stat().st_mtime) if path.exists() else 0
    return f"/media?p={quote(str(path.resolve()))}&v={version}"


# A file under static/, versioned by when it last changed, so browsers fetch it again after an edit instead of using a
# cached copy.
def static_url(name: str) -> str:
    path = HERE / "static" / name
    if not path.is_file():
        raise FileNotFoundError(f"No static file {name} in {path.parent}. Check the name in the template.")
    return f"/static/{name}?v={path.stat().st_mtime_ns}"


# A link's query, leaving out empty values and page 1 (the default); chapter 1 and other values of 1 stay.
def query_string(params: dict) -> str:
    return urlencode({k: v for k, v in params.items() if v not in (None, "") and not (k == "page" and v in (1, "1"))})


# What a story page shows of a branch above its tabs: its title, the parent and chapter it follows; None for a story.
def branch_header(name: str | None) -> dict | None:
    if not name or BRANCH_SEP not in name:
        return None
    branch = open_story(name)
    assert isinstance(branch, Branch)
    info, parent = branch.info(), branch.parent
    follows = next((r for r in views.chapter_ranges_of(parent) if r.end == info.after.chapter_end), None)
    return {"title": info.title, "parent": parent.name, "story": branch.story.name,
            "follows": follows.title if follows else f"¶ {info.after.chapter_end - 1}"}


page_colors: ContextVar[dict[str, str]] = ContextVar("page_colors", default={})


# A speaker's color on the page being rendered, taking the colors its story's cast chose.
def speaker_color(speaker: str, speakers: list[str], kind: SpanKind = "dialogue") -> str:
    return views.speaker_color(speaker, speakers, kind, page_colors.get())


def story_colors(name: str | None) -> dict[str, str]:
    if not name:
        return {}
    try:
        return views.cast_colors(views.cast_of(story_named(root(), name)))
    except StoryError:
        return {}


templates.env.globals.update(
    story_picker=lambda: views.story_picker(root()), branch_header=branch_header, duration=views.duration,
    media_url=media_url, static_url=static_url, preview_lines=lab_views.PREVIEW_LINES, speaker_color=speaker_color, deliveries=DELIVERIES, event_tags=EVENT_TAGS, glides=GLIDES, tabs=views.TABS,
    passes=PASS_NAMES, fresh_passes=FRESH_PASSES, tab_passes=TAB_PASSES, confidence_threshold=SPEAKER_CONFIDENCE,
    built_in=views.BUILT_IN, same_voice=views.SAME_VOICE, narrator=NARRATOR, unknown=UNKNOWN, max_pause=MAX_PAUSE_SECONDS,
)
templates.env.filters["qs"] = query_string
templates.env.filters["slug"] = slug
templates.env.filters["dom_id"] = views.dom_id
templates.env.filters["filesize"] = storage.format_bytes


def render_page(request: Request, template: str, **context) -> HTMLResponse:
    page_colors.set(story_colors(context.get("name")))
    return templates.TemplateResponse(request, template, context)


def is_api(request: Request) -> bool:
    return request.url.path.startswith(router.prefix)


def error_page(request: Request, status: int, message: str) -> HTMLResponse:
    context = {"name": None, "status": status, "title": ERROR_TITLES.get(status, "Error"), "message": message}
    return templates.TemplateResponse(request, "error.html", context, status_code=status)


# Pages get an error page; the API keeps FastAPI's JSON errors.
@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, error: StarletteHTTPException):
    if is_api(request):
        return await http_exception_handler(request, error)
    message = f"There's no page at {request.url.path}." if error.detail == "Not Found" else str(error.detail)
    return error_page(request, error.status_code, message)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    if is_api(request):
        return await request_validation_exception_handler(request, error)
    fields = ", ".join(".".join(str(part) for part in e["loc"][1:]) or "the request" for e in error.errors())
    return error_page(request, 422, f"Missing or bad values for: {fields}. Go back and fill them in.")


@app.exception_handler(Exception)
async def server_error(request: Request, error: Exception):
    message = f"{type(error).__name__}: {error}"
    if is_api(request):
        return JSONResponse({"detail": message}, status_code=500)
    return error_page(request, 500, f"{message}. The full traceback is in the terminal running the viewer.")


@app.get("/")
def home():
    names = views.stories(root())
    return RedirectResponse(f"/story/{quote(names[0])}/clean" if names else "/stories", status_code=303)


# The status chips above a story's tabs; a branch's Lab stages come first.
def story_chips(story: Story) -> list[dict]:
    lab = narrative_views.lab_chips(story) if isinstance(story, Branch) else []
    return [*lab, *views.status_chips(story)]


def open_branch(name: str) -> Branch:
    story = open_story(name)
    if not isinstance(story, Branch):
        raise HTTPException(404, f"{name} isn't a branch. Start one with Branch from here on its Chapters tab.")
    return story


# The Narrative Lab: one branch's stages, from set up through its scenes to the branch's own script.
@app.get("/story/{name}/lab", response_class=HTMLResponse)
def narrative_lab(request: Request, name: str):
    branch = open_branch(name)
    context = narrative_views.lab_context(runner, branch)
    return render_page(request, "narrative.html", name=name, tab="lab", chips=story_chips(branch), note=None,
                       warnings=branch.skipped, **context)


def lab_panel(request: Request, branch: Branch, note: tuple[str, str] | None = None) -> HTMLResponse:
    return render_page(request, "_narrative.html", name=branch.name, note=note, **narrative_views.lab_context(runner, branch))


# The Lab's stages alone, for redrawing them as turns land.
@app.get("/story/{name}/lab/panel", response_class=HTMLResponse)
def narrative_panel(request: Request, name: str):
    return lab_panel(request, open_branch(name))


# Starts a branch after one of this story's chapters (start), then opens it in the Lab.
@app.post("/story/{name}/branches", response_class=HTMLResponse)
def start_branch(name: str, start: int = Form(...), title: str = Form("")):
    parent = open_story(name)
    chapter = next((r for r in views.chapter_ranges_of(parent) if r.start == start), None)
    if chapter is None:
        return note_html("error", f"No chapter starts at ¶ {start}. Refresh the Chapters tab.")
    try:
        branch = create_branch(parent, title, chapter)
    except ValueError as e:
        return note_html("error", str(e))
    response = note_html("ok", f"Started {branch.info().title}.")
    response.headers["HX-Redirect"] = f"/story/{quote(branch.name)}/lab"
    return response


@app.post("/story/{name}/lab/setup", response_class=HTMLResponse)
def lab_setup(request: Request, name: str, title: str = Form(""), premise: str = Form(""), characters: list[str] = Form([]),
              follows: str = Form("")):
    branch = open_branch(name)
    try:
        set_up(branch, title, premise, characters, int(follows) if follows.strip() else None)
        note = ("ok", "Saved.")
    except ValueError as e:
        note = ("error", str(e))
    return lab_panel(request, branch, note)


# Queues summaries of the story so far's chapters without a current one, as a job on each story or branch they're in;
# the jobs' labels, none when every summary is current.
def queue_summaries(branch: Branch) -> list[str]:
    owners: dict[str, tuple[Story, set[int]]] = {}
    for chapter in branch_state(branch).unsummarized:
        owners.setdefault(chapter.owner.name, (chapter.owner, set()))[1].add(chapter.range.number)
    return [submit_passes(runner, owner, ["summarize"], {"only": format_numbers(numbers)}).label for owner, numbers in owners.values()]


@app.post("/story/{name}/lab/summarize", response_class=HTMLResponse)
def lab_summarize(name: str):
    labels = queue_summaries(open_branch(name))
    if not labels:
        return note_html("ok", "Every chapter of the story so far has a current summary.")
    response = note_html("ok", f"Queued {'; '.join(labels)}. Progress is in the banner.")
    response.headers["HX-Trigger"] = "job-started"
    return response


# Queues planning a scene and/or writing it, after any summaries the story so far is missing, and redraws the Lab.
def queue_scene(request: Request, branch: Branch, scene_id: str, passes: list[str], options: dict) -> HTMLResponse:
    try:
        labels = [*queue_summaries(branch), submit_passes(runner, branch, passes, {"scene": scene_id, **options}).label]
    except ValueError as e:
        return lab_panel(request, branch, ("error", str(e)))
    response = lab_panel(request, branch, ("ok", f"Queued {'; '.join(labels)}. Progress is in the banner."))
    response.headers["HX-Trigger"] = "job-started"
    return response


# A scene you can change now: refused while one of its jobs is queued or running, so an edit can't be overwritten.
def idle_scene(branch: Branch, scene_id: str):
    scenes, index = scene_at(branch, scene_id)
    waiting = narrative_views.lab_progress(runner, branch.name).get(scene_id)
    if waiting:
        raise ValueError(f"Scene {index + 1} is {waiting.rstrip('…')}. Change it once that's done, or stop the job from the banner.")
    return scenes[index]


# Starts the next scene from your direction and queues planning it, and writing it too with write.
@app.post("/story/{name}/lab/scenes", response_class=HTMLResponse)
def lab_start_scene(request: Request, name: str, direction: str = Form(""), write: str = Form("")):
    branch = open_branch(name)
    try:
        scene = start_scene(branch, direction)
    except ValueError as e:
        return lab_panel(request, branch, ("error", str(e)))
    return queue_scene(request, branch, scene.id, ["plan", "populate"] if write else ["plan"], {})


# Plans a scene again from its direction (saved first): all of it, or from one turn on, keeping the turns before it.
@app.post("/story/{name}/lab/scenes/{scene}/plan", response_class=HTMLResponse)
def lab_plan_scene(request: Request, name: str, scene: str, direction: str = Form(""), start: str = Form(""),
                   write: str = Form("")):
    branch = open_branch(name)
    try:
        current = idle_scene(branch, scene)
        if direction.strip():
            branch.save_scene(current.model_copy(update={"direction": " ".join(direction.split())}))
    except ValueError as e:
        return lab_panel(request, branch, ("error", str(e)))
    return queue_scene(request, branch, scene, ["plan", "populate"] if write else ["plan"], {"start": start} if start else {})


# Writes a scene's turns that have no text yet, or one turn again, or with extend carries one turn's paragraph on.
@app.post("/story/{name}/lab/scenes/{scene}/write", response_class=HTMLResponse)
def lab_write_scene(request: Request, name: str, scene: str, turn: str = Form(""), extend: str = Form("")):
    branch = open_branch(name)
    try:
        idle_scene(branch, scene)
        if extend and not turn:
            raise ValueError("Continue works on one turn. Use Continue on the turn to carry on.")
    except ValueError as e:
        return lab_panel(request, branch, ("error", str(e)))
    options = {"only": turn, **({"extend": True} if extend else {})} if turn else {}
    return queue_scene(request, branch, scene, ["populate"], options)


# One edit to a scene's turns: save a turn's fields and text, add a turn of your own after one, delete or move one.
@app.post("/story/{name}/lab/scenes/{scene}/turns", response_class=HTMLResponse)
def lab_edit_turn(request: Request, name: str, scene: str, action: str = Form("save"), turn: str = Form(""),
                  speaker: str = Form(NARRATOR), kind: str = Form("narration"), intent: str = Form(""), text: str = Form(""),
                  delivery: str = Form("neutral")):
    branch = open_branch(name)
    try:
        branch.save_scene(edit_turn(idle_scene(branch, scene), action, turn, speaker, kind, intent, text, delivery))
        note = None
    except ValueError as e:
        note = ("error", str(e))
    return lab_panel(request, branch, note)


@app.post("/story/{name}/lab/scenes/{scene}/delete", response_class=HTMLResponse)
def lab_delete_scene(request: Request, name: str, scene: str):
    branch = open_branch(name)
    try:
        idle_scene(branch, scene)
        branch.delete_scene(scene)
        note = None
    except ValueError as e:
        note = ("error", str(e))
    return lab_panel(request, branch, note)


# What writing one turn sends the writer, as plain text, for the Lab's Copy prompt button.
@app.post("/story/{name}/lab/scenes/{scene}/prompt/{turn}", response_class=PlainTextResponse)
def lab_writer_prompt(name: str, scene: str, turn: str):
    try:
        return PlainTextResponse(writer_prompt(open_branch(name), scene, turn))
    except (ValueError, StoryError) as e:
        return PlainTextResponse(str(e), status_code=400)


# Makes the scenes the branch's text and script, for the pipeline to carry on from chunk.
@app.post("/story/{name}/lab/use", response_class=HTMLResponse)
def lab_use_script(request: Request, name: str):
    branch = open_branch(name)
    try:
        count = use_as_script(branch)
        note = ("ok", f"Made the branch's script from {count} paragraphs, speakers and all. Carry on from the Run tab.")
    except ValueError as e:
        note = ("error", str(e))
    return lab_panel(request, branch, note)


# One tab of one story; every tab is a real URL, so refreshes, links and the back button keep their place.
@app.get("/story/{name}/{tab}", response_class=HTMLResponse)
def story_tab(request: Request, name: str, tab: str, q: str = "", page: str = "1", topic: str = "", show: str = "",
              state: str = "", at: int | None = None, chapter: str = ""):
    if tab not in views.TABS:
        raise HTTPException(404, f"No tab “{tab}”. Use one of: {', '.join(views.TABS)}.")
    story = open_story(name)
    q, show, state, chapter = ("", "", "", "") if at is not None else (q.strip(), show, state, chapter.strip())
    try:
        within = views.chapter_filter(story, chapter)
    except ValueError as e:
        raise HTTPException(404, str(e))
    chapter = str(within.number) if within else ""
    context = {"name": name, "tab": tab, "q": q, "chips": story_chips(story),
               "at": at, "chapter": chapter, "chapters": views.chapter_ranges_of(story), **story.paragraph_map()}
    segments = within.segments if within else None
    paged = lambda rows: views.paginate(rows, views.page_holding([r.paragraph for r in rows], at) if at is not None else page)
    if tab == "chapters":
        context.update(views.chapter_rows(story))
    elif tab == "clean":
        show = "flagged" if show == "flagged" else ""
        rows = [r for r in views.clean_rows(story, q) if not within or r.paragraph in within.originals]
        flagged = sum(1 for r in rows if r.problems)
        shown = paged([r for r in rows if r.problems] if show else rows)
        around = views.clean_neighbours(story, [r.paragraph for r in shown.items]) if show else {}
        context.update(page=shown, diffs=[views.clean_sides(r) for r in shown.items], around=around,
                       chapter_at=views.chapter_starts(story), show=show, flagged=flagged,
                       tone_exclamations=story.clean_options().tone_exclamations, cleaning=cleaning(runner, story.name))
    elif tab == "segments":
        cards = views.paragraph_cards(story)
        changed_at = views.voice_changes_by_paragraph(story)
        filters = {"stale": cards["stale_segments"], "effects": set(changed_at)}
        show = show if show in filters else ""
        only = filters[show] if show else None
        if segments is not None:
            only = segments if only is None else only & segments
        rows = views.segment_rows(story, q, only)
        context.update(page=paged(rows), show=show, chapter_at=views.chapter_segment_starts(story),
                       changed_at=changed_at, **cards)
    elif tab == "cast":
        context.update(cast_context(story))
    elif tab == "script":
        show = "review" if show == "review" else ""
        rows = [r for r in views.script_rows(story, q) if segments is None or r.paragraph in segments]
        to_review = views.script_to_review(story, rows)
        flagged = [r.paragraph for r in rows if r.paragraph in to_review]
        context.update(
            page=paged([r for r in rows if r.paragraph in to_review] if show else rows), show=show, to_review=len(to_review),
            first_review=flagged[0] if flagged else None, next_review=dict(zip(flagged, flagged[1:])),
            speakers=views.speakers_of(views.cast_of(story)), chapter_at=views.chapter_segment_starts(story),
            unattributed=format_numbers(set(story.unattributed())),
            **views.script_line_marks(story),
        )
    elif tab == "chunks":
        context.update(views.chunk_page(runner, story, q, page, at, state, segments), **pronunciation_fields(story.pronunciations()),
                       unchunked=format_numbers(set(story.unchunked())), chapter_at=views.chapter_segment_starts(story))
    elif tab == "questions":
        context.update(questions_context(story, topic, within))
    elif tab == "output":
        context.update(mp3=story.path(STORY_AUDIO), parts=views.parts_of(story), chunk_count=len(views.chunks_of(story)),
                       denoise=story.render_options().denoise)
    elif tab == "run":
        context.update(panel=views.job_panel(runner))
    elif tab == "storage":
        context.update(usage=storage.usage(story))
    return render_page(request, f"{tab}.html", warnings=story.skipped, **context)


# A story's cast cards, each with where that speaker has lines; a branch's cast is its story's, shown read-only.
def cast_context(story: Story) -> dict:
    cast = views.cast_of(story)
    if isinstance(story, Branch):
        return {"cards": [], "library": None, "shared_cast": cast, "story_name": story.story.name}
    sources = [s for s in views.stories(root()) if s != story.name and Story(root() / s).has(CAST)]
    if not cast:
        return {"cards": [], "library": None, "cast_sources": sources}
    chunks = views.chunks_of(story)
    where = views.lines_by_story(story)
    describing = queued_targets(runner, story.name, "describe")
    first = views.first_appearances(story)
    return {
        "cards": [views.speaker_card(story, cast, speaker, chunks, where.get(speaker), first.get(speaker))
                  | {"describing": speaker in describing} for speaker in views.speakers_of(cast)],
        "library": voice_library(cast, story.work), "describing": bool(describing), "cast_sources": sources,
    }


# The cast cards alone, for redrawing them once a description lands.
@app.get("/story/{name}/cast-list", response_class=HTMLResponse)
def cast_list(request: Request, name: str):
    return render_page(request, "_cast_list.html", name=name, **cast_context(open_story(name)))


# Queues llama describing one speaker from the story, then redraws the cards to show it's on its way.
@app.post("/story/{name}/cast/{speaker}/describe", response_class=HTMLResponse)
def describe_cast_member(request: Request, name: str, speaker: str):
    story = open_story(name)
    try:
        if isinstance(story, Branch):
            raise ValueError(f"{name} uses {story.story.name}'s cast. Describe {speaker} on {story.story.name}'s Cast tab.")
        job = submit_passes(runner, story, ["describe"], {"speaker": speaker})
        note = ("ok", f"{'Queued' if runner.running() else 'Started'} {job.label}; llama has to be running. Progress is in the banner.")
    except ValueError as e:
        note = ("error", str(e))
    response = render_page(request, "_cast_list.html", name=name, note=note, **cast_context(story))
    response.headers["HX-Trigger"] = "job-started"
    return response


@app.post("/story/{name}/cast/{speaker}", response_class=HTMLResponse)
def save_speaker(
    request: Request, name: str, speaker: str, voice: str = Form(...), names: str = Form(""), description: str = Form(""),
    temperature: str = Form(""), top_p: str = Form(""), top_k: str = Form(""), repetition_penalty: str = Form(""),
    dialogue_voice: str = Form(views.SAME_VOICE), base_effect: str = Form(NO_EFFECT), base_strength: float = Form(0),
):
    story = open_story(name)
    try:
        sampling = parse_sampling({"temperature": temperature, "top_p": top_p, "top_k": top_k, "repetition_penalty": repetition_penalty})
        voice_choice = None if voice == views.BUILT_IN else voice
        speaking_choice = None if dialogue_voice == views.SAME_VOICE else dialogue_voice
        story.write_cast(update_speaker(story.cast(), speaker, voice_choice, names, description, sampling, speaking_choice,
                                        base_effect, base_strength))
        note = ("ok", f"Saved {speaker}. Voice and sampling changes show up as outdated chunks to re-render.")
    except ValueError as e:
        note = ("error", str(e))
    cast = story.cast()
    card = views.speaker_card(story, cast, speaker, views.chunks_of(story), views.lines_by_story(story).get(speaker),
                              views.first_appearances(story).get(speaker))
    return render_page(request, "_card.html", name=name, card=card, note=note, pickers=views.voice_pickers(story, cast, speaker))


# Sets the color a character shows in on every page, then reloads the page.
@app.post("/story/{name}/cast/{speaker}/color", response_class=HTMLResponse)
def save_speaker_color(name: str, speaker: str, color: str = Form("")):
    story = open_story(name)
    try:
        story.write_cast(set_color(story.cast(), speaker, color))
    except ValueError as e:
        return note_html("error", str(e))
    return HTMLResponse("", headers={"HX-Refresh": "true"})


# A clip from the story's voice library through an effect, as a speaker's base effect makes it sound; ffmpeg only, no model.
@app.get("/story/{name}/clips/heard")
def voice_clip_heard(name: str, clip: str, effect: str, strength: float):
    story = open_story(name)
    cast = views.cast_of(story)
    if cast is None:
        raise HTTPException(404, f"{name} has no cast yet. Run its cast pass first.")
    found = effect_named(load_library(), effect)
    if found is None:
        raise HTTPException(404, f"No effect called {effect}. Pick one on the speaker's card.")
    try:
        heard = effects_views.preview_effect(found, strength, Path(clip), voice_library(cast, story.work))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return FileResponse(heard)


# Adds a character the cast pass missed, starting the cast when the pass never ran; it gets the voice named after it, if any.
@app.post("/story/{name}/characters", response_class=HTMLResponse)
def add_speaker(request: Request, name: str, character: str = Form(""), names: str = Form(""), description: str = Form("")):
    story = open_story(name)
    try:
        cast = story.cast() if story.has(CAST) else Cast(
            voice_library=os.path.relpath(Path(settings().voices).resolve(), story.work.resolve()), narrator=Narrator(),
        )
        voice = voice_named_for(" ".join(character.split()), library_voices(voice_library(cast, story.work)))
        story.write_cast(add_character(cast, character, names, description, voice))
        settle_questions(story)
        note = ("ok", f"Added {' '.join(character.split())}. Pick their voice on the card.")
    except ValueError as e:
        note = ("error", str(e))
    return render_page(request, "_cast_list.html", name=name, note=note, **cast_context(story))


# Copies another story's cast into this one, for a story told in parts; see copy_cast for how they combine.
@app.post("/story/{name}/copy-cast", response_class=HTMLResponse)
def copy_cast_from(request: Request, name: str, source: str = Form("")):
    story = open_story(name)
    try:
        if isinstance(story, Branch):
            raise ValueError(f"{name} uses {story.story.name}'s cast. Copy a cast on {story.story.name}'s Cast tab.")
        if not source or source == name:
            raise ValueError("Pick another story to copy the cast from.")
        origin = open_story(source)
        if not origin.has(CAST):
            raise ValueError(f"{source} has no cast yet. Run its cast pass first.")
        origin_cast = origin.cast()
        library = os.path.relpath((origin.work / origin_cast.voice_library).resolve(), story.work.resolve())
        story.write_cast(copy_cast(views.cast_of(story), origin_cast, library))
        settle_questions(story)
        note = ("ok", f"Copied {source}'s cast. Voice changes show up as outdated chunks to re-render.")
    except ValueError as e:
        note = ("error", str(e))
    return render_page(request, "_cast_list.html", name=name, note=note, **cast_context(story))


# Takes a speaker out of the cast and moves their script lines to whoever speaks them now. With reattribute (a deleted
# speaker, whose lines nobody owns) their paragraphs are marked to attribute again and a dialog offers to do it now.
def change_cast(
    request: Request, name: str, speaker: str, change: Callable[[Cast], Cast], lines_to: str, done: str, reattribute: bool = False,
) -> HTMLResponse:
    story = open_story(name)
    paragraphs = ""
    try:
        story.write_cast(change(story.cast()))
        moved = reassign_lines(story, speaker, lines_to, reattribute)
        settled = settle_questions(story)
        paragraphs = format_numbers(set(moved)) if reattribute else ""
        if not moved:
            moved_note = ""
        elif reattribute:
            moved_note = f" Their lines in paragraphs {paragraphs} go to {lines_to} and are marked to attribute again."
        else:
            moved_note = f" Their lines in {len(moved)} paragraphs now go to {lines_to}; run chunk to redo just those."
        settled_note = f" Closed {settled} question{'s' if settled != 1 else ''} this settled." if settled else ""
        note = ("ok", f"{done}{moved_note}{settled_note}")
    except ValueError as e:
        note = ("error", str(e))
    return render_page(request, "_cast_list.html", name=name, note=note, reattribute=paragraphs, **cast_context(story))


# Merging into the narrator makes the character the first-person narrator.
@app.post("/story/{name}/cast/{speaker}/merge", response_class=HTMLResponse)
def merge_speaker(request: Request, name: str, speaker: str, into: str = Form("")):
    if into == NARRATOR:
        return change_cast(request, name, speaker, lambda cast: fold_into_narrator(cast, speaker), NARRATOR,
                           f"{speaker} is the narrator now.")
    return change_cast(request, name, speaker, lambda cast: merge_into(cast, speaker, into), into, f"Merged {speaker} into {into}.")


# A new main name for a character, taking their script lines and voice changes with them.
@app.post("/story/{name}/cast/{speaker}/rename", response_class=HTMLResponse)
def rename_speaker(request: Request, name: str, speaker: str, new_name: str = Form("")):
    story = open_story(name)
    new_name = " ".join(new_name.split())

    def rename(cast: Cast) -> Cast:
        renamed = rename_character(cast, speaker, new_name)
        rename_voice_changes(story, speaker, new_name)
        return renamed

    return change_cast(request, name, speaker, rename, new_name, f"Renamed {speaker} to {new_name}.")


@app.post("/story/{name}/cast/{speaker}/delete", response_class=HTMLResponse)
def delete_speaker(request: Request, name: str, speaker: str):
    return change_cast(request, name, speaker, lambda cast: remove_character(cast, speaker), UNKNOWN,
                       f"Deleted {speaker}.", reattribute=True)


@app.get("/story/{name}/cast/{speaker}/sample", response_class=HTMLResponse)
def sample_line(request: Request, name: str, speaker: str, delivery: str = "neutral", kind: str = "", line: str = "", pick: str = "",
                effect: str | None = None, strength: float = 1):
    story = open_story(name)
    line_type = line_kind(speaker, kind)
    if pick == "random":
        line = views.random_line(views.chunks_of(story), speaker, delivery, line_type)
    preview = views.preview_sample(story, story.cast(), speaker, delivery, line_type, line, effect, strength)
    return render_page(request, "_preview.html", name=name, speaker=speaker, preview=preview)


# Plays a preview's take again through a new trial effect or strength, without speaking it again.
@app.post("/story/{name}/cast/{speaker}/preview/heard", response_class=HTMLResponse)
def rehear_preview(request: Request, name: str, speaker: str, delivery: str = Form(...), kind: str = Form(""),
                   line: str = Form(""), source: str = Form(""), effect: str = Form(NO_EFFECT), strength: float = Form(1)):
    story = open_story(name)
    line_type = line_kind(speaker, kind)
    preview = {"delivery": delivery, "kind": line_type, "line": line, "source": Path(source) if source else None,
               "audio": None, "effect": effect, "strength": strength, "effects": load_library().effects,
               "note": views.voice_note(story.cast(), story.work, speaker, delivery, line_type)}
    try:
        if preview["source"]:
            preview["audio"] = views.preview_heard(story, preview["source"], effect, strength)
    except ValueError as e:
        preview["error"] = str(e)
    return render_page(request, "_preview.html", name=name, speaker=speaker, preview=preview)


# The kind of line a preview reads: the one asked for, else what the speaker usually says.
def line_kind(speaker: str, kind: str) -> SpanKind:
    return "dialogue" if kind == "dialogue" else "narration" if kind == "narration" else views.usual_kind(speaker)


@app.post("/story/{name}/cast/{speaker}/preview", response_class=HTMLResponse)
def generate_preview(
    request: Request, name: str, speaker: str, delivery: str = Form(...), kind: str = Form(""), line: str = Form(""),
    effect: str = Form(NO_EFFECT), strength: float = Form(1),
):
    story = open_story(name)
    line_type = line_kind(speaker, kind)
    note = views.voice_note(story.cast(), story.work, speaker, delivery, line_type)
    preview = {"delivery": delivery, "kind": line_type, "line": line, "audio": None, "source": None, "note": note,
               "effect": effect, "strength": strength, "effects": load_library().effects}
    try:
        with services.lease("chatterbox", f"A preview of {speaker}"):
            preview["source"] = views.preview_clip(story, settings().tts_url, speaker, delivery, line_type, line)
        preview["audio"] = views.preview_heard(story, preview["source"], effect, strength)
    except (ServiceBusy, ValueError, RuntimeError) as e:
        preview["error"] = str(e)
    return render_page(request, "_preview.html", name=name, speaker=speaker, preview=preview)


# Every text layer of one original paragraph (its Clean number) on one page: fix it where you see the problem.
@app.get("/story/{name}/paragraph/{original}", response_class=HTMLResponse)
def paragraph_page(request: Request, name: str, original: int):
    story = open_story(name)
    try:
        layers = views.paragraph_layers(story, original)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return render_page(
        request, "paragraph.html", name=name, tab="paragraph", chips=story_chips(story),
        q="", at=None, chapter="", show="", editing="", note=None, speakers=views.speakers_of(views.cast_of(story)),
        warnings=story.skipped,
        **layers, **views.paragraph_cards(story), **story.paragraph_map(),
    )


# Tells the paragraph page an edit landed, so it redraws its other layers from the files (app.js).
def tell_edited(response: HTMLResponse) -> HTMLResponse:
    response.headers["HX-Trigger-After-Settle"] = "story-edited"
    return response


# One paragraph's card on the Clean tab, open for editing with edit.
@app.get("/story/{name}/clean/{paragraph}", response_class=HTMLResponse)
def clean_card(request: Request, name: str, paragraph: int, edit: bool = False):
    return clean_card_page(request, open_story(name), name, paragraph, editing=edit)


# Saves a hand edit to one cleaned paragraph (its text, or the original) and answers its clean question if one is open.
@app.post("/story/{name}/clean/{paragraph}", response_class=HTMLResponse)
def save_clean(request: Request, name: str, paragraph: int, choice: str = Form("e"), text: str = Form("")):
    story = open_story(name)
    if choice not in ("a", "e", "o"):
        raise HTTPException(400, "Choose Accept, Save or Keep original.")
    try:
        edit_cleaned(story, paragraph, Answer(choice=choice, text=text if choice == "e" else None))
    except ValueError as e:
        return clean_card_page(request, story, name, paragraph, ("error", str(e)), editing=True)
    if choice == "a":
        return tell_edited(clean_card_page(request, story, name, paragraph, ("ok", "Accepted; its flags are cleared.")))
    note = ("ok", "Saved. Run segment, then attribute, to carry it through.")
    return tell_edited(clean_card_page(request, story, name, paragraph, note))


# Cleans one paragraph again in a job: from the story's text, or, given the edited text, saves that edit and cleans it,
# so a small fix that threw the model off can be tried again.
@app.post("/story/{name}/clean/{paragraph}/again", response_class=HTMLResponse)
def clean_again(request: Request, name: str, paragraph: int, text: str | None = Form(None)):
    story = open_story(name)
    from_cleaned = text is not None
    try:
        if from_cleaned:
            edit_cleaned(story, paragraph, Answer(choice="e", text=text))
        job = submit_passes(runner, story, ["clean"], {"only": str(paragraph), "from_cleaned": from_cleaned})
    except ValueError as e:
        return clean_card_page(request, story, name, paragraph, ("error", str(e)), editing=from_cleaned)
    source = "your edit" if from_cleaned else "the story's text"
    note = ("ok", f"Queued {job.label}, cleaning {source}; llama has to be running. This card updates when it's done.")
    response = clean_card_page(request, story, name, paragraph, note)
    response.headers["HX-Trigger"] = "job-started"
    return tell_edited(response) if from_cleaned else response


def clean_card_page(request: Request, story: Story, name: str, paragraph: int, note=None, editing: bool = False) -> HTMLResponse:
    row = next((r for r in story.cleaned() if r.paragraph == paragraph), None)
    if row is None:
        raise HTTPException(404, f"No cleaned paragraph {paragraph} in {name}. Run clean first.")
    neighbours = views.clean_neighbours(story, [paragraph])[paragraph] if row.problems else None
    return render_page(request, "_clean_card.html", name=name, row=row, sides=views.clean_sides(row), neighbours=neighbours, note=note, editing=editing,
                       cleaning=cleaning(runner, story.name), **story.paragraph_map())


# Applies a hand edit to one line and returns the line in place, with the edit's error if it was refused; the rest of
# the script is untouched.
def save_line_edit(request: Request, name: str, span_id: str,
                   edit: Callable[[AttributedParagraph], AttributedParagraph]) -> HTMLResponse:
    story = open_story(name)
    speakers = views.speakers_of(views.cast_of(story))
    try:
        row, span = views.find_span(story, span_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    try:
        edited = edit(row)
    except ValueError as e:
        return render_page(request, "_line.html", name=name, span=span, speakers=speakers, note=("error", str(e)),
                           **views.script_line_marks(story))
    story.save_attributed(edited)
    settle_questions(story)
    span = next(s for s in edited.spans if s.id == span_id)
    note = ("ok", "Saved. Run chunk, then render the outdated chunks.")
    return tell_edited(render_page(request, "_line.html", name=name, span=span, speakers=speakers, note=note,
                                   **views.script_line_marks(story)))


# Saves a change to one line's skip, speaker or delivery.
@app.post("/story/{name}/script/{span_id}", response_class=HTMLResponse)
def save_line(request: Request, name: str, span_id: str, speaker: str = Form(...), delivery: str = Form(...), skip: str | None = Form(None)):
    return save_line_edit(request, name, span_id, lambda row: edit_span(row, span_id, speaker, delivery, skip is not None))


# Gives one line to a speaker, or confirms the one it has, leaving its delivery and skip as they are.
@app.post("/story/{name}/script/{span_id}/speaker", response_class=HTMLResponse)
def save_line_speaker(request: Request, name: str, span_id: str, speaker: str = Form(...)):
    return save_line_edit(request, name, span_id, lambda row: set_speaker(row, span_id, speaker))


# Takes (take=1) or turns down the attribute model's suggested drop or rewrite of a narration line.
@app.post("/story/{name}/script/{span_id}/suggestion", response_class=HTMLResponse)
def save_suggestion_answer(request: Request, name: str, span_id: str, take: str = Form("")):
    return save_line_edit(request, name, span_id, lambda row: answer_suggestion(row, span_id, take == "1"))


# Sets, changes or clears ("" tag) the sound before or after one line.
@app.post("/story/{name}/script/{span_id}/sound", response_class=HTMLResponse)
def save_sound(request: Request, name: str, span_id: str, side: str = Form(...), tag: str = Form("")):
    return save_line_edit(request, name, span_id, lambda row: set_sound(row, span_id, side, tag))


# One paragraph's card on the Segments tab, with one of its spans open for editing when editing names it.
@app.get("/story/{name}/paragraphs/{paragraph}", response_class=HTMLResponse)
def paragraph_view(request: Request, name: str, paragraph: int, edit: str = ""):
    return paragraph_card(request, open_story(name), name, paragraph, editing=edit)


# Saves a hand edit to one segment span (its words, narration or dialogue, skipping it); attribute then redoes the paragraph.
@app.post("/story/{name}/paragraphs/{paragraph}/spans/{span_id}", response_class=HTMLResponse)
def save_segment_span(request: Request, name: str, paragraph: int, span_id: str, text: str = Form(""), kind: str = Form(...),
                      skip: str | None = Form(None)):
    story = open_story(name)
    row = segment_row(story, name, paragraph)
    try:
        edit = edit_segment(row, story.segment_edits().get(paragraph), span_id, text, kind, skip is not None)
    except ValueError as e:
        return paragraph_card(request, story, name, paragraph, ("error", str(e)), editing=span_id)
    story.save_segment_edit(edit)
    note = ("ok", "Saved. Attribute redoes this paragraph, then chunk and render pick up its changed lines.")
    return tell_edited(paragraph_card(request, story, name, paragraph, note))


# Saves one span's switch between narration and dialogue as a segment edit, and says what changed.
def save_kind_change(request: Request, name: str, paragraph: int, span_id: str,
                     change: Callable[[SegmentedParagraph, SegmentEdit | None, str], SegmentEdit], done: str) -> HTMLResponse:
    story = open_story(name)
    row = segment_row(story, name, paragraph)
    try:
        edit = change(row, story.segment_edits().get(paragraph), span_id)
    except ValueError as e:
        return paragraph_card(request, story, name, paragraph, ("error", str(e)))
    story.save_segment_edit(edit)
    note = ("ok", f"{done} Attribute redoes this paragraph, then chunk and render pick up its changed lines.")
    return tell_edited(paragraph_card(request, story, name, paragraph, note))


# Puts a dialogue span that isn't speech back into the narration around it; attribute then redoes the paragraph.
@app.post("/story/{name}/paragraphs/{paragraph}/spans/{span_id}/not-speech", response_class=HTMLResponse)
def save_not_speech(request: Request, name: str, paragraph: int, span_id: str):
    return save_kind_change(request, name, paragraph, span_id, not_speech, "Joined into the narration.")


# Makes a narration span that is really speech a dialogue line; attribute then redoes the paragraph.
@app.post("/story/{name}/paragraphs/{paragraph}/spans/{span_id}/speech", response_class=HTMLResponse)
def save_is_speech(request: Request, name: str, paragraph: int, span_id: str):
    return save_kind_change(request, name, paragraph, span_id, is_speech, "Made a dialogue line.")


# Splits a paragraph again with the current segmenter, replacing its spans and hand edits; attribute then redoes it.
@app.post("/story/{name}/paragraphs/{paragraph}/resplit", response_class=HTMLResponse)
def resplit_paragraph(request: Request, name: str, paragraph: int):
    story = open_story(name)
    story.save_segment_edit(resplit(segment_row(story, name, paragraph)))
    note = ("ok", "Split again. Attribute redoes this paragraph if its spans changed.")
    return tell_edited(paragraph_card(request, story, name, paragraph, note))


# Puts a paragraph's spans back as segment split them.
@app.post("/story/{name}/paragraphs/{paragraph}/undo-edits", response_class=HTMLResponse)
def undo_segment_edits(request: Request, name: str, paragraph: int):
    story = open_story(name)
    row = segment_row(story, name, paragraph)
    story.save_segment_edit(SegmentEdit(paragraph=paragraph, based_on=row.text, spans=row.spans))
    note = ("ok", "Back as segment split it. Attribute redoes this paragraph, then chunk and render pick up its changed lines.")
    return tell_edited(paragraph_card(request, story, name, paragraph, note))


def segment_row(story: Story, name: str, paragraph: int) -> SegmentedParagraph:
    row = next((r for r in story.segments() if r.paragraph == paragraph), None)
    if row is None:
        raise HTTPException(404, f"No paragraph {paragraph} in {name}. Run segment first.")
    return row


def paragraph_card(request: Request, story: Story, name: str, paragraph: int, note=None, editing: str = "") -> HTMLResponse:
    row = segment_row(story, name, paragraph)
    return render_page(request, "_paragraph.html", name=name, row=row, note=note, editing=editing,
                       **views.paragraph_cards(story), **story.paragraph_map())


@app.get("/story/{name}/chunks/list", response_class=HTMLResponse)
def chunk_list(request: Request, name: str, q: str = "", page: str = "1", state: str = "", chapter: str = ""):
    story = open_story(name)
    try:
        within = views.chapter_filter(story, chapter)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return render_page(request, "_chunk_list.html", name=name, q=q.strip(), chapter=str(within.number) if within else "",
                       chapters=views.chapter_ranges_of(story), chapter_at=views.chapter_segment_starts(story),
                       **views.chunk_page(runner, story, q.strip(), page, state=state, segments=within.segments if within else None),
                       **story.paragraph_map())


def queue(name: str, passes: list[str], options: dict) -> Response:
    story = open_story(name)
    if "clean" in passes and not story.has(ORIGINAL):
        return HTMLResponse(f'<span class="note error">{story.path(ORIGINAL)} is missing. Import the story again from the Stories page.</span>')
    try:
        job = submit_passes(runner, story, passes, options)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    where = "Queued" if runner.running() else "Started"
    response = HTMLResponse(f'<span class="note ok">{where} {job.label}. Progress is in the banner.</span>')
    response.headers["HX-Trigger"] = "job-started"
    return response


def pass_options(fresh: str | None, limit: int, continuity: str, cast_style: str) -> dict:
    return {"fresh": fresh is not None, "limit": limit or 0, "continuity": continuity, "cast_style": cast_style}


# Render goes after chunk when the script changed since chunking, so it never renders old lines or a departed speaker.
@app.post("/story/{name}/run/{pass_name}", response_class=HTMLResponse)
def run_pass(name: str, pass_name: str, fresh: str | None = Form(None), limit: int = Form(0), continuity: str = Form("rolling"),
             cast_style: str = Form("loose")):
    if pass_name not in PASS_NAMES:
        raise HTTPException(404, f"No pass “{pass_name}”.")
    passes = ["chunk", "render"] if pass_name == "render" and open_story(name).unchunked() else [pass_name]
    return queue(name, passes, pass_options(fresh, limit, continuity, cast_style))


@app.post("/story/{name}/chunks/rerender", response_class=HTMLResponse)
def rerender_chunks(name: str, numbers: str = Form(""), continuity: str = Form("rolling"), retry: str | None = Form(None)):
    story = open_story(name)
    if story.unchunked():
        return HTMLResponse('<span class="note error">The script changed since chunking, so these chunk numbers may '
                            'point at other lines. Run chunk first, then pick the chunks again.</span>')
    try:
        parse_chunk_numbers(numbers, len(views.chunks_of(story)))
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    if not numbers.strip():
        return HTMLResponse('<span class="note error">Type the chunk numbers to render, e.g. 4, 9-11.</span>')
    response = queue(name, ["render"], {"only": numbers.strip(), "continuity": continuity, "retry": retry is not None})
    response.headers["HX-Trigger"] = "job-started, refresh-chunks"
    return response


# Dismisses a word the check flagged on a chunk's kept take (or all of them) as recognition mishearing a fine take.
@app.post("/story/{name}/chunks/dismiss", response_class=HTMLResponse)
def dismiss_mismatch(name: str, number: int = Form(...), index: int | None = Form(None), mismatch: str = Form("")):
    story = open_story(name)
    try:
        dropped = dismiss_mismatches(story, current_audio(story, number), index, mismatch)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{escape(str(e))}</span>')
    response = HTMLResponse(f'<span class="note ok">Dismissed “{escape("; ".join(dropped))}” on chunk {number}.</span>')
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# Accepts a broken chunk's kept take as it is, whatever the checks found.
@app.post("/story/{name}/chunks/accept", response_class=HTMLResponse)
def accept_chunk(name: str, number: int = Form(...)):
    story = open_story(name)
    try:
        accept_take(story, current_audio(story, number))
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{escape(str(e))}</span>')
    response = HTMLResponse(f'<span class="note ok">Accepted chunk {number} as it is.</span>')
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# The audio a chunk (numbered from 1) has for its text as it is now, refusing a number out of range or a chunk without it.
def current_audio(story: Story, number: int) -> Path:
    chunks = views.chunks_of(story)
    if not 1 <= number <= len(chunks):
        raise ValueError(f"No chunk {number}; there are {len(chunks)}. Refresh the chunk list.")
    state, path = views.story_chunk_states(story, chunks, views.cast_of(story))[number - 1]
    if not path or state not in ("current", "broken"):
        raise ValueError(f"Chunk {number} has no current audio to check. Render it first.")
    return path


# Adds a word the check flagged as a sound-alike, re-checks broken chunks under it, and refreshes the Pronunciations card.
@app.post("/story/{name}/chunks/sounds-like", response_class=HTMLResponse)
def quick_sound_alike(name: str, mismatch: str = Form(...)):
    story = open_story(name)
    try:
        group = add_sound_alike(story, mismatch)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{escape(str(e))}</span>')
    changed = recheck_takes(story, views.broken_takes(story))
    card = templates.get_template("_pronunciations.html").render(name=name, oob=True, **pronunciation_fields(story.pronunciations()))
    note = f"Sounds like now has “{escape(format_sound_alikes([group]))}”; {changed} broken chunks changed."
    response = HTMLResponse(f'<span class="note ok">{note}</span>{card}')
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# Reviews every broken chunk's kept take again under today's checks, without generating or transcribing anything.
@app.post("/story/{name}/chunks/recheck", response_class=HTMLResponse)
def recheck_broken(name: str):
    story = open_story(name)
    broken = views.broken_takes(story)
    changed = recheck_takes(story, broken)
    still = len(views.broken_takes(story))
    response = HTMLResponse(f'<span class="note ok">Re-checked {len(broken)} broken chunks: {len(broken) - still} pass now, '
                            f'{still} still broken ({changed} takes changed).</span>')
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# Chunks one paragraph again from its script, even when its script hasn't changed (to pick up a change to chunking
# itself); its chunks then show as outdated if their text changed.
@app.post("/story/{name}/chunks/rechunk", response_class=HTMLResponse)
def rechunk_paragraph(name: str, paragraph: int = Form(...)):
    story = open_story(name)
    if paragraph not in {row.paragraph for row in story.attributed()}:
        return HTMLResponse(f'<span class="note error">Paragraph {paragraph} has no script yet. Run attribute first.</span>')
    response = queue(name, ["chunk"], {"only": str(paragraph)})
    response.headers["HX-Trigger"] = "job-started, refresh-chunks"
    return response


# Renders every chunk that's broken right now again, with retries on whatever the story's setting.
@app.post("/story/{name}/chunks/rerender-broken", response_class=HTMLResponse)
def rerender_broken(name: str, continuity: str = Form("rolling")):
    story = open_story(name)
    broken = views.chunk_page(runner, story, "", 1)["broken"]
    if not broken:
        return HTMLResponse('<span class="note">No chunks are broken.</span>')
    return rerender_chunks(name, broken, continuity, "1")


# Turns retrying a take with a problem on or off for this story's renders.
@app.post("/story/{name}/render-options", response_class=HTMLResponse)
def save_render_options(name: str, retry: str | None = Form(None)):
    story = open_story(name)
    story.write_render_options(story.render_options().model_copy(update={"retry": retry is not None}))
    if retry is not None:
        return HTMLResponse('<span class="note ok">Saved. A take with a problem gets up to two more tries.</span>')
    return HTMLResponse('<span class="note ok">Saved. A take with a problem is kept and flagged broken; render it again by '
                        'number, or trim its pauses if that was the problem.</span>')


# Turns toning down exclamation marks on or off for this story's clean pass.
@app.post("/story/{name}/clean-options", response_class=HTMLResponse)
def save_clean_options(name: str, tone_exclamations: str | None = Form(None)):
    story = open_story(name)
    story.write_clean_options(CleanOptions(tone_exclamations=tone_exclamations is not None))
    redo = len(story.recleanable())
    if not redo:
        return HTMLResponse('<span class="note ok">Saved.</span>')
    return HTMLResponse(f'<span class="note ok">Saved. Run clean to rewrite the {redo} paragraph{"s" if redo != 1 else ""} '
                        'cleaned the other way; hand edits to them are replaced.</span>')


# Turns denoising this story's audio (chunk players, previews and the stitch) on or off.
@app.post("/story/{name}/output-options", response_class=HTMLResponse)
def save_output_options(name: str, denoise: str | None = Form(None)):
    story = open_story(name)
    story.write_render_options(story.render_options().model_copy(update={"denoise": denoise is not None}))
    return HTMLResponse('<span class="note ok">Saved. Chunk players and previews use it now; stitch again to hear it in '
                        'story.mp3. Rendered chunks stay as they are.</span>')


# Shortens the long pauses inside these chunks' audio in place, without rendering them again; no model needed.
@app.post("/story/{name}/chunks/trim-pauses", response_class=HTMLResponse)
def trim_pauses(name: str, numbers: str = Form("")):
    story = open_story(name)
    chunks = views.chunks_of(story)
    if story.unchunked():
        return HTMLResponse('<span class="note error">The script changed since chunking, so these chunk numbers may '
                            'point at other lines. Run chunk first, then pick the chunks again.</span>')
    try:
        indexes = parse_chunk_numbers(numbers, len(chunks)) if numbers.strip() else set()
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    states = views.story_chunk_states(story, chunks, views.cast_of(story))
    trimmed = {i: trim_chunk_pauses(story, path) for i in sorted(indexes)
               if (path := states[i][1]) and states[i][0] in ("current", "broken")}
    cut = {i: seconds for i, seconds in trimmed.items() if seconds}
    if not cut:
        return HTMLResponse('<span class="note">No long pauses to trim in those chunks.</span>')
    response = HTMLResponse(f'<span class="note ok">Trimmed {sum(cut.values()):.1f}s of pauses from chunks '
                            f'{format_chunk_numbers(set(cut))}. Stitch again to hear it in the story.</span>')
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# Sets a cast member's voice effect from this script line on, or removes their change here. Never renders again:
# chunks go through their effect as they're played and stitched. The page reloads, since every later line of theirs
# changes.
@app.post("/story/{name}/script/{span_id}/effect", response_class=HTMLResponse)
def save_voice_change(name: str, span_id: str, speaker: str = Form(...), effect: str = Form(NO_EFFECT),
                      strength: float = Form(1), glide: str = Form(""), remove: str | None = Form(None)):
    story = open_story(name)
    try:
        if remove is not None:
            remove_voice_change(story, span_id, speaker)
        else:
            set_voice_change(story, span_id, speaker, effect, strength, views.speakers_of(views.cast_of(story)), glide=glide)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    response = HTMLResponse("")
    response.headers["HX-Refresh"] = "true"
    return response


# Lays an effect over one spoken line, on top of its speaker's voice effect, or removes it; the page reloads to show it.
@app.post("/story/{name}/script/{span_id}/overlay", response_class=HTMLResponse)
def save_line_overlay(name: str, span_id: str, effect: str = Form(""), strength: float = Form(1), remove: str | None = Form(None)):
    story = open_story(name)
    try:
        if remove is not None:
            remove_line_overlay(story, span_id)
        else:
            set_line_overlay(story, span_id, effect, strength)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    response = HTMLResponse("")
    response.headers["HX-Refresh"] = "true"
    return response


# Stitches ranges of rendered chunks into their own mp3s, one per ;-separated group; no model needed.
@app.post("/story/{name}/output/parts", response_class=HTMLResponse)
def stitch(request: Request, name: str, ranges: str = Form("")):
    story = open_story(name)
    try:
        written = views.stitch_parts(story, ranges)
        note = ("ok", f"Wrote {', '.join(p.name for p in written)}.")
    except ValueError as e:
        note = ("error", str(e))
    return render_page(request, "_parts.html", name=name, note=note, parts=views.parts_of(story))


# Removes one category of a story's files (heard audio, previews, unused takes…), then redraws the breakdown. Waits
# for the story's jobs, which may be reading or writing those files.
@app.post("/story/{name}/storage/{key}/clear", response_class=HTMLResponse)
def clear_storage(request: Request, name: str, key: str):
    story = open_story(name)
    job = views.busy_with(runner, name)
    if job:
        note = ("error", f"Nothing cleared: a job on {name} ({job.current or ', '.join(job.step_names)}) may be using these "
                         "files. Clear them once it finishes.")
    else:
        try:
            note = ("ok", storage.clear(story, key))
        except ValueError as e:
            raise HTTPException(400, str(e))
    return render_page(request, "_storage.html", name=name, note=note, usage=storage.usage(story))


# The Pronunciations card's text boxes, as the story has them.
def pronunciation_fields(pronunciations: Pronunciations) -> dict[str, str]:
    return {"respellings": format_word_pairs(pronunciations.respellings), "sounds_like": format_sound_alikes(pronunciations.sounds_like)}


# Saves the story's respellings for TTS, whose chunks then show as outdated, and the sound-alikes the word check
# accepts; takes flagged for a word either list now accounts for are cleared.
@app.post("/story/{name}/pronunciations", response_class=HTMLResponse)
def save_pronunciations(request: Request, name: str, respellings: str = Form(""), sounds_like: str = Form("")):
    story = open_story(name)
    try:
        pronunciations = Pronunciations(respellings=parse_word_pairs(respellings), sounds_like=parse_sound_alikes(sounds_like))
    except ValueError as e:
        return render_page(request, "_pronunciations.html", name=name, respellings=respellings, sounds_like=sounds_like,
                           note=("error", str(e)))
    story.write_pronunciations(pronunciations)
    cleared = recheck_takes(story, views.broken_takes(story))
    note = ("ok", f"Saved {len(pronunciations.respellings)} respellings and {len(pronunciations.sounds_like)} sound-alikes. "
                  f"Chunks that use a respelling now show as outdated; re-render them."
                  + (f" Re-checked broken chunks: {cleared} changed." if cleared else ""))
    response = render_page(request, "_pronunciations.html", name=name, note=note, **pronunciation_fields(pronunciations))
    response.headers["HX-Trigger"] = "refresh-chunks"
    return response


# Queues attribute for just these paragraphs, leaving the rest of the script as it is.
@app.post("/story/{name}/reattribute", response_class=HTMLResponse)
def reattribute(name: str, paragraphs: str = Form("")):
    story = open_story(name)
    numbers = [row.paragraph for row in story.segments()]
    if not paragraphs.strip():
        return HTMLResponse('<span class="note error">Type the paragraph numbers to re-attribute, e.g. 3, 9-12.</span>')
    try:
        parse_numbers(paragraphs, min(numbers, default=0), max(numbers, default=0), "paragraph")
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    return queue(name, ["attribute"], {"only": paragraphs.strip()})


# Carries the named paragraphs' script onto their segments right here, with no model or job, and reloads the page.
@app.post("/story/{name}/carry", response_class=HTMLResponse)
def carry_paragraphs(name: str, paragraphs: str = Form("")):
    story = open_story(name)
    numbers = [row.paragraph for row in story.segments()]
    try:
        only = parse_numbers(paragraphs, min(numbers, default=0), max(numbers, default=0), "paragraph")
        carry_script(story, only)
    except (ValueError, StoryError) as e:
        return note_html("error", str(e))
    response = HTMLResponse("")
    response.headers["HX-Refresh"] = "true"
    return response


@app.post("/story/{name}/questions", response_class=HTMLResponse)
def answer(request: Request, name: str, qid: str = Form(...), choice: str = Form(""), text: str = Form(""), topic: str = Form("")):
    story = open_story(name)
    question = next((x for x in story.open_questions() if x.id == qid), None)
    if question is None:
        note = ("error", "That question is already answered.")
    else:
        try:
            effect = REVIEWS[question.kind].effects(StoryFiles(story), question).get(choice, "")
            answer_question(story, question, choice, text)
            settled = settle_questions(story)
            settled_note = f" It settled {settled} other question{'s' if settled != 1 else ''}." if settled else ""
            note = ("ok", f"Applied: {effect}.{settled_note}")
        except ValueError as e:
            note = ("error", str(e))
    return questions_list(request, story, note, topic)


# Deletes an outdated or irrelevant open question, or every open one on the topic shown when no qid is given; it stays
# in the history as discarded.
@app.post("/story/{name}/questions/delete", response_class=HTMLResponse)
def delete_questions(request: Request, name: str, qid: str = Form(""), topic: str = Form("")):
    story = open_story(name)
    doomed = [q for q in views.open_questions(story, topic) if not qid or q.id == qid]
    for question in doomed:
        story.record_question(question, "discarded")
    note = ("ok", f"Deleted {len(doomed)} question{'s' if len(doomed) != 1 else ''}.") if doomed else ("error", "That question is already closed.")
    return questions_list(request, story, note, topic)


def questions_context(story: Story, topic: str, within: ChapterRange | None = None) -> dict:
    if topic and topic not in views.QUESTION_TOPICS:
        raise HTTPException(404, f"No question topic “{topic}”. Use one of: {', '.join(views.QUESTION_TOPICS)}.")
    cards = [c for c in views.question_cards(story, topic) if not within or c["original"] in within.originals]
    return {"cards": cards, "answered": views.answered_questions(story),
            "topics": views.question_topics(story), "topic": topic, "total_open": len(story.open_questions())}


def questions_list(request: Request, story: Story, note: tuple[str, str], topic: str) -> HTMLResponse:
    return render_page(request, "_questions.html", name=story.name, note=note, **questions_context(story, topic))


def note_html(kind: str, text: str) -> HTMLResponse:
    return HTMLResponse(f'<span class="note {kind}">{escape(text)}</span>')


# Edits the chapter list from the Chapters tab: suggest it from breaks and headings, merge one into the one before, split
# one at a paragraph (start), rename, correct its summary.
@app.post("/story/{name}/chapters", response_class=HTMLResponse)
def edit_chapters(request: Request, name: str, action: str = Form(...), start: int = Form(0), title: str = Form(""),
                  blurb: str = Form(""), beats: str = Form("")):
    story = open_story(name)
    edits: dict[str, Callable[[], Chapters]] = {
        "suggest": lambda: suggest_chapters(split_paragraphs(story.original())),
        "merge": lambda: merge_with_previous(story.chapters(), start),
        "split": lambda: start_chapter(story.chapters(), start),
        "title": lambda: rename_chapter(story.chapters(), start, title),
        "summary": lambda: edit_summary(story.chapters(), start, blurb, beats),
    }
    note = None
    if action not in edits:
        note = ("error", f"Unknown chapter action “{action}”. Use one of: {', '.join(edits)}.")
    elif action == "suggest" and not story.has(ORIGINAL):
        note = ("error", f"{story.path(ORIGINAL)} is missing. Import the story again from the Stories page.")
    else:
        try:
            updated = edits[action]()
            if action == "suggest" and len(updated.chapters) == 1:
                note = ("error", "Found no break marks (***, ---) or chapter headings. Start chapters by hand from the Clean tab.")
            else:
                story.write_chapters(updated)
                note = ("ok", f"Found {len(updated.chapters)} chapters." if action == "suggest" else "Saved.")
        except ValueError as e:
            note = ("error", str(e))
    return render_page(request, "_chapters.html", name=name, note=note, **views.chapter_rows(story))


# The chapter list alone, for redrawing it as a job's results land (summaries, suggested chapters).
@app.get("/story/{name}/chapters/list", response_class=HTMLResponse)
def chapters_list(request: Request, name: str):
    return render_page(request, "_chapters.html", name=name, note=None, **views.chapter_rows(open_story(name)))


# Acts on the chapters the model suggested: add one (start), use them all in place of the chapters, or dismiss them.
@app.post("/story/{name}/chapters/suggested", response_class=HTMLResponse)
def suggested_chapters(request: Request, name: str, action: str = Form(...), start: int = Form(0)):
    story = open_story(name)
    suggestions = story.chapter_suggestions()
    note = None
    if suggestions is None:
        note = ("error", "There are no suggested chapters. Find chapters with llama first.")
    elif action == "dismiss":
        story.remove(CHAPTER_SUGGESTIONS)
        note = ("ok", "Dismissed the suggested chapters.")
    elif action == "use":
        story.write_chapters(use_suggestions(suggestions))
        note = ("ok", f"Using the {len(suggestions.suggestions)} suggested chapters.")
    elif action == "add":
        suggestion = next((s for s in suggestions.suggestions if s.start == start), None)
        try:
            if suggestion is None:
                raise ValueError(f"No suggested chapter starts at paragraph {start}. Refresh the Chapters tab.")
            story.write_chapters(add_suggested(story.chapters(), suggestion))
            note = ("ok", f"Added “{suggestion.title}”.")
        except ValueError as e:
            note = ("error", str(e))
    else:
        note = ("error", f"Unknown action “{action}”. Use add, use or dismiss.")
    return render_page(request, "_chapters.html", name=name, note=note, **views.chapter_rows(story))


# Starts a chapter at an original paragraph, from its card on the Clean tab.
@app.post("/story/{name}/chapters/start", response_class=HTMLResponse)
def start_chapter_here(name: str, start: int = Form(...)):
    story = open_story(name)
    try:
        story.write_chapters(start_chapter(story.chapters(), start))
    except ValueError as e:
        return note_html("error", str(e))
    number = next(r.number for r in views.chapter_ranges_of(story) if r.start == start)
    return note_html("ok", f"Chapter {number} starts here.")


# A chapter's range actions, each the story-wide action scoped to the chapter's paragraphs or chunks.
@app.post("/story/{name}/chapters/{number}/{action}", response_class=HTMLResponse)
def chapter_action(name: str, number: int, action: str, continuity: str = Form("rolling")):
    story = open_story(name)
    try:
        within = views.chapter_filter(story, number)
    except ValueError as e:
        return note_html("error", str(e))
    if within is None:
        return note_html("error", "Chapters are counted from 1. Pick one from the Chapters tab.")
    chunks = views.chunks_of(story)
    mine = {i for i, c in enumerate(chunks) if c.paragraph in within.segments}
    if action in ("attribute", "chunk"):
        if not within.segments:
            return note_html("error", f"{within.title} has no segments yet. Run clean and segment first.")
        return queue(name, [action], {"only": format_numbers(set(within.segments))})
    if action == "summarize":
        if not within.segments or not within.segments <= {r.paragraph for r in story.attributed()}:
            return note_html("error", f"Not every paragraph of {within.title} is attributed yet. Attribute it first.")
        return queue(name, ["summarize"], {"only": str(number)})
    if action == "render":
        states = views.story_chunk_states(story, chunks, views.cast_of(story))
        not_current = {i for i in mine if states[i][0] != "current"}
        if not not_current:
            return note_html("ok", f"Every chunk in {within.title} already has current audio.")
        return rerender_chunks(name, format_chunk_numbers(not_current), continuity, None)
    if action == "stitch":
        if not mine:
            return note_html("error", f"{within.title} has no chunks yet. Run chunk first.")
        try:
            written = views.stitch_parts(story, format_chunk_numbers(mine))
        except ValueError as e:
            return note_html("error", str(e))
        return note_html("ok", f"Wrote {', '.join(p.name for p in written)}.")
    return note_html("error", f"Unknown chapter action “{action}”. Use attribute, chunk, render, stitch or summarize.")


@app.get("/stories", response_class=HTMLResponse)
def stories_page(request: Request, error: str = ""):
    return render_page(request, "stories.html", name=None, stories=views.story_rows(root()), error=error)


# Copies an uploaded story file into a new work folder as its original.txt, then opens the story's Run tab.
@app.post("/stories", response_class=HTMLResponse)
async def import_upload(request: Request, file: UploadFile = File(...), name: str = Form(""),
                        fix_encoding: bool = Form(False)):
    try:
        text = (await file.read()).decode("utf-8-sig")
        story = import_story(root(), name.strip() or Path(file.filename or "").stem, text, fix_encoding)
    except UnicodeDecodeError:
        error = f"{file.filename} isn't UTF-8 text. Save it as UTF-8 (plain .txt) and import it again."
    except ValueError as e:
        error = str(e)
    else:
        return RedirectResponse(f"/story/{quote(story.name)}/run", status_code=303)
    return stories_page(request, error)


# The status chips above a story's tabs, redrawn by app.js after any change made on the page.
@app.get("/chips/{name}", response_class=HTMLResponse)
def status_chips(request: Request, name: str):
    return render_page(request, "_status_chips.html", chips=story_chips(open_story(name)))


@app.get("/banner", response_class=HTMLResponse)
def banner(request: Request):
    return render_page(request, "_banner.html", banner=views.job_banner(runner))


@app.get("/job", response_class=HTMLResponse)
def job(request: Request):
    return render_page(request, "_job.html", panel=views.job_panel(runner))


@app.get("/jobs/{job_id}/log", response_class=HTMLResponse)
def job_log(request: Request, job_id: int):
    log = views.job_log(runner, job_id)
    if log is None:
        raise HTTPException(404, f"Job {job_id} is no longer kept. Its log is still in the logs folder it ran in.")
    return render_page(request, "_job_log.html", **log)


@app.post("/jobs/{job_id}/dismiss", response_class=HTMLResponse)
def dismiss_job(request: Request, job_id: int):
    runner.dismiss(job_id)
    return render_page(request, "_banner.html", banner=views.job_banner(runner))


@app.post("/jobs/{job_id}/stop", response_class=HTMLResponse)
def stop(request: Request, job_id: int):
    note = runner.stop(job_id)
    response = render_page(request, "_job.html", panel=views.job_panel(runner), note=note)
    response.headers["HX-Trigger"] = "job-started"
    return response


@app.get("/services", response_class=HTMLResponse)
def services_page(request: Request, story: str = ""):
    return render_page(request, "services.html", name=story or None,
                       services=[service_view(name) for name in SERVICES])


SERVICE_LABELS = {"llama": "llama", "writer": "writer", "chatterbox": "TTS (chatterbox)"}
assert set(SERVICE_LABELS) == set(SERVICES), "Give every service in services.SERVICES a label in SERVICE_LABELS."


# The nav's Services chip: an icon for each service that's up or starting, polled by base.html.
@app.get("/nav/services", response_class=HTMLResponse)
def service_icons(request: Request):
    states = {name: services.service(name).status() for name in SERVICES}
    return render_page(request, "_service_icons.html", states=states, service_labels=SERVICE_LABELS)


CONTEXT_SETTINGS = {"llama": "llm_context", "writer": "writer_context"}
CONTEXT_SIZES = (4096, 8192, 12288, 16384, 24576, 32768, 49152, 65536)


# A llama-server's context size and the sizes the dropdown offers (its own included); nothing for other services.
def context_choice(name: str) -> dict:
    field = CONTEXT_SETTINGS.get(name)
    if field is None:
        return {"context": None, "context_sizes": []}
    current = getattr(settings(), field)
    return {"context": current, "context_sizes": sorted({*CONTEXT_SIZES, current})}


def service_view(name: str) -> dict:
    service = services.service(name)
    process = service.process()
    status = service.status()
    starting_for = views.duration(time.time() - service.pid_path.stat().st_mtime) if status == "starting" else None
    return {"name": name, "status": status, "url": service.url, "log_path": service.log_path,
            "log": service.log_tail(200), "holders": services.holders[name], "starting_for": starting_for,
            "pid": process[0] if process else None, "started_here": process[1] if process else False,
            **context_choice(name)}


# Saves a llama-server's context size from the Services page; it takes effect the next time the service starts.
@app.post("/services/{name}/context", response_class=HTMLResponse)
def change_context(request: Request, name: str, context: int = Form(...)):
    field = CONTEXT_SETTINGS.get(name)
    if field is None:
        raise HTTPException(404, f"{name} has no context size. Pick one of: {', '.join(CONTEXT_SETTINGS)}.")
    if context not in context_choice(name)["context_sizes"]:
        raise HTTPException(400, f"Pick a context size from the list: {', '.join(map(str, CONTEXT_SIZES))}.")
    save_settings(replace(settings(), **{field: context}))
    view = service_view(name)
    note = (f"Saved {context} tokens; {name} keeps its old context until you restart {name}."
            if view["status"] != "stopped" else f"Saved; {name} starts with {context} tokens of context.")
    return render_page(request, "_service.html", service=view, note=note)


@app.get("/services/{name}", response_class=HTMLResponse)
def service_panel(request: Request, name: str):
    if name not in SERVICES:
        raise HTTPException(404, f"No service “{name}”.")
    return render_page(request, "_service.html", service=service_view(name), note=None)


# Starts a stopped service or stops a running one; stopping is refused while a job or preview uses it.
@app.post("/services/{name}/toggle", response_class=HTMLResponse)
def toggle_service(request: Request, name: str):
    if name not in SERVICES:
        raise HTTPException(404, f"No service “{name}”.")
    try:
        note = services.start(name) if services.service(name).status() == "stopped" else services.stop(name)
    except (ServiceBusy, ValueError, RuntimeError, OSError) as e:
        note = f"Couldn't change {name}: {e}"
    services.service(name).note(note)
    return render_page(request, "_service.html", service=service_view(name), note=note)


@app.get("/profiling", response_class=HTMLResponse)
def profiling(request: Request, order: str = "newest"):
    order = "slowest" if order == "slowest" else "newest"
    return render_page(request, "profiling.html", name=None, enabled=profiler.enabled, order=order,
                       reports=profiler.reports(order), directory=profiler.directory, slow_ms=round(SLOW_REQUEST_SECONDS * 1000))


# Turns profiling on or off, then goes back to the page, so reloading it doesn't send the toggle again.
@app.post("/profiling/toggle")
def toggle_profiling():
    if profiler.enabled:
        profiler.stop()
    else:
        profiler.start()
    return RedirectResponse("/profiling", status_code=303)


# A saved report: pyinstrument's own page, with its call tree and timeline.
@app.get("/profiling/{report}", response_class=HTMLResponse)
def profile_report(report: str):
    match = next((r for r in profiler.reports() if r.path.name == report), None)
    if match is None:
        raise HTTPException(404, f"No profile report “{report}”.")
    return HTMLResponse(match.path.read_text(encoding="utf-8"))


# Every story's and voice's database, with its size and how many records name a file that's gone.
@app.get("/debug/db", response_class=HTMLResponse)
def databases_page(request: Request):
    folders = db_views.record_folders(root(), Path(settings().voices))
    return render_page(request, "databases.html", name=None,
                       databases=[db_views.database_summary(kind, folder) for kind, folder in folders])


def record_folder(kind: str, name: str) -> RecordFolder:
    if kind not in db_views.FOLDER_KINDS:
        raise HTTPException(404, f"No database kind “{kind}”. Use {' or '.join(db_views.FOLDER_KINDS)}.")
    return open_story(name) if kind == "story" else open_lab(name)


# One database: its collections, one collection's rows a page at a time, a read-only query, and its orphaned records.
@app.get("/debug/db/{kind}/{name}", response_class=HTMLResponse)
def database_page(request: Request, kind: str, name: str, collection: str = "", offset: int = 0, sql: str = ""):
    folder = record_folder(kind, name)
    result, error = None, ""
    try:
        result = folder.database.inspect(sql) if sql.strip() else None
    except ValueError as e:
        error = str(e)
    rows = db_views.collection_rows(folder, collection, offset) if collection else []
    return render_page(request, "database.html", name=None, kind=kind, folder=folder, summary=db_views.database_summary(kind, folder),
                       collections=db_views.collections(folder), orphans=folder.orphans(), collection=collection, offset=max(offset, 0),
                       page_rows=db_views.PAGE_ROWS, rows=rows, sql=sql, result=result, error=error, examples=db_views.EXAMPLE_QUERIES)


# Removes the records that name a file deleted by hand, then goes back to the database's page.
@app.post("/debug/db/{kind}/{name}/orphans")
def clear_orphans(kind: str, name: str):
    folder = record_folder(kind, name)
    folder.clear_orphans()
    return RedirectResponse(f"/debug/db/{kind}/{quote(name)}", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, story: str = ""):
    return render_page(request, "settings.html", name=story or None,
                       settings=settings(), labels=SETTING_LABELS, problems=[], saved=False)


@app.post("/settings", response_class=HTMLResponse)
async def store_settings(request: Request):
    form = await request.form()
    values = {field: str(form.get(field, "")) for field in SETTING_LABELS}
    try:
        candidate = settings_from_form(values)
        problems = settings_problems(candidate)
    except ValueError as e:
        candidate, problems = settings(), [str(e)]
    if not problems:
        save_settings(candidate)
    return render_page(request, "settings.html", name=None, settings=candidate,
                       labels=SETTING_LABELS, problems=problems, saved=not problems, settings_path=SETTINGS_PATH)


# Serves audio only from the work and voice folders, what's symlinked directly into them, and the Effects page's
# previews and built-in sample, never anything else on disk.
@app.get("/media")
def media(p: str):
    current = settings()
    path = Path(p).resolve()
    roots = [Path(current.work_root), Path(current.voices)]
    linked = [entry.resolve() for root in roots if root.is_dir() for entry in root.iterdir() if entry.is_symlink()]
    allowed = [*(root.resolve() for root in roots), *linked, effects_views.PREVIEW_DIR.resolve(),
               effects_views.SAMPLE_CLIP.parent.resolve()]
    if not any(path.is_relative_to(folder) for folder in allowed) or not path.is_file():
        raise HTTPException(404, "Not a file in the work or voice folders.")
    return FileResponse(path)


# Voice effects: named chains of audio transforms every story can put a speaker through, built and tried here.
def effect_editor(request: Request, draft: VoiceEffect, original: str, note: tuple[str, str] | None = None,
                  template: str = "_effect_editor.html", sample: str = "", strength: float = 1, glide: bool = False,
                  strength_end: float = 0) -> HTMLResponse:
    library = load_library()
    saved = effect_named(library, original) if original else None
    dirty = draft != saved if saved else template != "effects.html"
    return render_page(request, template, name=None, effects=library.effects, draft=draft, original=original, note=note, dirty=dirty,
                       transforms=TRANSFORMS, samples=effects_views.sample_clips(Path(settings().voices)), sample=sample,
                       strength=strength, glide=glide, strength_end=strength_end, library_path=effects_path(), max_strength=MAX_STRENGTH,
                       users=effects_views.effect_users(Path(settings().work_root), original) if original else [])


# The Effects page: every effect in the library, and the editor open on one (edit), a copy of one (copy) or a new one.
@app.get("/effects", response_class=HTMLResponse)
def effects_page(request: Request, edit: str = "", copy: str = ""):
    library = load_library()
    chosen = effect_named(library, edit or copy) or (library.effects[0] if library.effects and not copy else None)
    if copy and chosen:
        return effect_editor(request, chosen.model_copy(update={"name": f"{chosen.name} copy"}), "", template="effects.html")
    if chosen is None:
        return effect_editor(request, effects_views.NEW_EFFECT, "", template="effects.html")
    return effect_editor(request, chosen, chosen.name, template="effects.html")


@app.get("/effects/new", response_class=HTMLResponse)
def new_effect(request: Request):
    return effect_editor(request, effects_views.NEW_EFFECT, "", template="effects.html")


# One edit to the draft in the editor (a step added, moved, removed or changed to another transform); nothing is saved.
@app.post("/effects/editor", response_class=HTMLResponse)
async def edit_effect_draft(request: Request):
    form = await request.form()
    original = str(form.get("original", ""))
    action = str(form.get("action", ""))
    if action == "add":
        action = f"add:{form.get('add_transform', '')}"
    try:
        draft = effects_views.draft_from_form(form)
        strength, strength_end = trial_strengths(form)
        return effect_editor(request, effects_views.edited(draft, action), original, sample=str(form.get("sample", "")),
                             strength=strength, glide=strength_end is not None, strength_end=form_number(form, "strength_end", 0))
    except ValueError as e:
        return HTMLResponse(f'<p class="note error">{e}</p>', status_code=422)


def form_number(form, key: str, default: float) -> float:
    text = str(form.get(key) or "").strip()
    try:
        return float(text) if text else default
    except ValueError:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be a number, not “{text}”.")


# The strength the Effects page tries a draft at, and the one it glides to when glide is ticked (else None).
def trial_strengths(form) -> tuple[float, float | None]:
    return form_number(form, "strength", 1), form_number(form, "strength_end", 0) if form.get("glide") == "1" else None


# The draft as it stands, tried on a voice library clip at a strength, or gliding between two; nothing is saved.
@app.post("/effects/preview", response_class=HTMLResponse)
async def preview_effect_draft(request: Request):
    form = await request.form()
    try:
        draft = effects_views.draft_from_form(form)
        strength, strength_end = trial_strengths(form)
        heard = effects_views.preview_effect(draft, strength, Path(str(form.get("sample", ""))), Path(settings().voices),
                                             strength_end)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    return HTMLResponse(f'<audio controls autoplay src="{media_url(heard)}" data-keep="{escape(str(form.get("sample", "")))}"></audio>')


# Saves the draft over the effect it was opened on (or as a new one), refusing a rename while stories use the old name.
@app.post("/effects/save", response_class=HTMLResponse)
async def save_effect_draft(request: Request):
    form = await request.form()
    original = str(form.get("original", ""))
    try:
        draft = effects_views.draft_from_form(form)
    except ValueError as e:
        return HTMLResponse(f'<p class="note error">{e}</p>', status_code=422)
    try:
        users = effects_views.effect_users(Path(settings().work_root), original) if original and draft.name != original else []
        if users:
            raise ValueError(f"{original} is in use ({'; '.join(users)}), so it can't be renamed. Save it under its name, "
                             "or make a copy with the new name.")
        save_library(save_effect(load_library(), draft, original))
    except ValueError as e:
        return effect_editor(request, draft, original, ("error", str(e)))
    response = HTMLResponse("")
    response.headers["HX-Redirect"] = f"/effects?edit={quote(draft.name)}"
    return response


# Deletes an effect no story uses; one in use names where, so its changes can be moved to another effect first.
@app.post("/effects/delete", response_class=HTMLResponse)
def delete_effect_page(effect: str = Form(...)):
    users = effects_views.effect_users(Path(settings().work_root), effect)
    if users:
        return HTMLResponse(f'<span class="note error">{effect} is in use ({"; ".join(users)}). Change those to another '
                            "effect first.</span>")
    try:
        save_library(delete_effect(load_library(), effect))
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    response = HTMLResponse("")
    response.headers["HX-Redirect"] = "/effects"
    return response


# Voice lab: import a long recording, find and select the stretches worth keeping, and save them as delivery clips.
def open_lab(voice: str) -> VoiceLab:
    library = Path(settings().voices)
    if voice not in lab_views.lab_voices(library):
        raise HTTPException(404, f"No voice “{voice}” in {library}. Create it on the Voices page.")
    return VoiceLab(library / voice)


def lab_context(lab: VoiceLab) -> dict:
    return {
        "voice": lab.name, "lab": lab, "has_default": lab.path("default.wav").is_file(),
        "sources": lab_views.source_rows(lab, runner), "coverage": lab_views.coverage(lab),
        "cards": lab_views.delivery_cards(lab),
        "clip_file": lab_views.clip_file, "clock": lab_views.clock, "delivery_colors": lab_views.DELIVERY_COLORS,
        "eq_presets": EQ_PRESET_NOTES, "busy": in_progress(runner, lab),
    }


# The source the editor shows: the one asked for, else the first that's been analysed, else the first.
def editor_context(lab: VoiceLab, source_id: str = "", at: float | None = None, until: float | None = None,
                   segment: str = "", sort: str = "time") -> dict:
    sources = lab.sources()
    chosen = next((s for s in sources if s.id == source_id), None) or next(
        (s for s in sources if lab.analysed(s.id)), sources[0] if sources else None)
    if chosen is None or not lab.peaks(chosen.id).exists():
        return {"source": chosen, "editor": None, "segments": []}
    return {"source": chosen, "segments": lab_views.segment_rows(lab, chosen.id, sort), "segment_sorts": lab_views.SEGMENT_SORTS,
            "editor": {
                "audio": media_url(lab.audio(chosen.id)), "peaks": media_url(lab.peaks(chosen.id)),
                "regions": lab_views.segment_json(lab, chosen.id),
                "segments_url": f"/voices/{quote(lab.name)}/sources/{chosen.id}/segments",
                "focus": [at, until] if at is not None and until is not None else None, "segment": segment or None,
            }}


@app.get("/voices", response_class=HTMLResponse)
def voices_page(request: Request, error: str = ""):
    library = Path(settings().voices)
    voices = [{"name": v, "covered": sum((library / v / lab_views.clip_file(d)).is_file() for d in DELIVERIES),
               "has_default": (library / v / "default.wav").is_file(), "profile": VoiceLab(library / v).profile(),
               "created": views.day(VoiceLab(library / v).created()), "updated": views.day(VoiceLab(library / v).updated())}
              for v in lab_views.lab_voices(library)]
    return render_page(request, "voices.html", name=None, voices=voices,
                       library=library, deliveries=DELIVERIES, error=error)


# Starts a voice's lab from one long recording, its only source: makes the folder (or uses a library voice's that has no
# recording yet), keeps the recording and queues decoding.
@app.post("/voices", response_class=HTMLResponse)
async def create_voice(request: Request, file: UploadFile = File(...), name: str = Form("")):
    library = Path(settings().voices)
    raw = name.strip() or Path(file.filename or "").stem
    try:
        if not any(ch.isalnum() for ch in raw):
            raise ValueError("Give the voice a name with at least one letter or digit.")
        voice = slug(raw)
        lab = VoiceLab(library / voice)
        if lab.sources():
            raise ValueError(f"There's already a voice called {voice} with a recording. Pick another name.")
        source = lab.add_source(file.filename or "recording", await file.read())
    except ValueError as e:
        return voices_page(request, error=str(e))
    submit_prepare(runner, lab, source.id)
    return RedirectResponse(f"/voices/{quote(voice)}", status_code=303)


@app.get("/voices/{voice}", response_class=HTMLResponse)
def lab_page(request: Request, voice: str, source: str = "", at: float | None = None, until: float | None = None,
             segment: str = ""):
    lab = open_lab(voice)
    return render_page(request, "lab.html", name=None, **lab_context(lab),
                       **editor_context(lab, source, at, until, segment), segment_sort="time", warnings=lab.skipped)


# Saves a voice's rating and description as you change them; only a refused rating shows anything.
@app.post("/voices/{voice}/profile", response_class=HTMLResponse)
def lab_profile(voice: str, rating: str = Form(""), description: str = Form("")):
    try:
        lab_views.save_profile(open_lab(voice), rating, description)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    return HTMLResponse("")


# Decodes and analyses the source again after its job stopped or failed.
@app.post("/voices/{voice}/sources/{source}/prepare", response_class=HTMLResponse)
def lab_prepare(request: Request, voice: str, source: str):
    lab = open_lab(voice)
    lab.source(source)
    submit_prepare(runner, lab, source)
    return render_page(request, "_lab_editor.html", **lab_context(lab), **editor_context(lab, source))


@app.get("/voices/{voice}/editor", response_class=HTMLResponse)
def lab_editor(request: Request, voice: str, source: str = ""):
    lab = open_lab(voice)
    return render_page(request, "_lab_editor.html", **lab_context(lab), **editor_context(lab, source))


# The waveform's filter chips, with counts, refreshed whenever segments change.
@app.get("/voices/{voice}/sources/{source}/chips", response_class=HTMLResponse)
def lab_chips(request: Request, voice: str, source: str):
    lab = open_lab(voice)
    return render_page(request, "_lab_chips.html", **lab_context(lab), **editor_context(lab, source))


# Files a segment from the review list under a delivery.
@app.post("/voices/{voice}/segments/{segment_id}/add", response_class=HTMLResponse)
def lab_add(voice: str, segment_id: str, delivery: str = Form(...)):
    lab = open_lab(voice)
    try:
        segment = lab_views.assign_segment(lab, segment_id, delivery)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    response = HTMLResponse(f'<span class="note ok">Added {segment.label} to {delivery}.</span>')
    response.headers["HX-Trigger"] = "lab-changed, segments-changed"
    return response


# Every segment with its state, so the waveform can recolour segments after they change elsewhere; JSON, for lab.js.
@app.get("/voices/{voice}/sources/{source}/segments.json")
def lab_segment_states(voice: str, source: str):
    return lab_views.segment_json(open_lab(voice), source)


@app.get("/voices/{voice}/sources/{source}/segments", response_class=HTMLResponse)
def lab_segments(request: Request, voice: str, source: str, sort: str = "time"):
    lab = open_lab(voice)
    return render_page(request, "_lab_segments.html", **lab_context(lab), **editor_context(lab, source, sort=sort), segment_sort=sort)


# Saves a segment the editor drew or moved (no segment id: a new one) and returns it for the waveform; JSON, for lab.js.
@app.post("/voices/{voice}/sources/{source}/segments")
def lab_save_segment(voice: str, source: str, start: float = Form(...), end: float = Form(...), segment: str = Form("")):
    return segment_json_reply(lambda lab: lab_views.save_segment(lab, source, segment, start, end), voice)


# The editor's actions on one segment: delete, reject (or restore), listened, refresh; JSON, for lab.js.
@app.post("/voices/{voice}/sources/{source}/segments/{segment_id}/{action}")
def lab_segment_action(voice: str, source: str, segment_id: str, action: str, rejected: bool = Form(True)):
    actions = {
        "delete": lambda lab: lab_views.delete_segment(lab, segment_id),
        "reject": lambda lab: lab_views.reject_segment(lab, segment_id, rejected),
        "listened": lambda lab: lab_views.mark_listened(lab, segment_id),
        "refresh": lambda lab: lab_views.refresh_segment(lab, segment_id),
    }
    if action not in actions or not segment_id.startswith(f"{source}r"):
        raise HTTPException(404, f"No {action} for segment {segment_id} of {source}. Refresh the page.")
    return segment_json_reply(actions[action], voice)


def segment_json_reply(change, voice: str):
    try:
        segment = change(open_lab(voice))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return segment.model_dump() if segment else {}


def deliveries_section(request: Request, lab: VoiceLab, note: tuple[str, str] | None = None) -> HTMLResponse:
    response = render_page(request, "_lab_deliveries.html", note=note, **lab_context(lab))
    response.headers["HX-Trigger"] = "segments-changed"
    return response


@app.get("/voices/{voice}/deliveries", response_class=HTMLResponse)
def lab_deliveries(request: Request, voice: str):
    return render_page(request, "_lab_deliveries.html", note=None, **lab_context(open_lab(voice)))


# Changes a segment's row in one delivery's card (card): save (name, enabled there, the other deliveries it's in, or a
# move to another delivery), up or down in that delivery's order, or remove from it (out of every delivery, it's back in
# the review list). The row always sends others, with an empty first value, so none ticked reads as none.
@app.post("/voices/{voice}/segments/{segment_id}", response_class=HTMLResponse)
def lab_update(request: Request, voice: str, segment_id: str, card: str = Form(...), action: str = Form("save"),
               name: str = Form(""), enabled: bool = Form(False), delivery: str = Form(""),
               others: list[str] | None = Form(None)):
    lab = open_lab(voice)
    note = None
    try:
        if action in ("up", "down"):
            lab_views.move_segment(lab, segment_id, card, -1 if action == "up" else 1)
        elif action == "remove":
            lab_views.remove_segment(lab, segment_id, card)
        else:
            lab_views.change_segment(lab, segment_id, card, name, enabled, moved_to=delivery, others=others)
    except ValueError as e:
        note = ("error", str(e))
    return deliveries_section(request, lab, note)


def open_delivery(delivery: str) -> str:
    if not lab_views.as_delivery(delivery):
        raise HTTPException(404, f"No delivery “{delivery}”. Use one of {', '.join(DELIVERIES)}.")
    return delivery


# The unsaved draft of a delivery's clip, its enabled segments joined with its EQ, made when it's first played.
@app.get("/voices/{voice}/deliveries/{delivery}/draft.wav")
def lab_draft(voice: str, delivery: str):
    try:
        return FileResponse(lab_views.finished_clip(open_lab(voice), open_delivery(delivery)), media_type="audio/wav")
    except ValueError as e:
        raise HTTPException(404, str(e))


# Sets the EQ a delivery's clip is saved (and previewed) with: a preset, or the bands' values (Eq's fields).
@app.post("/voices/{voice}/deliveries/{delivery}/eq", response_class=HTMLResponse)
async def lab_delivery_eq(request: Request, voice: str, delivery: str):
    lab = open_lab(voice)
    form = await request.form()
    bands = {name: form[name] for name in Eq.model_fields if name in form}
    note = None
    try:
        lab_views.choose_eq(lab, open_delivery(delivery), str(form.get("preset", "")), bands)
    except ValueError as e:
        note = ("error", str(e))
    return deliveries_section(request, lab, note)


# Disables a delivery for rendering, so stories use its nearest neighbour's clip instead, or enables it again.
@app.post("/voices/{voice}/deliveries/{delivery}/disabled", response_class=HTMLResponse)
def lab_delivery_disabled(request: Request, voice: str, delivery: str, disabled: bool = Form(False)):
    lab = open_lab(voice)
    note = None
    try:
        lab_views.set_delivery_disabled(lab, open_delivery(delivery), disabled)
    except ValueError as e:
        note = ("error", str(e))
    return deliveries_section(request, lab, note)


# Turns trimming a delivery's segments' silences on or off.
@app.post("/voices/{voice}/deliveries/{delivery}/trim", response_class=HTMLResponse)
def lab_delivery_trim(request: Request, voice: str, delivery: str, trim: bool = Form(False)):
    lab = open_lab(voice)
    lab_views.set_trim(lab, open_delivery(delivery), trim)
    return deliveries_section(request, lab)


# Sets the level of the hiss laid under a delivery's joined clip; blank turns it off.
@app.post("/voices/{voice}/deliveries/{delivery}/hiss", response_class=HTMLResponse)
def lab_delivery_hiss(request: Request, voice: str, delivery: str, hiss_db: str = Form("")):
    lab = open_lab(voice)
    note = None
    try:
        lab_views.set_hiss(lab, open_delivery(delivery), hiss_db)
    except ValueError as e:
        note = ("error", str(e))
    return deliveries_section(request, lab, note)


# Speaks a line from every trim × EQ combination of a delivery's segments, to compare them side by side.
@app.post("/voices/{voice}/deliveries/{delivery}/compare", response_class=HTMLResponse)
def lab_compare(request: Request, voice: str, delivery: str, line: str = Form("")):
    lab = open_lab(voice)
    error = None
    try:
        with services.lease("chatterbox", f"A trim × EQ comparison of {voice}'s {delivery}"):
            grid = lab_views.compare_delivery(lab, open_delivery(delivery), line, settings().tts_url)
    except (ServiceBusy, ValueError, RuntimeError) as e:
        error, grid = str(e), lab_views.compare_grid(lab, delivery)
    return render_page(request, "_lab_compare.html", voice=voice, d=delivery, compare=grid, error=error)


# Sets a delivery's trim and EQ from a compare cell (use), or copies its trim and EQ to every delivery (everywhere).
@app.post("/voices/{voice}/deliveries/{delivery}/compare/{action}", response_class=HTMLResponse)
def lab_compare_choose(request: Request, voice: str, delivery: str, action: str, trim: bool = Form(False), eq: str = Form("")):
    lab = open_lab(voice)
    note = None
    try:
        if action == "use":
            lab_views.choose_prompt(lab, open_delivery(delivery), trim, eq)
        elif action == "everywhere":
            lab_views.apply_everywhere(lab, open_delivery(delivery))
            note = ("ok", f"Every delivery now uses {delivery}'s trim and EQ. Save each to bake it in.")
        else:
            raise HTTPException(404, f"No {action} for a comparison. Use use or everywhere.")
    except ValueError as e:
        note = ("error", str(e))
    return deliveries_section(request, lab, note)


# Deletes one of a delivery's spoken previews; the page removes just that row, so other previews keep playing.
@app.post("/voices/{voice}/deliveries/{delivery}/previews/{file}/delete")
def lab_delete_preview(voice: str, delivery: str, file: str):
    try:
        lab_views.delete_preview(open_lab(voice), open_delivery(delivery), file)
    except ValueError as e:
        return Response(str(e), status_code=404)
    return Response(status_code=200)


# Saves a delivery's notes as you type; nothing on the page changes.
@app.post("/voices/{voice}/deliveries/{delivery}/notes")
def lab_delivery_notes(voice: str, delivery: str, notes: str = Form("")):
    lab_views.save_notes(open_lab(voice), open_delivery(delivery), notes)
    return Response(status_code=204)


# Transcribes a delivery's saved clip, the whole joined reference, in a job.
@app.post("/voices/{voice}/deliveries/{delivery}/transcribe", response_class=HTMLResponse)
def lab_transcribe_clip(voice: str, delivery: str):
    lab = open_lab(voice)
    if open_delivery(delivery) not in lab.delivery_clips():
        return HTMLResponse(f'<span class="note error">{delivery} has no saved clip yet. Save it first.</span>')
    job = submit_transcribe_clip(runner, lab, delivery)
    response = HTMLResponse(f'<span class="note ok">Queued {job.label}.</span>')
    response.headers["HX-Trigger"] = "job-started"
    return response


# Saves a delivery's bundle as its clip in the voice folder.
@app.post("/voices/{voice}/deliveries/{delivery}/save", response_class=HTMLResponse)
def lab_save_delivery(request: Request, voice: str, delivery: str):
    lab = open_lab(voice)
    try:
        record = lab_views.save_delivery(lab, open_delivery(delivery))
        note = ("ok", f"Saved {record.file} from {len(record.parts)} segments.")
    except ValueError as e:
        note = ("error", str(e))
    response = deliveries_section(request, lab, note)
    response.headers["HX-Trigger"] = "segments-changed, lab-changed"
    return response


@app.post("/voices/{voice}/segments/{segment_id}/transcribe", response_class=HTMLResponse)
def lab_transcribe(voice: str, segment_id: str):
    lab = open_lab(voice)
    try:
        lab.segment(segment_id)
    except ValueError as e:
        return HTMLResponse(f'<span class="note error">{e}</span>')
    job = submit_transcribe(runner, lab, [segment_id])
    response = HTMLResponse(f'<span class="note ok">Queued {job.label}.</span>')
    response.headers["HX-Trigger"] = "job-started"
    return response


# Speaks every delivery long enough to be a reference that has no preview of its current prompt, in one job.
@app.post("/voices/{voice}/speak-deliveries", response_class=HTMLResponse)
def lab_speak_deliveries(request: Request, voice: str):
    lab = open_lab(voice)
    pending = lab_views.unspoken(lab, in_progress(runner, lab))
    note = ("ok", f"Queued {', '.join(pending)} to speak.") if pending else ("ok", "Every delivery long enough to speak has a current preview.")
    if pending:
        submit_speak(runner, lab, pending)
    response = render_page(request, "_lab_deliveries.html", note=note, **lab_context(lab))
    response.headers["HX-Trigger"] = "job-started"
    return response


# Transcribes every segment in a delivery that has no transcript or a stale one, in one job.
@app.post("/voices/{voice}/transcribe-deliveries", response_class=HTMLResponse)
def lab_transcribe_deliveries(request: Request, voice: str):
    lab = open_lab(voice)
    pending = lab_views.untranscribed(lab, in_progress(runner, lab))
    note = ("ok", f"Queued {len(pending)} segments to transcribe.") if pending else ("ok", "Every delivery segment has a transcript.")
    if pending:
        submit_transcribe(runner, lab, pending)
    response = render_page(request, "_lab_deliveries.html", note=note, **lab_context(lab))
    response.headers["HX-Trigger"] = "job-started"
    return response


# Speaks a test line in Turbo with a delivery's bundle as the reference clip.
@app.post("/voices/{voice}/deliveries/{delivery}/preview", response_class=HTMLResponse)
def lab_preview(request: Request, voice: str, delivery: str, line: str = Form("")):
    lab = open_lab(voice)
    preview: dict = {"line": line, "audio": None, "error": None}
    try:
        with services.lease("chatterbox", f"A preview of {voice}'s {delivery}"):
            preview["audio"] = lab_views.preview_delivery(lab, open_delivery(delivery), line, settings().tts_url)
    except (ServiceBusy, ValueError, RuntimeError) as e:
        preview["error"] = str(e)
    return render_page(request, "_lab_preview.html", voice=voice, delivery=delivery, preview=preview,
                       previews=lab_views.preview_rows(lab, delivery), clip_file=lab_views.clip_file)


def main():
    parser = argparse.ArgumentParser(description=f"Run the story pipeline web app. Folders and models come from {SETTINGS_PATH}.")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on; 0.0.0.0 serves other machines on your network")
    parser.add_argument("--port", type=int, default=7861)
    parser.add_argument("--reload", action="store_true", help="restart when files in the story_speak package change")
    args = parser.parse_args()
    os.environ[BIND_HOST_ENV] = args.host
    uvicorn.run("story_speak.web.app:app", host=args.host, port=args.port, reload=args.reload,
                reload_dirs=[str(HERE.parent)] if args.reload else None, timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS)


if __name__ == "__main__":
    main()
