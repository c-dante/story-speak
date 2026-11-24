import json
import os
import shlex
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from urllib.parse import urlparse

from story_speak.core.schema import Sampling

SETTINGS_PATH = Path(os.getenv("STORY_SETTINGS", Path.home() / ".config" / "story-tts" / "settings.json"))


@dataclass
class Settings:
    work_root: str = "work"
    voices: str = "voices"
    llm_url: str = "http://localhost:8080/v1"
    llm_model: str = "qwen3.5"
    llm_model_path: str = ""
    llm_chat_template: str = ""
    llm_context: int = 8192
    llm_args: str = ""
    writer_url: str = "http://localhost:8081/v1"
    writer_model: str = "writer"
    writer_model_path: str = ""
    writer_chat_template: str = ""
    writer_context: int = 16384
    writer_args: str = ""
    writer_temperature: float = 0.8
    llama_server: str = "llama-server"
    llama_args: str = ""
    tts_url: str = "http://127.0.0.1:8090"
    chatterbox_server: str = ""
    chatterbox_args: str = ""
    render_seed: int = 42
    render_temperature: float = Sampling().temperature
    render_top_p: float = Sampling().top_p
    render_top_k: int = Sampling().top_k
    render_repetition_penalty: float = Sampling().repetition_penalty


def load_settings(path: Path = SETTINGS_PATH) -> Settings:
    if not path.exists():
        return Settings()
    known = {f.name for f in fields(Settings)}
    return Settings(**{k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k in known})


def save_settings(settings: Settings, path: Path = SETTINGS_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")


# Each problem names the setting and how to fix it; an empty list means the settings are usable.
def settings_problems(settings: Settings) -> list[str]:
    problems = []
    if not Path(settings.work_root).parent.is_dir():
        problems.append(f"Work directory's parent {Path(settings.work_root).parent} does not exist.")
    if not Path(settings.voices).is_dir():
        problems.append(f"Voice library {settings.voices} does not exist.")
    for label, value in [("Llama model", settings.llm_model_path), ("Chat template", settings.llm_chat_template),
                         ("Writer model", settings.writer_model_path), ("Writer chat template", settings.writer_chat_template)]:
        if value and not Path(value).is_file():
            problems.append(f"{label} {value} does not exist.")
    for label, args in [("Llama server flags", settings.llama_args), ("Llama flags", settings.llm_args), ("Writer flags", settings.writer_args),
                        ("Chatterbox server command", settings.chatterbox_server), ("Chatterbox flags", settings.chatterbox_args)]:
        try:
            shlex.split(args)
        except ValueError as e:
            problems.append(f"{label} can't be read as command-line flags ({e}). Check its quotes.")
    for label, url in [("Llama URL", settings.llm_url), ("Writer URL", settings.writer_url), ("Chatterbox URL", settings.tts_url)]:
        if not url.startswith(("http://", "https://")):
            problems.append(f"{label} must start with http:// or https://.")
    if endpoint_port(settings.writer_url) == endpoint_port(settings.llm_url):
        problems.append("Writer URL uses the same port as the llama URL. Give the writer its own port (e.g. 8081).")
    for label, context in [("Llama context", settings.llm_context), ("Writer context", settings.writer_context)]:
        if context < 2048:
            problems.append(f"{label} must be at least 2048 tokens; the write prompt alone needs several thousand.")
    if not 0 <= settings.writer_temperature <= 2:
        problems.append("Writer temperature must be from 0 to 2; 0.7–0.9 suits prose, 0 is flat and repetitive.")
    if not isinstance(settings.render_seed, int) or settings.render_seed < 0:
        problems.append("Render seed must be a whole number, 0 or more.")
    if not 0 < settings.render_temperature <= 2:
        problems.append("Render temperature must be above 0 and at most 2; Turbo's default is 0.8, lower is steadier.")
    if not 0 < settings.render_top_p <= 1:
        problems.append("Render top-p must be above 0 and at most 1; Turbo's default is 0.95.")
    if settings.render_top_k < 1:
        problems.append("Render top-k must be 1 or more; Turbo's default is 1000.")
    if not 1 <= settings.render_repetition_penalty <= 2:
        problems.append("Render repetition penalty must be from 1 to 2; Turbo's default is 1.2.")
    return problems


def endpoint_port(url: str) -> int:
    parsed = urlparse(url)
    return parsed.port or (443 if parsed.scheme == "https" else 80)


def sampling(settings: Settings) -> Sampling:
    return Sampling(
        temperature=settings.render_temperature, top_p=settings.render_top_p, top_k=settings.render_top_k,
        repetition_penalty=settings.render_repetition_penalty,
    )


# Builds Settings from form text by field name, turning numeric fields into numbers; a field that isn't a number is
# reported, not saved, and one the form leaves out keeps its default.
def settings_from_form(values: dict[str, str]) -> Settings:
    parsed = {}
    numbers = {int: "a whole number", float: "a number"}
    for field in fields(Settings):
        if field.name not in values:
            continue
        value = values[field.name]
        text = str(value).strip()
        if field.type not in numbers:
            parsed[field.name] = text
            continue
        try:
            parsed[field.name] = int(text) if field.type is int else float(text)
        except ValueError:
            raise ValueError(f"{field.name.replace('_', ' ').capitalize()} must be {numbers[field.type]}, not “{value}”.")
    return Settings(**parsed)
