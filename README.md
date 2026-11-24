# story-speak

Turns a text story into a multi-voice audiobook. Import a story as it is (messy, translated, mixed quoting), and
story-speak cleans it, finds the chapters and characters, works out who says each line and how, gives every speaker
a voice, and renders and stitches the narration.

Every step writes a record you can read and edit in the browser, and every step resumes where it stopped, so fixing
one line never means starting over.

```
story.txt → clean → segment → cast → attribute → chunk → render → story.mp3
```

## How it works

story-speak is a FastAPI + htmx web app with a pipeline behind it. The models run as separate local services that
story-speak starts and talks to over HTTP:

- **[llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`** cleans text, lists characters, attributes
  speakers and summarizes chapters. A second instance writes prose for the Narrative Lab.
- **[Chatterbox Turbo](https://github.com/resemble-ai/chatterbox)** speaks each chunk from a reference clip of the
  speaker's voice. It's installed on its own and started from a command in Settings, like llama-server; story-speak
  never imports it.
- **[faster-whisper](https://github.com/SYSTRAN/faster-whisper)** runs in-process on the CPU, checking each take says
  the words it should.

Alongside the pipeline:

- **Voice lab:** cut delivery clips (tender, angry, amused, …) from one long recording of a speaker.
- **Narrative Lab:** branch a story and write new scenes.

## Quick start

You need Python 3.12, [uv](https://docs.astral.sh/uv/), ffmpeg, `llama-server` with a `.gguf` model, and Chatterbox
installed with a script that serves it over HTTP.

```sh
uv sync
uv run story-speak        # http://127.0.0.1:7861
```

Open Settings to point at your models and the command that starts Chatterbox, start the services on the Services page, then add a
story. [Setup](docs/guide/setup.md) has the details.

## Docs

**Using it**

- [Setup](docs/guide/setup.md): install, settings, model services, storage, logs
- [The viewer](docs/guide/viewer.md): every tab, and the JSON API
- [Running a story](docs/guide/running-a-story.md): the passes, the `story-pipeline` CLI, questions and review
- [Voices and the voice lab](docs/guide/voices.md)
- [Voice effects](docs/guide/effects.md): telephone, distant, ghostly and the rest, and the Effects page that builds them
- [Audio](docs/guide/audio.md): chunk files, render checks, engine parameters, known limits

**Working on it**

- [Architecture](docs/dev/architecture.md): package layout, jobs, the service contracts
- [Viewer UI guide](docs/dev/viewer-ui-guide.md): htmx patterns and the pitfalls behind them
- [FastAPI + htmx field notes](docs/dev/fastapi-htmx-field-notes.md)
- [Testing](docs/dev/testing.md) and [profiling and databases](docs/dev/debugging.md)

**Designs**, built or not: [chapters](docs/design/chapters.md), [Narrative Lab](docs/design/narrative-lab.md),
[storage page](docs/design/storage-tab.md), [voice lab ideas](docs/design/voice-lab-ideas.md).

## AI usage

- **The code:** written with heavy help from AI coding assistants, chiefly Claude Code. A person directed, reviewed and
  tested every change, and the test suite is the bar it has to clear.
- **The app:** the app runs AI models of its own: language models rewrite and label the text, a text-to-speech model
  makes every voice, and a speech recognizer checks the takes. Its output is synthetic speech, and the cleaned text is
  a model's rewrite of the original.
- **Voices:** Chatterbox clones a voice from a short clip. Use only voices you have the right to use, and don't present
  generated speech as a real person's.

## Tip jar

If story-speak is useful to you, tips are welcome at this Coinbase Wallet address. It takes ETH, USDC and other
tokens on Ethereum, Base, Polygon, Arbitrum, Optimism or any other EVM network:

```
0x6632e4f98b5f9acecfd264ab21479c5e2d32e431
```

## Licence

[MIT](LICENSE).
