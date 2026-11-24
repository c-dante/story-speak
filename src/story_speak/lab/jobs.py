import sys

from story_speak.runtime.jobs import Job, JobRunner, Step
from story_speak.core.schema import LAB_LOGS
from story_speak.core.store import VoiceLab

LAB_MODULE = "story_speak.lab.cli"


def lab_step(name: str, *args: str, targets: tuple[str, ...] = (), service: str | None = None) -> Step:
    return Step(name, service, lambda: [sys.executable, "-m", LAB_MODULE, name, *args], targets)


# What the voice's queued and running jobs are working on, as (step, target) pairs: ("transcribe", "s1r3"),
# ("transcribe-clip", "tender").
def in_progress(runner: JobRunner, lab: VoiceLab) -> set[tuple[str, str]]:
    return {(step.name, target) for job in runner.jobs if job.scope == "voice" and job.subject == lab.name
            and job.status in ("queued", "running") for step in job.steps for target in step.targets}


def submit(runner: JobRunner, lab: VoiceLab, steps: list[Step]) -> Job:
    return runner.submit("voice", lab.name, lab.path(LAB_LOGS), steps)


# Decodes a newly imported source and finds its regions; the waveform shows once decode is done.
def submit_prepare(runner: JobRunner, lab: VoiceLab, source_id: str) -> Job:
    voice = str(lab.root)
    return submit(runner, lab, [lab_step("decode", voice, source_id), lab_step("analyse", voice, source_id)])


def submit_transcribe(runner: JobRunner, lab: VoiceLab, segment_ids: list[str]) -> Job:
    return submit(runner, lab, [lab_step("transcribe", str(lab.root), *segment_ids, targets=tuple(segment_ids))])


# Speaks each delivery's test line in Turbo with its configured prompt, holding Chatterbox while it runs.
def submit_speak(runner: JobRunner, lab: VoiceLab, deliveries: list[str]) -> Job:
    return submit(runner, lab, [lab_step("speak", str(lab.root), *deliveries, targets=tuple(deliveries), service="chatterbox")])


def submit_transcribe_clip(runner: JobRunner, lab: VoiceLab, delivery: str) -> Job:
    return submit(runner, lab, [lab_step("transcribe-clip", str(lab.root), delivery, targets=(delivery,))])
