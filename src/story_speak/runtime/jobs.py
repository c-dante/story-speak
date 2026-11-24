import itertools
import json
import os
import queue
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from story_speak.core.util import PROGRESS_PREFIX
from story_speak.runtime.services import ServiceBusy

KEPT_JOBS = 50

JobStatus = Literal["queued", "running", "done", "failed", "stopped", "interrupted"]
JobScope = Literal["story", "voice"]


@dataclass
class Progress:
    step: str
    n: int
    of: int


# One command in a job. prepare builds it right before it runs, so it can look at files earlier steps wrote; None skips
# the step. service is the model it leases while it runs, unless needs_service says the prepared command won't use it
# (a render with every chunk already rendered). targets names what it works on (segment ids, a delivery), so pages can
# show those as in progress while the job is queued or running.
@dataclass
class Step:
    name: str
    service: str | None
    prepare: Callable[[], list[str] | None]
    targets: tuple[str, ...] = ()
    needs_service: Callable[[list[str]], bool] | None = None


# Steps queued for one story or voice, run in order; each step's output goes to its own log in log_dir.
@dataclass
class Job:
    id: int
    scope: JobScope
    subject: str
    log_dir: Path
    steps: list[Step]
    status: JobStatus = "queued"
    current: str | None = None
    log: Path | None = None
    progress: Progress | None = None
    ticks: list[float] = field(default_factory=list)
    message: str = ""
    submitted: float = field(default_factory=time.time)
    started: float | None = None
    step_started: float | None = None
    finished: float | None = None
    dismissed: bool = False

    @property
    def step_names(self) -> list[str]:
        return [step.name for step in self.steps]

    @property
    def label(self) -> str:
        return f"{self.current or ', '.join(self.step_names)} on {self.subject}"


class Leases(Protocol):
    def lease(self, name: str, holder: str) -> AbstractContextManager: ...


RATE_WINDOW = 8


# Seconds left on a step, from when its recent progress ticks arrived: the mean of the last few items' times, for the
# items still to do, less the time the current one has run. Measuring from the ticks leaves out the wait for the model
# and the pass's start-up, and a short window lets items skipped instantly (already done) drop out once real work
# starts. None until one item has finished.
def remaining_seconds(ticks: list[float], progress: Progress, now: float) -> float | None:
    if len(ticks) < 2:
        return None
    recent = ticks[-(RATE_WINDOW + 1):]
    per_item = (recent[-1] - recent[0]) / (len(recent) - 1)
    return max(0.0, per_item * (progress.of - progress.n + 1) - (now - ticks[-1]))


def parse_progress(line: str) -> Progress | None:
    if not line.startswith(PROGRESS_PREFIX):
        return None
    return Progress(**json.loads(line[len(PROGRESS_PREFIX):]))


