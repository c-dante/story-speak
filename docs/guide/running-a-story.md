# Running a story

The viewer runs every pass for you (see [the viewer](viewer.md)). This page is the pipeline underneath it, as the
`story-pipeline` command.

## Run a story

```sh
uv run story-pipeline run path/to/story.txt work/my-story --limit 20
```

`run` walks through every pass in order and skips passes whose output is newer than their input. After `clean`,
`cast` and `attribute` it stops at a checkpoint: continue, answer the open questions first, or stop.

| Option | Effect |
|---|---|
| `--limit N` | render only the first N chunks, for a quick listen |
| `--until <pass>` | stop after `clean`, `segment`, `cast`, `attribute` or `chunk` |
| `--ask-timeout S` | seconds to wait for an answer before taking the default (120); `0` never asks |
| `--continuity rolling\|fixed` | `rolling` (default) starts each chunk from the end of that voice's previous chunk; `fixed` always starts from the reference clip |
| `--max-chars N` | chunk size limit; defaults to the TTS engine's (300 for Turbo, which stops at about 40 s of audio) and can't exceed it |

What `run` redoes when things change:

- Editing the story makes `clean` re-clean the paragraphs that changed.
- A changed `cleaned.txt` makes `segment` run again.
- Changed segments make `attribute` redo only the paragraphs whose spans changed; the rest of the script and its edits stay.
- `carry` (Carry script over on the Segments and Script tabs, or Update script on one paragraph, which works at once and touches only that paragraph) is the no-model alternative to `attribute` for small fixes: it moves the script onto changed segments by matching lines on their text, so speakers, deliveries, sounds, skips, hand edits, voice changes and open speaker questions follow their lines, even when paragraph numbers shift. A dialogue line with no match gets a speaker only from the text's own speech tags, otherwise it stays `unknown` and flagged, and a rewrite whose source changed is flagged too. The previous script is kept as `attributed.jsonl.before-carry`. It only runs when you start it.
- Answering questions in `review` makes `chunk` run again.
- `render` always runs, but only generates chunks it doesn't already have.
- `cast.json` is never rebuilt automatically, and once it exists it counts as up to date: it holds your edits, and a
  segment run doesn't change who's in the story. `cast --fresh` (Start cast over) rebuilds it from scratch.

## The passes

Each pass can also be run on its own: `uv run story-pipeline <pass> ...`.

