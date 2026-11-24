import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

import httpx
from story_speak.core.settings import Settings

STATE_DIR = Path.home() / ".cache" / "story-tts"
START_TIMEOUT_SECONDS = 600
STOP_TIMEOUT_SECONDS = 30
_SS_LISTENER_RE = re.compile(r':(\d+)\s.*users:\(\("([^"]+)",pid=(\d+)')


def endpoint(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    return parsed.hostname or "", parsed.port or 80


def is_local(url: str) -> bool:
    return endpoint(url)[0] in ("localhost", "127.0.0.1", "::1")


class Launcher(Protocol):
    def command(self) -> list[str]: ...

    def cwd(self) -> Path: ...


# The one llama-server command every model is served with: its model file, alias, context and chat template, the flags
# every model shares (device, fit, …) and its own, on its port and the viewer's host.
@dataclass(frozen=True)
class LlamaServer:
    model: Path
    alias: str
    port: int
    context: int
    template: Path | None = None
    shared_args: str = ""
    args: str = ""
    binary: str = "llama-server"

    def command(self) -> list[str]:
        if not self.model.is_file():
            raise ValueError(f"Model file {self.model} does not exist. Fix it in Settings.")
        if not shutil.which(self.binary):
            raise ValueError(f"{self.binary} isn't on PATH. Install llama.cpp, or set the llama-server command in Settings.")
        template = ["--chat-template-file", str(self.template.resolve())] if self.template else []
        return [
            self.binary, "-m", str(self.model.resolve()), "-a", self.alias, "-c", str(self.context), "-ngl", "99",
            "--no-mmproj", "--jinja", *template, "--reasoning", "off", *shlex.split(self.shared_args), *shlex.split(self.args),
            "--port", str(self.port), "--host", bind_host(),
        ]

    def cwd(self) -> Path:
        return self.model.resolve().parent


BIND_HOST_ENV = "STORY_BIND_HOST"
DEFAULT_BIND_HOST = "127.0.0.1"


# The address services we start should listen on: the one the viewer was started with (webapp.py --host sets it for
# its own process and the reloader's), else this machine only.
def bind_host() -> str:
    return os.environ.get(BIND_HOST_ENV) or DEFAULT_BIND_HOST


# The Chatterbox server command from Settings and its flags, on its port and the viewer's host, the way llama-server is
# started. It runs from the folder of its program when that's a full path, else the viewer's.
@dataclass(frozen=True)
class ChatterboxServer:
    port: int
    server: str
    args: str = ""

    def command(self) -> list[str]:
        program = shlex.split(self.server)
        if not program:
            raise ValueError("Set the Chatterbox server command in Settings: the program that starts its HTTP server, a name "
                             "on PATH or a full path, e.g. /opt/chatterbox/.venv/bin/python /opt/chatterbox/scripts/tts_server.py.")
        if not shutil.which(program[0]):
            raise ValueError(f"{program[0]} isn't on PATH or a program file. Fix the Chatterbox server command in Settings.")
        return [*program, *shlex.split(self.args), "--host", bind_host(), "--port", str(self.port)]

    def cwd(self) -> Path:
        program = Path(shlex.split(self.server)[0]) if self.server.strip() else Path()
        return program.resolve().parent if program.is_absolute() else Path.cwd()


def chatterbox_launcher(settings: Settings, url: str | None = None) -> ChatterboxServer:
    return ChatterboxServer(endpoint(url or settings.tts_url)[1], settings.chatterbox_server, settings.chatterbox_args)


def _llama_server(settings: Settings, which: str, model: str, alias: str, url: str, context: int, template: str,
                  args: str) -> LlamaServer:
    if not model:
        raise ValueError(f"Set the {which} model file in Settings.")
    return LlamaServer(Path(model), alias, endpoint(url)[1], context, Path(template) if template else None,
                       settings.llama_args, args, settings.llama_server)


def llama_launcher(settings: Settings) -> LlamaServer:
    return _llama_server(settings, "llama", settings.llm_model_path, settings.llm_model, settings.llm_url, settings.llm_context,
                         settings.llm_chat_template, settings.llm_args)


def writer_launcher(settings: Settings) -> LlamaServer:
    return _llama_server(settings, "writer", settings.writer_model_path, settings.writer_model, settings.writer_url,
                         settings.writer_context, settings.writer_chat_template, settings.writer_args)


def llama_server_pid(ss_output: str, port: int) -> int | None:
    for line in ss_output.splitlines():
        match = _SS_LISTENER_RE.search(line)
        if match and int(match.group(1)) == port and match.group(2) == "llama-server":
            return int(match.group(3))
    return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


# A local model server: started detached in its own process group, tracked by pid file, logged to ~/.cache/story-tts.
@dataclass
class Service:
    name: str
    url: str
    external_process: str | None = None

    @property
    def log_path(self) -> Path:
        return STATE_DIR / f"{self.name}.log"

    @property
    def pid_path(self) -> Path:
        return STATE_DIR / f"{self.name}.pid"

    def is_up(self) -> bool:
        host, port = endpoint(self.url)
        try:
            return httpx.get(f"http://{host}:{port}/health", timeout=2).status_code == 200
        except httpx.HTTPError:
            return False

    def _tracked_pid(self) -> int | None:
        if not self.pid_path.exists():
            return None
        pid = int(self.pid_path.read_text())
        return pid if _alive(pid) else None

    def status(self) -> str:
        if self.is_up():
            return "running"
        return "starting" if self._tracked_pid() else "stopped"

    # Starts the service unless it's already up or starting; with wait, returns once it answers either way.
    def start(self, launcher, wait: bool = True):
        process = None
        if self.status() == "stopped":
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            command = launcher.command()
            with self.log_path.open("w") as log:
                log.write(f"$ {' '.join(command)}\n")
                log.flush()
                process = subprocess.Popen(command, cwd=launcher.cwd(), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            self.pid_path.write_text(str(process.pid))
        if wait:
            self.wait_until_up(process)

    def wait_until_up(self, process: subprocess.Popen | None):
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not self.is_up():
            if process and process.poll() is not None:
                raise RuntimeError(f"{self.name} exited with code {process.returncode}:\n{self.log_tail(15)}")
            if not process and self.status() == "stopped":
                raise RuntimeError(f"{self.name} stopped while starting:\n{self.log_tail(15)}")
            if time.monotonic() > deadline:
                raise RuntimeError(f"{self.name} was not ready after {START_TIMEOUT_SECONDS}s. See {self.log_path}.")
            time.sleep(2)

    def _external_pid(self) -> int | None:
        if not self.external_process:
            return None
        listeners = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True).stdout
        return llama_server_pid(listeners, endpoint(self.url)[1])

    # The process serving this model, and whether the viewer started it (otherwise it was found listening on the port).
    def process(self) -> tuple[int, bool] | None:
        tracked = self._tracked_pid()
        if tracked:
            return tracked, True
        external = self._external_pid()
        return (external, False) if external else None

    # Stops the process group we started, or a llama-server someone else started on our port; never anything else.
    def stop(self) -> str:
        found = self.process()
        if found is None:
            return f"No {self.name} process to stop."
        pid, ours = found
        if ours:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        while self.is_up() and time.monotonic() < deadline:
            time.sleep(1)
        self.pid_path.unlink(missing_ok=True)
        return f"Stopped {self.name} (pid {pid})."

    # Writes a timestamped line from the viewer into this service's log, so its actions and errors show beside the server's.
    def note(self, message: str):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a") as log:
            log.write(f"[{time.strftime('%H:%M:%S')} viewer] {message}\n")

    def log_tail(self, lines: int = 200) -> str:
        if not self.log_path.exists():
            return ""
        return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-lines:])