# Runs queued jobs one at a time in a background thread, so story passes and lab work never share the GPU; each step
# leases its model before it starts. Jobs live in memory; state_path keeps the unfinished ones on disk, so a server that
# stopped with work under way reports it as interrupted when it starts again.
class JobRunner:
    def __init__(self, services: Leases, state_path: Path | None = None, environment: Callable[[], dict[str, str]] = dict):
        self.services = services
        self.state_path = state_path
        self.environment = environment
        self.saved = ""
        self.ids = itertools.count(1)
        self.jobs: list[Job] = self._interrupted()
        self.pending: queue.Queue[Job] = queue.Queue()
        self.process: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.version = 0
        threading.Thread(target=self._work, daemon=True).start()

    # The jobs the last server left unfinished; a damaged file is treated as none, so it can't stop the server starting.
    def _interrupted(self) -> list[Job]:
        if not self.state_path or not self.state_path.exists():
            return []
        try:
            left = json.loads(self.state_path.read_text())
            return [self._interrupted_job(entry) for entry in left]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _interrupted_job(self, entry: dict) -> Job:
        message = entry.get("message") or (
            "The server restarted while this was running, so it didn't finish. Start it again; finished work is kept."
            if entry["status"] == "running" else "The server restarted before this started. Start it again if you still want it.")
        return Job(next(self.ids), entry["scope"], entry["subject"], Path(entry["log_dir"]), [], status="interrupted", current=entry["step"],
                   log=Path(entry["log"]) if entry["log"] else None, message=message, finished=time.time())

    # Keeps the unfinished jobs on disk, writing only when they change; a job's progress must not depend on this.
    def _remember(self):
        if not self.state_path:
            return
        left = [{"scope": j.scope, "subject": j.subject, "log_dir": str(j.log_dir), "status": j.status, "message": j.message,
                 "step": j.current or ", ".join(j.step_names), "log": str(j.log) if j.log else None}
                for j in self.jobs if j.status in ("queued", "running", "interrupted") and not j.dismissed]
        text = json.dumps(left)
        if text == self.saved:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.state_path.with_suffix(".tmp")
            partial.write_text(text)
            partial.replace(self.state_path)
            self.saved = text
        except OSError:
            pass

    def submit(self, scope: JobScope, subject: str, log_dir: Path, steps: list[Step]) -> Job:
        if not steps:
            raise ValueError("A job needs at least one step.")
        with self.lock:
            job = Job(next(self.ids), scope, subject, log_dir, steps)
            self.jobs = [*self.jobs[-(KEPT_JOBS - 1):], job]
            self._changed()
        self.pending.put(job)
        return job

    def stop(self, job_id: int) -> str:
        with self.lock:
            job = next((j for j in self.jobs if j.id == job_id), None)
            if job is None or job.status not in ("queued", "running"):
                return "That job isn't queued or running."
            if job.status == "running" and self.process:
                os.killpg(self.process.pid, signal.SIGTERM)
            job.status, job.finished = "stopped", time.time()
            self._changed()
        return f"Stopped {job.label}."

    # Takes a finished job's result off the banner; a running job is stopped instead.
    def dismiss(self, job_id: int):
        with self.lock:
            job = next((j for j in self.jobs if j.id == job_id), None)
            if job is not None and job.status not in ("queued", "running"):
                job.dismissed = True
                self._changed()

    def running(self) -> Job | None:
        return next((j for j in self.jobs if j.status == "running"), None)

    def _changed(self):
        self.version += 1
        self._remember()

    def _work(self):
        while True:
            job = self.pending.get()
            if job.status != "queued":
                continue
            with self.lock:
                job.status, job.started = "running", time.time()
                self._changed()
            self._run(job)

    def _run(self, job: Job):
        for step in job.steps:
            if job.status == "stopped":
                return
            command = step.prepare()
            if command is None:
                continue
            try:
                exit_code = self._run_step(job, step, command)
            except ServiceBusy as e:
                self._finish(job, "failed", str(e))
                return
            if job.status == "stopped":
                return
            if exit_code != 0:
                self._finish(job, "failed", f"{step.name} exited with {exit_code}. See {job.log}.")
                return
        self._finish(job, "done", "")

    def _run_step(self, job: Job, step: Step, command: list[str]) -> int:
        log = job.log_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{step.name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            job.current, job.log, job.progress, job.ticks, job.step_started = step.name, log, None, [], time.time()
            self._changed()
        with log.open("w") as out:
            out.write(f"$ {shlex.join(command)}\n")
            service = step.service if step.needs_service is None or step.needs_service(command) else None
            try:
                with self.services.lease(service, job.label) if service else nullcontext():
                    return self._stream(job, command, out)
            except ServiceBusy as e:
                out.write(f"{e}\n")
                raise

    def _stream(self, job: Job, command: list[str], out) -> int:
        with self.lock:
            if job.status == "stopped":
                return -signal.SIGTERM
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1", **self.environment()},
            )
            self.process = process
        assert process.stdout is not None
        for line in process.stdout:
            out.write(line)
            out.flush()
            progress = parse_progress(line)
            if progress:
                with self.lock:
                    last = job.progress
                    if last is None or (last.step, last.of) != (progress.step, progress.of):
                        job.ticks = [time.time()]
                    elif progress.n != last.n:
                        job.ticks = [*job.ticks[-RATE_WINDOW:], time.time()]
                    job.progress = progress
                    self._changed()
        code = process.wait()
        out.write(f"[exit {code}]\n")
        with self.lock:
            self.process = None
        return code

    def _finish(self, job: Job, status: JobStatus, message: str):
        with self.lock:
            job.status, job.message, job.finished, job.current = status, message, time.time(), None
            self._changed()
