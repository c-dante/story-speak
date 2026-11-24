import sys
import threading
import time

from story_speak.runtime.jobs import JobRunner, Step
from story_speak.core.profiler import PROFILE_DIR_ENV, SLOW_REQUEST_SECONDS, Profiler
from test_jobs import FakeServices, finished, wait_until


def slow_page():
    deadline = time.perf_counter() + SLOW_REQUEST_SECONDS * 2
    while time.perf_counter() < deadline:
        sum(range(1000))
    return "page"


def quick_page():
    return "page"


def served_on_a_worker_thread(endpoint):
    result = []
    worker = threading.Thread(target=lambda: result.append(endpoint()))
    worker.start()
    worker.join()
    return result[0]


# Catches requests served off the main thread going unsampled, fast requests flooding the reports, a request sampled
# while profiling is off, or the profile folder reaching job steps while it's off.
def test_while_on_each_slow_request_saves_its_own_report_from_the_thread_that_served_it(tmp_path):
    profiler = Profiler(tmp_path)
    slow, quick = profiler.wrap(slow_page, "GET-story-name-script"), profiler.wrap(quick_page, "GET-banner")
    served_on_a_worker_thread(slow)
    assert profiler.reports() == [] and profiler.environment() == {}

    profiler.start()
    results = [served_on_a_worker_thread(slow), served_on_a_worker_thread(quick)]
    during = profiler.environment()
    profiler.stop()
    served_on_a_worker_thread(slow)

    [report] = profiler.reports()
    assert results == ["page", "page"] and during == {PROFILE_DIR_ENV: str(tmp_path)}
    assert report.label == "GET-story-name-script" and report.ms >= SLOW_REQUEST_SECONDS * 1000
    assert "slow_page" in report.path.read_text()


# Catches a job step that isn't told to profile, or a profiled step that loses its report when it fails.
def test_a_job_step_started_while_profiling_is_on_saves_its_own_report_even_when_it_fails(tmp_path):
    profiler = Profiler(tmp_path / "profiles")
    runner = JobRunner(FakeServices(), environment=profiler.environment)
    code = ("from story_speak.core.profiler import run_profiled\n"
            "def main(): sum(range(1_000_000)); raise SystemExit(3)\n"
            "run_profiled(main)")
    step = Step("render", None, lambda: [sys.executable, "-c", code])

    profiler.start()
    job = runner.submit("story", "bohemia", tmp_path / "logs", [step])
    wait_until(lambda: finished(job))
    profiler.stop()

    assert job.status == "failed"
    assert [r.label for r in profiler.reports()] == ["c"]
