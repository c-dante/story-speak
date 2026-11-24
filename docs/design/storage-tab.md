# Storage page (spec, not built)

A page for seeing what the pipeline and the voice lab keep on disk, and for clearing what nothing uses any more. It
lists and explains first; it deletes only what you confirm, and never a source of truth.

## Why

Every pass writes intermediates, render caches every take, and the lab keeps every replaced clip and preview. Sizes on
2026-11-04: `work/` about 490 MB (one story 306 MB, 247 MB of it `audio/`; another 153 MB), `voices/` 573 MB (per voice,
`lab/sources` 30–67 MB, `lab/bundles` up to 67 MB, `lab/replaced` up to 43 MB). Nothing shows this
today, and the only cleanup is the unused-wav sweep at the end of a full render.

## What is stored, by kind

Each file belongs to one kind; the kind decides what the page may offer to delete.

| Kind | Meaning | Offered for deletion |
|---|---|---|
| source | your input or your decisions: can't be made again | never |
| derived | a pass's output; rerunning the pass makes it again | no (listed with size only) |
| cache | made to save time; safe to lose, costs time to remake | only the unused part |
| history | superseded rows or replaced files kept for undo or review | yes, with what's lost named |
| leftover | debris from a crash or a migration | yes |

### Story (`work/<story>/`)

| Path | Kind | Unused when |
|---|---|---|
| `original.txt`, `story.db` (every record: cast, script, edits, answers, chunks, render records) | source | never; records keep one row per key, so there are no superseded rows |
| `pre-sqlite/` | leftover from taking in a folder from before the database | always, once the story looks right |
| `dramatized.jsonl` | leftover from the retired dramatize feature | always |
| `audio/*.wav` and their render records | cache | not named by any chunk's current key (left by `--only` and `--limit` renders, and by chunks that moved) |
| `audio/*.wav` for an outdated chunk | cache | its chunk has newer text or voice; kept until re-rendered so it can be compared, shown separately |
| `audio/*.partial.wav` | leftover | always (a render stopped mid-write) |
| `story.mp3`, `parts/*.mp3` | derived | older than any chunk audio it was stitched from: shown as stale, deletable |
| `logs/` | history | job logs older than the newest per pass |

### Voice (`voices/<voice>/`)

| Path | Kind | Unused when |
|---|---|---|
| `lab/sources/<id>/audio.wav`, `voice.db` (sources, segments, deliveries, delivery settings, previews, profile) | source | never |
| `pre-sqlite/` | leftover from taking in a lab from before the database | always, once the lab looks right |
| delivery clips (`<delivery>.wav`) | source (what stories render with) | never |
| `lab/bundles/*.wav` | cache | no delivery clip, preview or compare row was made from it (its key matches none of the current parts + trim) |
| `lab/replaced/` | history | every replaced clip; offer "keep the newest N per delivery" |
| `lab/previews/` + their preview records | history | previews that are neither the current nor the saved prompt for their delivery |
| `lab/compare/` | cache | always (the comparison grid remakes it) |
| `*.migrated`, `lab/clips/` | leftover | always (the migration says to delete them) |
| `lab/logs/` | history | as for story logs |

### Elsewhere

`old_work/` is listed as one row with its size and no actions; it isn't the pipeline's.

## Page

- A top-level page beside Voices and Services, since it spans stories and voices. Each story's Output tab links to it
  filtered to that story.
- One row per owner (story or voice): total size, reclaimable size, and a bar split by kind.
- Expanding a row shows its categories (the tables above): file count, size, unused count and size, and one sentence on
  what the files are and what deleting them costs ("remade by rendering again, about 6 s a chunk").
- Each category with something unused has "Review": the file list with each file's reason ("no chunk uses this audio",
  "replaced 2026-10-12"), then "Delete these N files (X MB)" behind a confirm that repeats the count and size.
- Superseded rows in an append log offer "Compact": rewrite the file with only the latest row per key, keeping the old
  file as `<name>.jsonl.bak` until the next compaction.

## Rules

- Scan only; nothing is deleted on load. Sizes come from `stat`, so the scan never reads audio.
- Refuse to clean an owner while a job on it is queued or running (the job runner already knows), naming the job.
- Deleted files go to a `.trash/<timestamp>/` folder under `work/` or `voices/`, keeping their paths, with an
  "Empty trash" action. Undo is moving them back; disk is reclaimed only on empty.
- "Unused" is computed by the code that owns the files, never by name patterns alone: chunk audio from
  `chunk_states` keys, bundles from `bundle_key`, previews from the delivery's current and saved prompts.
- Paths the session isn't allowed to read (see the denied-paths memory) are the user's to scan from the viewer; the
  page runs in the viewer, so this doesn't limit it, but tooling and tests mustn't glob into them.

## Shape when built

- `storage.py`: a `Category` protocol (Strategy), one class per row of the tables above, each with `kind`,
  `describe()`, `scan(owner) -> list[Item]` (`path`, `bytes`, `reason`) and `unused(owner) -> list[Item]`. A story and a
  voice each list their categories; the page asks each one.
- `views.storage_summary()`, template `storage.html`, routes `GET /storage[?owner=]`, `POST /storage/<owner>/<category>/
  clean` (to trash), `POST /storage/<owner>/<log>/compact`, `POST /storage/trash/empty`.
- Tests, each catching a named failure: current chunk audio and its sidecar are never unused (and an outdated chunk's
  audio isn't counted as orphaned); compaction keeps exactly the latest row per key and the file still loads; cleaning
  is refused while a job runs on the owner; a cleaned file lands in trash at its own path.

## Open questions

- Trash or delete outright? Trash is safer but holds the space until emptied.
- Compacting `questions.jsonl` loses the answered/settled history the Questions tab lists. Keep it out of compaction,
  or keep only the last row per question id (the history then shows each question's final state only)?
- Outdated chunk audio: offer deleting it, or always keep it until its chunk is rendered again?
- Should render's own end-of-run sweep move to trash too, so a full render can't silently drop a take you wanted?