| Pass | Reads | Writes | What it does |
|---|---|---|---|
| `clean <story> <work>` | story | `original.txt`, `cleaned.jsonl`, `cleaned.txt` | Splits the story into paragraphs at blank lines, or at single line breaks; hard-wrapped text (lines broken at one width) is rejoined, ending a paragraph where the next line's first word would have fit or the next line is indented. Converts <bracketed> thoughts, 'single-quoted' dialogue and curly quotes that came through as `?` (`?Hi,? she said`, `can?t`) to double quotes and apostrophes in code, so a thought is a line the thinker says, then has the model fix grammar, tense and awkward translation, put all dialogue in double quotes, spell out feet and inches, and make stammers and shorthand speakable. Flags rewrites that drop numbers, change length a lot, lose quotes, or leave single quotes, and retries those once. |
| `segment <work>` | `cleaned.txt` | `segments.jsonl` | Splits paragraphs into narration and dialogue spans at quotation marks. No model. |
| `cast <work>` | segments | `cast.json` | Lists characters and their aliases. Characters found again under the same name combine; nothing else merges on its own, so entries that are one person are merged by hand on the Cast tab. Asks who the first-person narrator is, from the names the excerpts guessed (default: unnamed, so no character is folded in on a guess). A named narrator's spoken lines show under their first name in the viewer and their narration stays `narrator`; the files keep `narrator` for both. Each speaker gets the library voice named after them (folder `holmes` for Holmes), otherwise the built-in voice; change voices on the Cast tab. |
| `attribute <work>` | segments with hand edits, cast | `attributed.jsonl` | For each paragraph with dialogue, labels the speaker, delivery and event tags, and suggests dropping or rewriting "she said" narration. It only drops narration of up to 6 words with a speech verb ("whispered Tom softly") on its own; any other drop or rewrite waits on the Script tab as a suggestion, with the line unchanged. Paragraphs without dialogue skip the model. Rules in code then override the model wherever the text is explicit: "I said" means the narrator, "Holmes replied" means Holmes, "she" or "he" never means the narrator, pure tags like "She asked me," are dropped, and "He smiled and said," becomes "He smiled.". The speaker of every other line is chosen by asking the model "who says the marked line?" with the cast as choices. Its probability for each choice is read directly, and each question is asked in both option orders to cancel position bias. Lines under 65% confidence (`SPEAKER_CONFIDENCE` in `speakers.py`) are flagged for review. |
| `chunk <work>` | attributed | `chunks.json` | Normalizes text with NeMo (numbers, units, "15s" → "fifteens"), merges consecutive spans with the same speaker, delivery and kind (so a first-person narrator's quoted lines stay apart from their narration), and packs them into chunks without crossing paragraphs. A span too long for one TTS call is split, and each chunk lists which part of which span it holds. The file records the text plan (normalizer, size limit, pauses) the TTS engine set and a fingerprint of each paragraph's script, so a rerun only redoes paragraphs whose script changed or went away (`--fresh` redoes all; a changed text plan redoes all). No model. |
| `render <work>` | chunks, cast | `audio/*.wav`, `story.mp3` | Synthesizes each chunk with Chatterbox Turbo and joins them with fixed pauses: 0.4 s between chunks, 0.9 s between paragraphs. |
| `review <work> [--kind K]` | `questions.jsonl` | the pass's files | Asks again any question that took its default. Kinds are `clean`, `narrator` and `span`. |
| `chapters <work>` | cleaned, cast, attributed (for who speaks) | `chapter_suggestions.json` | Has llama propose chapters with titles from scene changes, to accept on the Chapters tab. Not part of `run`. |
| `summarize <work> [--only N]` | `chapters.json`, attributed, cast | `chapters.json` | Writes each chapter's story beats from its script with llama, for the chapters named (counted from 1) or every one without a current summary. Not part of `run`. |
| `describe <work> --speaker Holmes` | `chapters.json`, attributed, segments, cast | `cast.json` | Writes one speaker's cast description with llama: a few plain words on how they look, then on how they come across, from their lines and the paragraphs they're in (the narrator's own narration for `narrator`); story content stays in the chapter summaries. The Cast tab's ✦ Describe. Not part of `run`; stories only. |
| `plan <branch> --direction "…"` or `--scene s2 [--from t4]` | the story so far's summaries, `branch.json`, cast, `scenes.jsonl` | `scenes.jsonl` | Narrative Lab: has llama plan the next scene as turns from a loose direction, or plan a scene again, keeping the turns before `--from`. Branches only. |
| `populate <branch> [--scene s2] [--only t3,t5]` | `scenes.jsonl`, the story so far's prose and script | `scenes.jsonl` | Narrative Lab: has the writer write a scene's turns without text (or the named ones again), one paragraph each, carrying on from the text before. Branches only. |

Pass `--fresh` to `clean`, `cast` or `attribute` to discard that pass's previous output. `clean --only 3,9-12` cleans
just those paragraphs again, even if they're done; add `--from-cleaned` to clean their current cleaned text (your edits)
instead of the story's.

## Questions and review

When a pass hits a problem, it asks inline and waits `--ask-timeout` seconds. If you don't answer, it takes the default
and records the question as open in `questions.jsonl`, and `review` will ask it again later. Once you start typing, the
timeout stops. The edit option opens `$VISUAL` or `$EDITOR`.

| Question | Options (default first) |
|---|---|
| A flagged clean rewrite, shown next to the original | keep original (its quotes converted in code) · accept · edit |
| Who the first-person narrator is, with how many excerpts named each guess | unnamed · any guessed name (folds in the one character who goes by it) |
| An uncertain dialogue speaker, with surrounding lines | the model's guess · any cast member |
| Narration the model labeled badly | keep · drop · rewrite |

Edit text through `review`'s edit option, not in `cleaned.txt` directly: answering a clean question rewrites that file.

