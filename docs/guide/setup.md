# Setup

## What you need

- **Python 3.12 and [uv](https://docs.astral.sh/uv/).**
- **ffmpeg** with rubberband, on `PATH`: denoising, voice effects, EQ, stitching and decoding lab recordings.
- **[llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`**, plus a `.gguf` instruct model for the
  labelling passes and, for the Narrative Lab, a second model suited to fiction.
- **[Chatterbox](https://github.com/resemble-ai/chatterbox) installed in a folder of its own**, with its own
  environment and a server script that serves `GET /health` and `POST /synthesize` (see
  [Model services](#model-services)). story-speak never installs, updates or imports it; it only runs the command you
  give it and talks to the server over HTTP.

## Install and run

From the repo root:

```sh
uv sync
uv run story-speak          # the viewer, at http://127.0.0.1:7861
```

Everything below can be done from the viewer. The CLI (`story-pipeline`, `story-lab`) is still there for scripting;
run it in a real terminal so it can ask you questions.

## Settings

Settings live in `~/.config/story-tts/settings.json` (override the location with `STORY_SETTINGS`). The viewer's
Settings tab edits them, and the CLI takes its defaults from them.

| Setting | Purpose | Default |
|---|---|---|
| Work directory | one folder per story | `work` |
| Voice library | voice folders, each with a `default.wav` | `voices` |
| Llama URL | OpenAI-compatible endpoint | `http://localhost:8080/v1` |
| Llama model name | name sent to the server; must match its `-a` alias | `qwen3.5` |
| Llama model file | `.gguf` llama serves | none |
| Llama chat template | `.jinja` passed to `llama-server`, optional; blank uses the one in the model | none |
| Llama context, Llama flags | its context size, and extra `llama-server` flags for it alone | `8192`, none |
| Writer URL, model name, model file, chat template, context, flags | the same for the writer, the model the Narrative Lab writes prose with | `http://localhost:8081/v1`, `writer`, none, none, `16384`, none |
| Writer temperature | how freely the writer samples; every other pass runs at 0 | `0.8` |
| llama-server command | the one command both models are served with | `llama-server` |
| llama-server flags | flags for every model, such as the GPU (`--device Vulkan0 -fit off`) | none |
| Chatterbox URL | the Chatterbox service | `http://127.0.0.1:8090` |
| Chatterbox server command | the program that starts Chatterbox's HTTP server, a name on `PATH` or a full path, with its script if it needs one (e.g. `/opt/chatterbox/.venv/bin/python /opt/chatterbox/scripts/tts_server.py`) | none |
| Chatterbox flags | extra flags for it, optional; `--host` and `--port` are added | none |
| Render seed | base seed for every chunk; part of each chunk's key, so changing it makes every chunk outdated | `42` |
| Render temperature, top-p, top-k, repetition penalty | how freely Turbo samples speech; lower makes mispronounced words rarer and delivery flatter, a higher penalty discourages repeated sounds (Turbo's own defaults are 0.8, 0.95, 1000, 1.2). Part of each chunk's key; a speaker's card can override them | `0.6`, `0.9`, `500`, `1.2` |

Saving checks every path. Relative paths resolve from the folder you start the viewer in.

## Storage

A story's work lives in `work/<story>/story.db`, a SQLite file, and a voice's lab work in `voices/<name>/voice.db`. Names
like `cast.json` or `attributed.jsonl` below are the names of records in that database, not files. Each record is a
document or a set of rows kept one per key (one per paragraph, question or scene), and saving a row replaces the earlier
one. The story's text (`original.txt`), audio and logs stay files beside it. `store.py` is the only code that reads or
writes records, through the database in `record_db.py`.

A folder from before the database takes in its record files the first time it's opened, keeping each file's time as
when that record last changed so what was out of date stays out of date, then moves the files to `pre-sqlite/`. Delete
that folder once the story looks right.

## Model services

Three local services share the GPU. The viewer's Services tab starts and stops them and shows their logs, which are
kept in `~/.cache/story-tts/`.

- **llama:** the instruct model for `clean`, `cast`, `attribute` and the other labelling and summarizing passes
  (`summarize`, `chapters`), and the Narrative Lab's `plan`, with thinking turned off and at temperature 0.
- **writer:** a second llama-server on its own port, holding a model suited to fiction, for the Narrative Lab's
  `populate`, which writes new story a paragraph at a time. It runs at its own temperature (default 0.8; everything
  else runs at 0, which makes prose flat). A full run never needs it.

The Lab's scenes alternate between the two, so run both at once: keep the writer's context at 16k (or add
`-fa on -ctk q8_0 -ctv q8_0` to its flags) and stop chatterbox. Each service's context is a dropdown on the Services
page. See [the Narrative Lab design](../design/narrative-lab.md).

Both are served by one `llama-server` command built from Settings: the model file, alias, context and chat template,
`-ngl 99 --no-mmproj --jinja --reasoning off`, the shared flags, the model's own flags, its port and the viewer's host.
The writer's context defaults to 16384 tokens, since the write prompt carries the story so far and an example chapter.
- **chatterbox:** a Chatterbox Turbo server, started like llama-server from a command in Settings: the Chatterbox
  server command and its flags, then `--host` and `--port`. It loads the model once and serves `render`, the Cast tab's previews and the voice lab's Speak. The contract is in
  [Architecture](../dev/architecture.md#chatterbox).

Whether both fit on the GPU together is yours to judge.

- **Under the viewer:** models are loaded and unloaded only when you start or stop them on the Services page; starting
  one leaves the other running. They keep running when the viewer stops, and it finds them again when it starts. A pass or preview whose model
  isn't running fails with a message naming the model to start; one that is running can't be stopped or swapped out
  until the pass or preview ends, and the Services page says what's using it.
- **From the CLI:** the passes start whichever service they need if it's down, and `render` offers to stop llama first.
  Passes run with `--services external` (as the viewer runs them) only check that their model is up.

Chatterbox and Whisper load from the Hugging Face cache (`$HF_HOME`) without touching the network when the model is
already there. Asking the Hub for a newer copy can hang for minutes on a half-working network. A model that isn't
cached is downloaded once, and the log says so first. Transcription runs Whisper on the CPU inside its job, so it needs
no service.

Stopping a service signals the whole process group that started it. A llama-server you started yourself is found by
its port.

## Logs

Everything that runs in the background writes to a file, and the viewer shows the end of each one:

| Log | File |
|---|---|
| llama | `~/.cache/story-tts/llama.log` |
| Chatterbox | `~/.cache/story-tts/chatterbox.log` |
| Pipeline jobs | `work/<story>/logs/<time>-<pass>.log`, one per run, ending with `[exit N]` |

- **Service logs:** start failures and stops from the viewer are added to them as `[time viewer]` lines.
- **Job logs:** a pass's own errors land in its log, and so does a model that couldn't be started for it.
- **Autoscroll:** each log (every service, and the job log on the Run tab) has its own box that keeps it scrolled to
  the newest line. Scrolling up turns it off, so new lines don't pull you back down; scrolling to the bottom turns it
  back on. Panels keep updating either way.
- **Quiet polling:** health checks and the UI's polling requests (`/health`, `/banner`, `/job`, the Services panels,
  the chunk list) are logged at debug level, in the viewer's terminal and in `chatterbox.log`. llama-server doesn't log
  its health checks.

The viewer's own output goes to the terminal you started it from.

