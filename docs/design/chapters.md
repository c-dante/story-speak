# Chapters (spec, partly built)

Built: the question framing, `chapters.json` with Suggest, start, merge and rename, the Chapters tab with its cells,
filters and range actions, the chapter filter and dividers on Clean, Segments, Script, Chunks and Questions, and the
`summarize` pass (`summarize.py`). Not built yet: the "working…" note on rows, and Output's "One part per chapter".

A chapter names a range of a story's paragraphs, usually from one scene break to the next, with a summary of who is in
it and what happens. Chapters are an overlay, for organization and as seeds for generation: they help you find your
way around a story and act on part of it, but the passes still run over the whole story, each pass's status stays a
whole-story status, and nothing about the audio changes at a chapter start.

Generated scenes and branch stories (the Narrative Lab) will be units of work with their own segments, script and
audio. They get their own structure when that's designed. Chapter summaries and the cast are what they will start from.

## Why

Once a story is broken down, fixing part of it means knowing which tabs and passes cover it: find the paragraph on
Clean, Segments or Script, re-attribute it, re-chunk it, then render the outdated chunks. Each tab shows the whole
story in pages of 40, so a long story has no landmarks. Chapters give each range a name, and in one row they show
what's left to do in that range, with the range actions already scoped to it.

## What a chapter is

- **Anchored to the original text.** A chapter starts at an *original* paragraph (`CleanedParagraph.paragraph`, the
  number before clean splits anything). Clean can split one paragraph into several, so segment numbers shift after a
  re-clean, but the original numbers stay the same. Each tab converts the range to its own numbers through
  `paragraph_map` (segment, script) and each chunk's paragraph (chunks). The original isn't expected to change much;
  when it does, the change flows through the passes as usual, and the fingerprints below mark what depended on it.
- **Contiguous and complete.** Chapters cover the story end to end with no gaps or overlaps, so only start points are
  stored: a chapter runs until the next one starts. A story with no chapters is treated as one chapter covering all of it.
- **Optional.** No page requires them. Without `chapters.json` every tab works as it does today.

### `chapters.json` (kind: source)

```json
{
  "chapters": [
    {
      "start": 0,
      "title": "Baker Street",
      "summary": {
        "cast": ["narrator", "Holmes"],
        "beats": ["I call on Holmes at Baker Street", "Holmes reads my recent travels from my boots"],
        "blurb": "Watson calls on his old friend Holmes, who has news of a client arriving that night.",
        "made_from": "<fingerprint of the chapter's script>"
      }
    }
  ]
}
```

- `start` is an original paragraph number, and starts are unique and ascending. Chapter 1 always starts at 0.
- `title` is yours to edit. A suggested chapter gets its heading line as its title (when it has one), otherwise "Chapter N".
- `summary` is optional. `cast` is every speaker with a line in the range, narrator included, in order of first line.
  `beats` is a short list in story order: the details of what happens, kept to give a model the story so far when it
  generates new content, and folded away on the Chapters tab since they're spoilers. `blurb` is what the chapter list
  shows: at most three sentences on who's involved and the situation, without how it turns out. Both come from one
  llama call; a summary without a blurb (made before blurbs existed) counts as outdated. `made_from` combines the `AttributedParagraph.fingerprint()` of each paragraph
  in the range, the same fingerprint chunk uses, so any script change in the chapter (an edit, a re-attribution, a cast
  merge moving lines) marks the summary outdated.

## Making chapters

- **Suggest:** code, no model. It splits at paragraphs that are only a break mark (`***`, `* * *`, `---`, `#`, `~`) and
  at heading lines (`Chapter 3`, `Part II`, `Chapter Three: Baker Street`). If there are no breaks, it suggests nothing
  and says so. You run Suggest from the Chapters tab. It never runs on its own and never overwrites chapters you
  already have; with chapters present it offers to replace them, after a confirmation that names what is lost (titles
  and summaries).
- **Find with llama** (`chapters` pass, `chapter_finder.py`): for stories with no break marks or headings. llama reads
  the cleaned text in windows of about 12,000 characters, each overlapping the last by a few paragraphs, numbered by
  original paragraph and marked with who speaks in each when the script has it. For each scene change (a jump in
  time, a new place, a different set of characters once a scene has ended) it gives the paragraph, a two-to-five-word
  title and the reason. Starts outside the window are dropped, as is a start within 3 paragraphs of one already found
  (the same change seen from two windows), and the first chapter always starts at 0. The result goes to
  `chapter_suggestions.json` (derived); the Chapters tab lists it with each paragraph's opening words, and you Add
  suggestions one at a time (a chapter you titled keeps your title), Use them all in place of the chapters, or
  Dismiss them. They're marked "found before the text changed" once the cleaned text is newer.
