import json

from story_speak.core.schema import PASS_BY_NAME
from story_speak.core.settings import Settings, load_settings, save_settings, settings_from_form, settings_problems


def test_settings_round_trip_and_ignore_unknown_keys(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"work_root": "stories", "retired_option": True}))

    settings = load_settings(path)
    assert (settings.work_root, settings.voices) == ("stories", "voices")

    settings.llm_model = "other"
    save_settings(settings, path)
    assert load_settings(path).llm_model == "other"


# Catches form values landing in the wrong setting (they were once matched by position, so adding a setting shifted
# every one after it), a writer sharing llama's port (two servers can't), and the pass that writes new fiction
# (populate) leasing llama instead of the writer, or one that plans, labels or rewrites leasing the writer.
def test_the_writer_has_its_own_settings_and_service():
    settings = settings_from_form({"llm_url": "http://localhost:8080/v1", "writer_url": "http://localhost:8080/v1",
                                   "writer_temperature": "0.9", "tts_url": "http://127.0.0.1:8090"})

    assert (settings.writer_temperature, settings.writer_model, settings.llm_model) == (0.9, "writer", "qwen3.5")
    assert "Writer URL uses the same port as the llama URL. Give the writer its own port (e.g. 8081)." in settings_problems(settings)
    assert {name for name, p in PASS_BY_NAME.items() if p.service == "writer"} == {"populate"}


def test_problems_name_each_bad_path(tmp_path):
    settings = Settings(
        work_root=str(tmp_path / "work"),
        voices=str(tmp_path / "missing-voices"),
        llm_model_path=str(tmp_path / "missing.gguf"),
        llama_args='--device "Vulkan0',
        llm_url="localhost:8080",
    )

    assert settings_problems(settings) == [
        f"Voice library {tmp_path / 'missing-voices'} does not exist.",
        f"Llama model {tmp_path / 'missing.gguf'} does not exist.",
        "Llama server flags can't be read as command-line flags (No closing quotation). Check its quotes.",
        "Llama URL must start with http:// or https://.",
    ]
