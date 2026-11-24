# Testing

```sh
uv run pytest
```

The suite runs in about ten seconds and needs no model service: llama, the writer and Chatterbox are faked at their
HTTP clients, and Whisper where a test needs a transcript. Most tests open with a `# Catches …` comment naming the
failure they guard against; new ones should too.

What it covers:

- **Text:** segmentation, cleanup checks, quote conversion, chunking and normalization rules, chapters.
- **Cast and script:** attribution label handling, cast building and merging, carry-over, script and cast edits, the
  question flow and reviews.
- **Audio:** chunk naming, voice resolution, voice effects (strength scaling, what built-ins do to real audio, which
  effect each line is heard through, the library's rules), the voice lab's audio analysis.
- **Effects page:** building an effect step by step, previewing, saving, and refusing to rename or delete one in use.
- **Runtime:** the job queue, profiling of job steps, and the checks that decide which server process may be stopped.
- **Web:** `test_webapp.py` drives the real routes through FastAPI's `TestClient`, with the job runner kept off the
  real job file (`tests/conftest.py`).

Test text comes from Arthur Conan Doyle's *The Adventures of Sherlock Holmes* (1892, public domain), quoted or lightly
adapted, so names and lines stay consistent across files: Holmes, Watson as the first-person narrator, Irene Adler,
Lestrade, and `bohemia` as the story folder. Keep new fixtures in that world, and in the public domain.

Tests import each other's fakes (`from test_jobs import FakeServices`), which works because pytest puts `tests/` on
the path.
