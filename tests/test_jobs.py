import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from story_speak.runtime.jobs import Job, JobRunner, Progress, Step
from story_speak.runtime.services import ServiceBusy
from story_speak.core.store import Story
from story_speak.runtime.story_jobs import job_command, submit_passes

WORK = Path("work/bohemia")


class FakeServices:
    def __init__(self, stopped=()):
        self.leases = []
        self.stopped = stopped

    @contextmanager
    def lease(self, name, holder):
        if name in self.stopped:
            raise ServiceBusy(f"{holder} needs {name}, which isn't running. Start it on the Services page.")
        self.leases.append(name)
        yield


def exits_with(codes: dict[str, int]):
    def command(pass_name, work, options):
        code = codes.get(pass_name, 0)
        return [sys.executable, "-c", f"print('@progress {{\"step\": \"Paragraph\", \"n\": 2, \"of\": 5}}'); raise SystemExit({code})"]
    return command


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def finished(job: Job) -> bool:
    return job.status not in ("queued", "running")


def test_job_commands_run_each_pass_non_interactively_with_services_managed_by_the_server():
    clean = job_command("clean", WORK, {"story": Path("stories/bohemia.txt"), "fresh": True})
    render = job_command("render", WORK, {"limit": 20, "continuity": "fixed"})

    assert clean[-8:] == ["clean", "stories/bohemia.txt", "work/bohemia", "--ask-timeout", "0", "--services", "external", "--fresh"]
    assert job_command("segment", WORK, {})[-2:] == ["segment", "work/bohemia"]
    assert job_command("cast", WORK, {"cast_style": "strict"})[-2:] == ["--cast-style", "strict"]
    assert job_command("clean", WORK, {"story": Path("s.txt"), "only": "3", "from_cleaned": True})[-3:] == ["--only", "3", "--from-cleaned"]
    assert render[-10:] == ["render", "work/bohemia", "--ask-timeout", "0", "--services", "external", "--continuity", "fixed", "--limit", "20"]


# Catches a pass running without its model, a failure that doesn't stop the job, or progress that never reaches the UI.
def test_a_job_runs_passes_in_order_leasing_each_model_and_stops_at_the_first_failure(tmp_path):
    services = FakeServices()
    runner = JobRunner(services)

    job = submit_passes(runner, Story(tmp_path), ["segment", "cast", "attribute", "chunk"], {}, command=exits_with({"attribute": 3}))
    wait_until(lambda: finished(job))

    assert (job.status, job.message.split(".")[0]) == ("failed", "attribute exited with 3")
    assert services.leases == ["llama", "llama"]
    assert job.progress == Progress("Paragraph", 2, 5)
    assert sorted(p.name.split("-")[-1] for p in (tmp_path / "logs").iterdir()) == ["attribute.log", "cast.log", "segment.log"]


def test_a_pass_whose_model_is_stopped_fails_the_job_with_what_to_start(tmp_path):
    runner = JobRunner(FakeServices(stopped={"chatterbox"}))

    job = submit_passes(runner, Story(tmp_path), ["chunk", "render"], {}, command=exits_with({}))
    wait_until(lambda: finished(job))

    assert job.status == "failed"
    assert job.message.startswith(f"render on {tmp_path.name} needs chatterbox") and "Services page" in job.message


# Catches a server restart silently losing the job it cut off or the ones waiting behind it, that notice fading before
# anyone sees it or coming back after it's dismissed, or a job that finished being reported as cut off.
def test_a_restart_remembers_the_jobs_it_cut_off_until_they_are_dismissed(tmp_path):
    from story_speak.web.views import job_banner

    state = tmp_path / "state" / "jobs.json"
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    before = JobRunner(FakeServices(), state)
    quick = before.submit("story", "bohemia", tmp_path, [Step("segment", None, lambda: [sys.executable, "-c", "pass"])])
    wait_until(lambda: finished(quick))
    running = before.submit("story", "bohemia", tmp_path, [Step("clean", "llama", lambda: slow)])
    waiting = before.submit("story", "alto", tmp_path, [Step("render", None, lambda: slow)])
    wait_until(lambda: running.log is not None and before.process is not None)

    after = JobRunner(FakeServices(), state)
    before.stop(waiting.id)
    before.stop(running.id)
    cut_off, not_started = after.jobs

    assert (cut_off.label, cut_off.status, cut_off.log) == ("clean on bohemia", "interrupted", running.log)
    assert "restarted" in cut_off.message and "started" in not_started.message and not_started.label == "render on alto"
    cut_off.finished = not_started.finished = 0
    assert job_banner(after)["label"] == "render on alto"

    after.dismiss(not_started.id)
    assert job_banner(after)["label"] == "clean on bohemia"
    after.dismiss(cut_off.id)
    assert job_banner(after) is None and JobRunner(FakeServices(), state).jobs == []


# Catches a damaged state file stopping the server from starting.
def test_a_damaged_job_file_starts_with_no_jobs(tmp_path):
    state = tmp_path / "jobs.json"
    state.write_text("not json")

    assert JobRunner(FakeServices(), state).jobs == []


# Catches lab work needing its own queue (and racing story renders for the GPU), or a step with nothing to do still running.
def test_a_voice_job_shares_the_queue_and_a_step_with_nothing_to_do_is_skipped(tmp_path):
    services = FakeServices()
    runner = JobRunner(services)
    quick = [sys.executable, "-c", "print('ok')"]
    steps = [Step("transcribe", None, lambda: quick), Step("score", "lab", lambda: None), Step("slice", None, lambda: quick)]

    story = submit_passes(runner, Story(tmp_path / "bohemia"), ["segment"], {}, command=exits_with({}))
    voice = runner.submit("voice", "alto", tmp_path / "alto" / "lab" / "logs", steps)
    wait_until(lambda: finished(voice))

    assert (story.status, voice.status, voice.label) == ("done", "done", "transcribe, score, slice on alto")
    assert services.leases == []
    assert sorted(p.name.split("-")[-1] for p in (tmp_path / "alto" / "lab" / "logs").iterdir()) == ["slice.log", "transcribe.log"]


# Catches a stopped job leaving its pass running, or carrying on to the next pass.
def test_stopping_a_job_kills_its_pass_and_skips_the_rest(tmp_path):
    slow = [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"]
    runner = JobRunner(FakeServices())

    job = submit_passes(runner, Story(tmp_path), ["segment", "chunk"], {}, command=lambda pass_name, work, options: slow)
    wait_until(lambda: job.log is not None and "started" in job.log.read_text())
    runner.stop(job.id)
    wait_until(lambda: runner.process is None)

    assert (job.status, job.current) == ("stopped", "segment")
    assert job.log is not None and job.log.name.endswith("segment.log")


# Catches the estimate counting the wait for the model and the pass's start-up (measured from the step's start, it
# showed hours left for a pass of minutes), items skipped instantly at the start dragging it down for the rest, and a
# guess before any item has finished.
def test_time_left_comes_from_the_recent_items():
    from story_speak.runtime.jobs import remaining_seconds

    assert remaining_seconds([100.0], Progress("Paragraph", 1, 10), 150.0) is None
    assert remaining_seconds([100.0, 110.0], Progress("Paragraph", 2, 10), 110.0) == 90.0
    assert remaining_seconds([100.0, 110.0], Progress("Paragraph", 2, 10), 114.0) == 86.0
    skipped_then_real = [100.0 + n * 0.01 for n in range(20)] + [100.2 + 10 * n for n in range(1, 9)]
    assert remaining_seconds(skipped_then_real, Progress("Paragraph", 29, 40), skipped_then_real[-1]) == pytest.approx(120, abs=0.5)