def llama_service(settings: Settings) -> Service:
    return Service("llama", settings.llm_url, external_process="llama-server")


def chatterbox_service(settings: Settings) -> Service:
    return Service("chatterbox", settings.tts_url)


# A second llama-server, on its own port, holding the model the Narrative Lab writes prose with.
def writer_service(settings: Settings) -> Service:
    return Service("writer", settings.writer_url, external_process="llama-server")


SERVICES: dict[str, Callable[[Settings], Service]] = {"llama": llama_service, "writer": writer_service, "chatterbox": chatterbox_service}
LAUNCHERS: dict[str, Callable[[Settings], Launcher]] = {
    "llama": llama_launcher,
    "writer": writer_launcher,
    "chatterbox": chatterbox_launcher,
}


class ServiceBusy(Exception):
    pass


# Only you start or stop the model services; passes and previews lease a running one, which keeps it from being stopped
# while they use it.
class ServiceManager:
    def __init__(self, settings: Callable[[], Settings], services=SERVICES, launchers=LAUNCHERS):
        self.settings = settings
        self.services = services
        self.launchers = launchers
        self.holders: dict[str, list[str]] = {name: [] for name in services}
        self.lock = threading.Lock()

    def service(self, name: str) -> Service:
        return self.services[name](self.settings())

    # Holds a running service for the length of the block; never starts one, because loading models is yours to decide.
    @contextmanager
    def lease(self, name: str, holder: str) -> Generator[Service]:
        service = self.service(name)
        with self.lock:
            if not service.is_up():
                raise ServiceBusy(f"{holder} needs {name}, which isn't running. Start it on the Services page.")
            self.holders[name].append(holder)
        try:
            yield service
        finally:
            with self.lock:
                self.holders[name].remove(holder)

    # Starts a service from the Services page without waiting for it; the others keep running, since what fits is yours to judge.
    def start(self, name: str) -> str:
        with self.lock:
            self.service(name).start(self.launchers[name](self.settings()), wait=False)
        return f"Starting {name}…"

    def stop(self, name: str) -> str:
        with self.lock:
            if self.holders[name]:
                raise ServiceBusy(f"{name} is in use by {', '.join(self.holders[name])}. Stop that first.")
            return self.service(name).stop()
