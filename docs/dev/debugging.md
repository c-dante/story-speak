# Profiling and databases

## Profiling

The Profiling page turns sampling with [pyinstrument](https://pyinstrument.readthedocs.io) on and off while the viewer
runs. Times are wall clock, so a wait on llama, Chatterbox or the database shows up against the call that waited.

- **Requests:** while it's on, each request is sampled in the thread that serves it, and one that takes 50 ms or more
  (`SLOW_REQUEST_SECONDS` in `profiler.py`) saves its own report, named for its route: `GET-story-name-tab` is any
  story tab. Faster requests, such as the banner's polling, save nothing. The Profiling page doesn't sample itself.
- **Job steps:** every step that starts while it's on (`story_speak.pipeline`, `story_speak.lab.cli`) samples its main thread and saves a
  report when it ends or is stopped.
- **Reports:** listed newest first or slowest first, with their time. Each opens pyinstrument's page in a new tab: a call
  tree, and a timeline to read as a flame graph. They're kept in `~/.cache/story-tts/profiles/`, the newest 200.
- **Restarts:** a `--reload` restart of the viewer turns profiling off.

## Databases

The Databases page (`/debug/db`) lists every story's, branch's and voice lab's SQLite file with its collections, rows,
size and orphaned records. Opening one shows:

- **Collections:** each with its rows, size and when it last changed; click one to page through its rows, each body as
  formatted JSON.
- **Query:** one SQL statement on a read-only connection (up to 500 rows), with examples to start from. Bodies are
  JSON, so `json_extract` and `json_each` aggregate over them.
- **Orphaned records:** records naming a file that's gone from the folder, most likely deleted by hand: a take's render
  record without its wav, or a lab source, delivery clip or preview without its audio. **Clear** removes those records
  and nothing else.

