import functools
import inspect
import os
import re
import signal
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pyinstrument import Profiler as Sampler
from pyinstrument.renderers import HTMLRenderer
from pyinstrument.session import Session

PROFILE_DIR_ENV = "STORY_PROFILE_DIR"
KEPT_REPORTS = 200
SAMPLE_SECONDS = 0.001
SLOW_REQUEST_SECONDS = 0.05
_REPORT_RE = re.compile(r"^(?P<at>\d{8}-\d{6}-\d{3})-(?P<label>.+)-(?P<ms>\d+)ms\.html$")


# One saved profile: what ran, how long it took and when, from its file name.
@dataclass(frozen=True)
class Report:
    path: Path
    label: str
    ms: int
    at: datetime


# Saves a session as pyinstrument's interactive page (call tree, and a timeline to read as a flame graph), named
# <time>-<label>-<ms>ms.html, then drops the oldest reports.
def write_report(session: Session, directory: Path, label: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    report = directory / f"{stamp}-{label}-{round(session.duration * 1000)}ms.html"
    report.write_text(HTMLRenderer().render(session), encoding="utf-8")
    for old in sorted(directory.glob("*.html"))[:-KEPT_REPORTS]:
        old.unlink(missing_ok=True)
    return report


def slug(text: str) -> str:
    return re.sub(r"[^\w]+", "-", text).strip("-") or "root"


# Profiling for the running webapp, toggled from the Profiling page. While on, each request is sampled in the thread
# that serves it (a sampler only sees its own thread) and saved when it took SLOW_REQUEST_SECONDS or more, and job steps
# started meanwhile profile themselves (see environment), each saving its report when it ends.
class Profiler:
    def __init__(self, directory: Path):
        self.directory = directory
        self.enabled = False

    def start(self):
        self.enabled = True

    def stop(self):
        self.enabled = False

    def environment(self) -> dict[str, str]:
        return {PROFILE_DIR_ENV: str(self.directory)} if self.enabled else {}

    # Newest first, or slowest first.
    def reports(self, order: Literal["newest", "slowest"] = "newest") -> list[Report]:
        found = [_report(p) for p in self.directory.glob("*.html")] if self.directory.is_dir() else []
        reports = [r for r in found if r is not None]
        key = (lambda r: r.ms) if order == "slowest" else (lambda r: r.at)
        return sorted(reports, key=key, reverse=True)

    @contextmanager
    def sampling(self, label: str, async_mode: Literal["enabled", "disabled"] = "disabled") -> Generator[None]:
        if not self.enabled:
            yield
            return
        sampler = Sampler(interval=SAMPLE_SECONDS, async_mode=async_mode)
        sampler.start()
        try:
            yield
        finally:
            session = sampler.stop()
            if session.duration >= SLOW_REQUEST_SECONDS:
                write_report(session, self.directory, label)

    # A route's endpoint, sampled under label while profiling is on; it keeps the endpoint's signature for FastAPI.
    def wrap(self, endpoint: Callable, label: str) -> Callable:
        if inspect.iscoroutinefunction(endpoint):
            @functools.wraps(endpoint)
            async def sampled_async(*args, **kwargs):
                with self.sampling(label, async_mode="enabled"):
                    return await endpoint(*args, **kwargs)
            return sampled_async

        @functools.wraps(endpoint)
        def sampled(*args, **kwargs):
            with self.sampling(label):
                return endpoint(*args, **kwargs)
        return sampled


def _report(path: Path) -> Report | None:
    match = _REPORT_RE.match(path.name)
    if not match:
        return None
    return Report(path, match["label"], int(match["ms"]), datetime.strptime(match["at"], "%Y%m%d-%H%M%S-%f"))


# Runs a script's main(), profiled when the webapp started it with profiling on (PROFILE_DIR_ENV set). A stopped job
# still saves its report, since SIGTERM is turned into a normal exit. Only the main thread is sampled.
def run_profiled(main: Callable[[], None]):
    directory = os.environ.get(PROFILE_DIR_ENV)
    if not directory:
        return main()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))
    label = slug("-".join([Path(sys.argv[0]).stem, *sys.argv[1:2]]))
    sampler = Sampler(interval=SAMPLE_SECONDS)
    sampler.start()
    try:
        main()
    finally:
        write_report(sampler.stop(), Path(directory), label)