- **By hand:** "Start a chapter here" on each Clean card (Clean is numbered by original paragraph, so a chapter can
  only start where an original paragraph does), "Merge with previous" and a title field on each chapter row.
  Splitting a chapter keeps its summary on the first half and marks both halves' summaries outdated.
- **Summarize:** an optional pass, `summarize`, run per chapter or for every chapter without a current summary. It
  works from the chapter's script, the cleanest version of the story: lines with their speakers, hand edits
  applied, dropped narration left out. `cast` comes from the script in code. llama
  writes only the `beats`, given the script as `Speaker: line`, the cast descriptions (`describe_cast`) and the
  previous chapter's beats for continuity. A chapter with paragraphs not attributed yet can't be summarized; the row
  says to attribute first. It's never part of "Run everything out of date".

## The Chapters tab

The first tab once a story has chapters. It follows the lab's list rules (`docs/viewer-ui-guide.md`, "Lists you work
through").

- **One row per chapter:** title, the paragraph range, the summary (cast as speaker-coloured names, beats as a short
  list), and a strip with one cell per pass coloured by that pass's state *within the range*:

  | Cell | Counts, within the range | Opens |
  |---|---|---|
  | clean | flagged paragraphs (`problems`), and paragraphs not cleaned yet | Clean |
  | attribute | paragraphs not attributed or whose spans changed since ("to attribute again"), and lines that need review | Script |
  | chunk | paragraphs whose script changed since chunking, or never chunked | Chunks |
  | render | chunks that are outdated, not rendered or broken | Chunks |
  | questions | open questions whose paragraph is in the range | Questions |

  Each cell opens its tab filtered to the chapter and to the work it counts. Segment has no cell of its own: a changed
  span shows under attribute.
- **Story order, split by filters.** Chapters are temporal, so they're never regrouped: no "Done" section, no tint.
  The chips above them, one per cell plus "clear", count the chapters with work in each and hide or show them with the
  lab's click/shift-click behaviour.
- **Range actions on each row,** using the paragraph and chunk ranges the passes already accept:
  - Re-attribute the chapter (`attribute --only <range>`), after a confirmation that hand edits to it are replaced.
  - Re-chunk the chapter (`chunk --only <range>`).
  - Render what's not current in the chapter (`render --only <its outdated, missing and broken chunks>`).
  - Stitch the chapter as a part (the Output tab's Parts with the chapter's chunk range, so the file is named by its
    chunk range like any part: `parts/story_11-19.mp3`).
  - Summarize again.

  A row shows a "working…" note for jobs that target its range, from the job's targets (as the lab does), not from the
  button's response.
- **Explanations sit behind ⓘ,** not in paragraphs between rows.

## Chapters in the other tabs

- **A chapter filter** beside each tab's search: a dropdown of chapter titles, kept in the URL (`?chapter=2`) and in
  the tab's remembered page. Search and paging work inside it.
- **Chapter headings in the lists:** where a chapter starts, Clean, Segments, Script and Chunks show its title as a
  divider that links to its row on the Chapters tab.
- **Output Parts:** "One part per chapter" fills the parts field with every chapter's chunk range.

## What it doesn't change

- Pass status (`Story.status`) and "Run everything out of date" stay whole-story.
- No pass reads `chapters.json`, except `summarize`. Chunks still never cross paragraphs, so chapter boundaries need
  nothing from chunking.
- Audio: no pause, marker or file split at a chapter start. A break-mark paragraph (`***`) is handled by clean and
  segment like any other paragraph.

## Questions: problem, answer, effect

A question reaches its chapter through its paragraph. Questions already are a wrapper over a discriminated type:
`QuestionRecord` holds a `ReviewQuestion` picked by `kind`, and each kind has one strategy (`Review` in `reviews.py`)
that knows how to settle and apply it. What's missing is a common framing every kind fills in the same way, so the
Questions tab and the Chapters tab can show and filter any question without knowing its kind:

| Part | Means | Today |
|---|---|---|
| problem | what's wrong, and where: an original paragraph, or the whole story | `title` and `context` as free text; the paragraph sits in each kind's `data`, in that kind's numbering |
| answer | the options, with the default | `options`, `default` (unchanged) |
| effect | what each option changes in the files, and which passes then redo what | `apply_to_files` and `rerun_from`, not shown before you answer |

- **Where:** each `Review` gives `paragraph(files, question) -> int | None` in original numbering. Clean questions already
  use it; span questions use segment numbers and convert through `paragraph_map`, at read time, so a
  re-clean that shifts segment numbers can't leave a stale number stored. Merge and narrator questions return None:
  they're about the whole story and show in a "Whole story" row above the chapters.
- **Effect:** each `Review` describes each option's effect in a sentence ("moves 3 lines to Irene; chunk redoes
  paragraph 11", "keeps the original; segment runs again"), shown beside the option before you answer.
- **A question about a chapter itself** (none planned) would be one more kind whose `paragraph` is the chapter's start.
