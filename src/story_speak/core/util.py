import json
import logging
import re
import time
from contextlib import contextmanager
from pathlib import Path

PROGRESS_PREFIX = "@progress "
QUIET_REQUESTS = re.compile(r'/health\b|"GET /(banner|job|services/\w+|story/[^/]+/chunks/list)\b')
QUIET_LOGGERS = ("httpx", "uvicorn.access")


# A Hugging Face model's cached folder, found without the network, or None when it isn't cached. Loading through the Hub
# first asks whether a newer copy exists, which hangs for minutes on a half-working network (an IPv6 route that never
# connects); the cached copy is what would load anyway. The folder is read directly because the Hub's own offline lookup
# refuses snapshots missing repo files that were never needed (README.md, .gitattributes).
def cached_model(repo_id: str) -> str | None:
    from huggingface_hub import constants

    folder = Path(constants.HF_HUB_CACHE) / f"models--{repo_id.replace('/', '--')}"
    ref = folder / "refs" / "main"
    if not ref.is_file():
        return None
    snapshot = folder / "snapshots" / ref.read_text().strip()
    return str(snapshot) if snapshot.is_dir() and any(snapshot.iterdir()) else None


# Logs health checks and the UI's polling requests at debug level, so they only show when you ask for debug logs.
class QuietPolling(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not QUIET_REQUESTS.search(record.getMessage()):
            return True
        record.levelno, record.levelname = logging.DEBUG, "DEBUG"
        return logging.getLogger(record.name).isEnabledFor(logging.DEBUG)


# Call after uvicorn has set up logging, since that replaces the access logger's settings.
def quiet_polling_logs():
    for name in QUIET_LOGGERS:
        logging.getLogger(name).addFilter(QuietPolling())
_NUMBER_RANGE_RE = re.compile(r"^(\d+)(?:-(\d+))?$")


# Turns "5, 7-9" into the numbers it names, rejecting any outside low..high; noun names what's numbered in errors.
def parse_numbers(spec: str, low: int, high: int, noun: str) -> set[int]:
    numbers = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        match = _NUMBER_RANGE_RE.match(part)
        if not match:
            raise ValueError(f"Can't read “{part}”. Use {noun} numbers like 5, 7-9.")
        first, last = int(match.group(1)), int(match.group(2) or match.group(1))
        if not low <= first <= last <= high:
            raise ValueError(f"{noun.capitalize()} {part} is outside {low}-{high}.")
        numbers.update(range(first, last + 1))
    return numbers


# One section of a prompt, its content between tags so the model can tell the sections apart.
def tagged(tag: str, content: str, attributes: str = "") -> str:
    return f"<{tag}{attributes}>\n{content.strip()}\n</{tag}>"


# The reverse of parse_numbers: {4, 6, 7, 8} becomes "4, 6-8".
def format_numbers(numbers: set[int]) -> str:
    ranges: list[list[int]] = []
    for number in sorted(numbers):
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


@contextmanager
def timer(name: str):
    start = time.time()
    print(f"{name}...")
    yield
    print(f"  -> {name} completed in {time.time() - start:.2f} sec")


# One machine-readable step counter line, which the job runner reads from a pass's output.
def progress(step: str, n: int, total: int):
    print(PROGRESS_PREFIX + json.dumps({"step": step, "n": n, "of": total}), flush=True)
