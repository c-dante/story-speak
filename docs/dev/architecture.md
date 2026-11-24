# Architecture

story-speak is one Python package (`src/story_speak`) behind a server-rendered web app. It owns the story's text, its
script and the audio files. The models it needs run as separate HTTP services that it starts, watches and stops, but
never imports.

## The flow

```
story.txt
  → clean      llama fixes grammar, quotes and translation, paragraph by paragraph      text/cleanup
  → segment    narration and dialogue spans at quotation marks (no model)              text/segment
  → cast       llama lists characters and aliases; you merge and assign voices         cast/attribution
  → attribute  llama labels speaker, delivery and tags; code rules override it         cast/attribution, cast/speakers
  → chunk      NeMo normalizes text and packs spans into TTS-sized chunks (no model)   text/text_prep
  → render     Chatterbox speaks each chunk; Whisper checks it; ffmpeg stitches        audio/render, audio/asr
story.mp3
```

Every pass writes a record you can read and edit, and resumes where it stopped. What each pass reads and writes is in
[running a story](../guide/running-a-story.md#the-passes).

## Package layout

| Package | Holds |
|---|---|
| `core` | `schema` (every record's pydantic model), `store` (the only code that reads or writes records), `record_db` (the SQLite file under it), `settings`, `profiler`, `util` |
| `text` | cleaning, segmenting, chapters and the text normalization `chunk` uses |
| `cast` | characters, speaker attribution, script edits, questions and reviews, chapter summaries |
| `narrative` | the Narrative Lab: branches and the plan/write turn harness |
| `audio` | rendering, the Whisper word check, voice effects (`effects`: the transform catalogue, chain builder and library; `voice_changes`: which effect each line is heard through), voice resolution, ffmpeg processing |
| `lab` | the voice lab: its CLI steps (`cli`), audio analysis, views and job steps |
| `runtime` | the job queue, story job steps, the model services and the llama client |
| `web` | the FastAPI app, its routes, view helpers, templates and static files |
| `tools` | offline helpers the app doesn't call |
| `pipeline` | the `story-pipeline` CLI: one subcommand per pass |

`web` uses everything and `audio` only `core`. The layering isn't clean yet; four imports run the other way, each inside
a function or worth moving:

- `core/store` → `text/text_prep` (`paragraphs_to_chunk`)
- `text/chapter_finder` → `cast/attribution` (`describe_cast`, `strict_object`)
- `narrative/branches` → `web/views` (`cast_of`, `chapter_ranges_of`, which belong in `core` or `cast`)
- `runtime/story_jobs` → `pipeline` (`render_needs_chatterbox`)

Tests live in `tests/`, one file per module or feature, plus `test_webapp.py` driving the real routes.

## Jobs

Anything slow runs as a job, one at a time, so story passes and voice lab work never share the GPU (`runtime/jobs`).
A job is a list of steps, and each step is a subprocess: `python -m story_speak.pipeline <pass> …` for story passes
(`runtime/story_jobs`) and `python -m story_speak.lab.cli <step> …` for the voice lab (`lab/jobs`). A step can hold a
service while it runs, so the Services page refuses to stop a model a job is using. Steps run in the viewer's working
directory, so relative paths in Settings mean the same to both.

## External services

Three services run outside the package, each found by URL in Settings. `runtime/services` starts them, checks their
health, and stops only the process group it started, or a `llama-server` found on the configured port.

### llama and writer

Two `llama-server` instances (llama.cpp), built from Settings into one command line each. story-speak calls their
OpenAI-compatible `POST /v1/chat/completions`:

- **llama** answers the labelling passes at temperature 0 with thinking off (`runtime/llm`). Speaker choice asks for
  one token with `logprobs` and reads the probability of each cast member directly (`cast/speakers`).
- **writer** writes the Narrative Lab's prose at its own temperature.

### Chatterbox

Chatterbox Turbo runs in its own folder and environment, which story-speak never installs or updates. The Services
page starts it the way it starts llama-server: the Chatterbox server command and flags from Settings, plus `--host`
and `--port`, run from the program's folder when it's a full path. story-speak needs two routes:

| Route | Request | Response |
|---|---|---|
| `GET /health` | | `200` once the model is loaded |
| `POST /synthesize` | JSON: `text`, `voice` (absolute path to a reference wav, or `null` for the built-in voice), `continue_from` (absolute path to the previous chunk's wav, or `null`), `seed`, `temperature`, `top_p`, `top_k`, `repetition_penalty` | `200` with a WAV body; `400` with a message for bad input |

`voice` and `continue_from` are file paths, so Chatterbox must see the same filesystem as the viewer.

### Whisper

Whisper isn't a service: `audio/asr` runs faster-whisper on the CPU inside the job that needs it, from the Hugging
Face cache when the model is already there.

## Storage

A story is a folder holding `story.db` (SQLite) plus its original text, audio and logs; a voice is a folder holding
`voice.db`, its clips and its lab's sources. Records are documents or keyed rows inside the database, named like the
files they replaced (`cast.json`, `attributed.jsonl`). See [setup](../guide/setup.md#storage).

## The web app

Server-rendered Jinja over FastAPI, with htmx and idiomorph for partial updates, and no build step. Routes stay thin;
view helpers in `web/views` and `lab/views` shape data for templates. The [viewer UI guide](viewer-ui-guide.md) holds
the patterns and the bugs that taught them, and the [field notes](fastapi-htmx-field-notes.md) the general approach.
