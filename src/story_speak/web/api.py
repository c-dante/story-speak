import asyncio
import json

from story_speak.web import views
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from story_speak.core.schema import CHUNKS, PASSES
from story_speak.web.server import job_state, open_story, root, runner, services, state
from story_speak.runtime.services import SERVICES, ServiceBusy
from story_speak.runtime.story_jobs import submit_passes

EVENT_INTERVAL_SECONDS = 1
RECONNECT_MS = 1000

router = APIRouter(prefix="/api")


class JobRequest(BaseModel):
    story: str
    passes: list[str]
    options: dict = {}
    stale_only: bool = False


@router.get("/state")
def current_state() -> dict:
    return state()


# One server-sent event; anything JSON has no type for (a job's story path, say) is sent as text.
def event(snapshot: dict) -> str:
    return f"data: {json.dumps(snapshot, default=str)}\n\n"


# Server-sent events: the state, sent again whenever any part of it changes.
@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    async def stream():
        yield f"retry: {RECONNECT_MS}\n\n"
        last = None
        while not await request.is_disconnected():
            snapshot = await asyncio.to_thread(state)
            if snapshot != last:
                yield event(snapshot)
                last = snapshot
            await asyncio.sleep(EVENT_INTERVAL_SECONDS)

    return StreamingResponse(stream(), media_type="text/event-stream")


@router.get("/stories")
def stories() -> list[dict]:
    result = []
    for name in views.stories(root()):
        story = open_story(name)
        result.append({"name": name, "passes": {p.name: story.status(p.name) for p in PASSES}, "open_questions": len(story.open_questions())})
    return result


# One of a story's records, as the pipeline wrote it.
@router.get("/stories/{name}/{record}")
def story_record(name: str, record: str):
    story = open_story(name)
    readers = {
        "cleaned": story.cleaned, "segments": story.segments, "cast": lambda: views.cast_of(story),
        "script": story.attributed, "chunks": lambda: story.chunk_plan() if story.has(CHUNKS) else None,
        "questions": story.questions, "render-settings": story.render_settings,
    }
    if record not in readers:
        raise HTTPException(404, f"No record “{record}”. Use one of: {', '.join(readers)}.")
    return readers[record]()


@router.post("/jobs")
def submit_job(request: JobRequest) -> dict:
    story = open_story(request.story)
    try:
        job = submit_passes(runner, story, request.passes, request.options, request.stale_only)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return job_state(job)


@router.post("/jobs/{job_id}/stop")
def stop_job(job_id: int) -> dict:
    return {"message": runner.stop(job_id)}


@router.post("/services/{name}/{action}")
def change_service(name: str, action: str) -> dict:
    if name not in SERVICES or action not in ("start", "stop"):
        raise HTTPException(404, f"Use /api/services/<{'|'.join(SERVICES)}>/<start|stop>.")
    try:
        message = services.start(name) if action == "start" else services.stop(name)
    except (ServiceBusy, ValueError, RuntimeError, OSError) as e:
        raise HTTPException(409, str(e))
    return {"message": message}
