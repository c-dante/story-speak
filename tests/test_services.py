import pytest

from story_speak.runtime.services import (
    BIND_HOST_ENV, ServiceBusy, ServiceManager, chatterbox_launcher, llama_launcher, llama_server_pid, writer_launcher,
)
from story_speak.core.settings import Settings


class FakeService:
    def __init__(self, status: str):
        self.state = status
        self.url = "http://127.0.0.1:1"

    def status(self):
        return self.state

    def is_up(self):
        return self.state == "running"

    def start(self, launcher, wait=True):
        self.state = "running"

    def stop(self):
        self.state = "stopped"
        return "stopped"


# Catches the server loading or unloading a model on its own, or a model stopped out from under a pass.
def test_models_start_and_stop_only_by_hand_and_never_while_in_use():
    llama, chatterbox = FakeService("running"), FakeService("stopped")
    manager = ServiceManager(
        Settings, services={"llama": lambda s: llama, "chatterbox": lambda s: chatterbox},
        launchers={"llama": lambda s: None, "chatterbox": lambda s: None},
    )

    with pytest.raises(ServiceBusy, match="render on bohemia needs chatterbox.*Services page"):
        with manager.lease("chatterbox", "render on bohemia"):
            pass
    assert (llama.state, chatterbox.state) == ("running", "stopped")

    with manager.lease("llama", "clean on bohemia"):
        manager.start("chatterbox")
        with pytest.raises(ServiceBusy, match="clean on bohemia"):
            manager.stop("llama")
    assert (llama.state, chatterbox.state) == ("running", "running")

    manager.stop("llama")
    assert (llama.state, chatterbox.state) == ("stopped", "running")

SS_OUTPUT = """\
LISTEN 0      4096       127.0.0.1:22885 0.0.0.0:* users:(("wineserver",pid=278698,fd=1953))
LISTEN 0      512        127.0.0.1:8080  0.0.0.0:* users:(("llama-server",pid=41210,fd=7))
LISTEN 0      512        127.0.0.1:18080 0.0.0.0:* users:(("llama-server",pid=5555,fd=7))
LISTEN 0      128          0.0.0.0:9000  0.0.0.0:* users:(("python3",pid=777,fd=3))
"""


def test_only_a_llama_server_on_the_exact_port_is_stopped():
    assert llama_server_pid(SS_OUTPUT, 8080) == 41210
    assert llama_server_pid(SS_OUTPUT, 9000) is None
    assert llama_server_pid(SS_OUTPUT, 80) is None


# Catches the two models served with different commands (one losing the shared device flags), a model's own flags
# reaching the other, the writer's context or port taken from llama's, and a missing model file not named.
def test_one_llama_server_command_serves_each_model_with_its_own_config(tmp_path, monkeypatch):
    monkeypatch.setenv(BIND_HOST_ENV, "0.0.0.0")
    monkeypatch.setattr("story_speak.runtime.services.shutil.which", lambda name: f"/usr/bin/{name}")
    qwen, rocinante, template = tmp_path / "qwen.gguf", tmp_path / "rocinante.gguf", tmp_path / "t.jinja"
    for path in (qwen, rocinante, template):
        path.write_bytes(b"")
    settings = Settings(llm_model_path=str(qwen), llm_chat_template=str(template), llm_args="--temp-ignored",
                        writer_model_path=str(rocinante), llama_args="--device Vulkan0 -fit off")

    llama, writer = llama_launcher(settings).command(), writer_launcher(settings).command()

    assert llama[:7] == ["llama-server", "-m", str(qwen.resolve()), "-a", "qwen3.5", "-c", "8192"]
    assert llama[llama.index("--chat-template-file") + 1] == str(template.resolve()) and "--temp-ignored" in llama
    assert writer[:7] == ["llama-server", "-m", str(rocinante.resolve()), "-a", "writer", "-c", "16384"]
    assert "--chat-template-file" not in writer and "--temp-ignored" not in writer
    for argv, port in ((llama, "8080"), (writer, "8081")):
        assert argv[argv.index("--device") + 1] == "Vulkan0" and argv[argv.index("-fit") + 1] == "off"
        assert (argv[argv.index("--port") + 1], argv[argv.index("--host") + 1]) == (port, "0.0.0.0")
    with pytest.raises(ValueError, match="Set the writer model file in Settings"):
        writer_launcher(Settings()).command()
    with pytest.raises(ValueError, match="does not exist"):
        llama_launcher(Settings(llm_model_path=str(tmp_path / "gone.gguf"))).command()


# Catches health checks and UI polling flooding the logs again, or the filter swallowing requests that matter.
def test_health_checks_and_polling_are_logged_at_debug_and_real_requests_stay():
    import logging

    from story_speak.core.util import QuietPolling

    def shown(logger_name, message, level=logging.INFO):
        logger = logging.getLogger(logger_name)
        logger.setLevel(level)
        record = logger.makeRecord(logger_name, logging.INFO, __file__, 1, message, (), None)
        return QuietPolling().filter(record), record.levelname

    assert shown("httpx", 'HTTP Request: GET http://127.0.0.1:8090/health "HTTP/1.1 200 OK"') == (False, "DEBUG")
    assert shown("uvicorn.access", '127.0.0.1:1 - "GET /banner HTTP/1.1" 200') == (False, "DEBUG")
    assert shown("uvicorn.access", '127.0.0.1:1 - "GET /story/bohemia/chunks/list?page=2 HTTP/1.1" 200') == (False, "DEBUG")
    assert shown("uvicorn.access", '127.0.0.1:1 - "GET /health HTTP/1.1" 200', level=logging.DEBUG) == (True, "DEBUG")
    assert shown("uvicorn.access", '127.0.0.1:1 - "POST /synthesize HTTP/1.1" 200') == (True, "INFO")
    assert shown("uvicorn.access", '127.0.0.1:1 - "POST /story/bohemia/reattribute HTTP/1.1" 422') == (True, "INFO")


# Catches the viewer started with --host 0.0.0.0 still starting Chatterbox on 127.0.0.1 only, the server command or its
# flags not reaching the command line (a quoted path split apart), and an unset or missing program failing late instead
# of naming the setting.
def test_chatterbox_starts_from_its_command_and_flags_where_the_viewer_listens(monkeypatch, tmp_path):
    python = tmp_path / "venv" / "python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\n")
    python.chmod(0o755)
    settings = Settings(tts_url="http://127.0.0.1:8090", chatterbox_server=f"{python} '/opt/my tts/server.py'",
                        chatterbox_args="--device cpu")
    monkeypatch.delenv(BIND_HOST_ENV, raising=False)
    launcher = chatterbox_launcher(settings)
    local = launcher.command()
    monkeypatch.setenv(BIND_HOST_ENV, "0.0.0.0")
    shared = launcher.command()

    assert local[:4] == [str(python), "/opt/my tts/server.py", "--device", "cpu"] and launcher.cwd() == python.parent
    assert local[local.index("--host") + 1] == "127.0.0.1"
    assert shared[shared.index("--host") + 1] == "0.0.0.0" and shared[shared.index("--port") + 1] == "8090"
    with pytest.raises(ValueError, match="Set the Chatterbox server command in Settings"):
        chatterbox_launcher(Settings()).command()
    with pytest.raises(ValueError, match="isn't on PATH .* Chatterbox server command in Settings"):
        chatterbox_launcher(Settings(chatterbox_server=str(tmp_path / "missing"))).command()
