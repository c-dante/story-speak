import pytest

from story_speak.audio.effects import EFFECTS_ENV
from story_speak.web import server

# Tests share the server's job runner; keep them away from the real job file, which a running viewer is using.
server.runner.state_path = None
server.runner.jobs = []


# Keeps every test on the built-in effects in a library of its own, never the real one beside the settings.
@pytest.fixture(autouse=True)
def effect_library(tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp("effects") / "effects.json"
    monkeypatch.setenv(EFFECTS_ENV, str(path))
    return path
