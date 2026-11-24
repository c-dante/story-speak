import time
from dataclasses import asdict
from pathlib import Path

from fastapi import HTTPException
from story_speak.core.util import quiet_polling_logs
from story_speak.runtime.jobs import Job, JobRunner
from story_speak.core.profiler import Profiler
from story_speak.runtime.services import STATE_DIR, ServiceManager
from story_speak.core.settings import Settings, load_settings
from story_speak.core.store import Story, StoryError, story_named


def settings() -> Settings:
    return load_settings()


services = ServiceManager(settings)
profiler = Profiler(STATE_DIR / "profiles")
runner = JobRunner(services, STATE_DIR / "jobs.json", profiler.environment)
quiet_polling_logs()
BOOT = f"{time.time():.3f}"


def root() -> Path:
    return Path(settings().work_root)


def open_story(name: str) -> Story:
    try:
        return story_named(root(), name)
    except StoryError as e:
        raise HTTPException(404, str(e))


def job_state(job: Job) -> dict:
    return {
        "id": job.id, "scope": job.scope, "subject": job.subject, "steps": job.step_names, "label": job.label,
        "status": job.status, "current": job.current, "message": job.message, "log": str(job.log) if job.log else None,
        "progress": asdict(job.progress) if job.progress else None, "submitted": job.submitted, "started": job.started,
        "step_started": job.step_started, "finished": job.finished,
    }


def _size(path: Path | None) -> int:
    return path.stat().st_size if path and path.exists() else 0


# Everything the UI shows live: jobs with their progress and log size, and each service's status, holders and log size.
def state() -> dict:
    return {
        "boot": BOOT,
        "jobs": [job_state(job) for job in runner.jobs],
        "log_size": _size(running.log) if (running := runner.running()) else 0,
        "services": {
            name: {
                "status": (service := services.service(name)).status(),
                "url": service.url,
                "pid": process[0] if (process := service.process()) else None,
                "holders": list(services.holders[name]),
                "log_size": _size(service.log_path),
            }
            for name in services.services
        },
        "minute": int(time.time() // 60),
    }
