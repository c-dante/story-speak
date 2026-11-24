# The viewer

Working on the viewer's pages? Read the [viewer UI guide](../dev/viewer-ui-guide.md) first: the htmx patterns it
relies on, and the pitfalls that have bitten it.

```sh
uv run story-speak            # http://127.0.0.1:7861; takes --port, and --host 0.0.0.0 to serve your network
                              # (Chatterbox, when the viewer starts it, listens on the same host)
uv run story-speak --reload   # restarts when files in the story_speak package change
```

With `--reload`, a restart cuts open tabs' live-update connections after a second instead of waiting on them. Each
tab notices the restart when it reconnects and reloads itself. If you have unsent typing or a field focused, it shows
a banner to click when you're ready instead. A restart still drops the job queue, but it remembers what it dropped: each
job that was running or waiting shows as interrupted in the banner until you dismiss it.

A browser view of `work/<story>/`, plus tabs to run the pipeline. While a job runs, a banner above every tab shows its
pass and story, the current step (e.g. "Paragraph 5/13"), a progress bar, the elapsed time, an estimate of the time
left and how many jobs are queued, with a Stop button. When it ends, the banner shows the result for 10 minutes. The
banner, the job log, the Services page and the Chunks tab update when the server reports a change.

- **Stories:** every story, opening on its Chapters tab, with its chapters, script words and lines, rendered audio
  length, branches, open questions, the next pass that isn't up to date, and when it was created and updated (stories and
  voices keep `created` in their database; `updated` is the newest of their records and own files, not logs or audio). A line with its chapter count and characters
  expands to the chapter names and each character's lines. New story opens
  a dialog: pick a `.txt` (UTF-8) and name it (the file name by default). It's copied to `work/<name>/original.txt` and
  the story's Run tab opens; nothing runs until you start a pass. An existing story is never replaced.
- **Run:**
  - **Pass buttons:** queue one pass on the selected story, doing only what's missing or out of date. Clean works
    from the story's `original.txt`. Starting a pass over is on its own tab.
  - **Options:** render only the first N chunks, and the continuity mode.
  - **Jobs:** jobs wait in one queue and run one at a time, so story passes and voice lab work never share the GPU.
    A job is a list of steps (`jobs.py`); story passes become steps in `story_jobs.py`, each logging to
    `work/<story>/logs/`, and lab steps log to `voices/<name>/lab/logs/`. The log streams
    into the tab; Stop kills the running pass and skips the rest of its job, and Cancel drops a queued job. The queue
    lives in the viewer, so restarting it forgets queued jobs. Jobs never wait for answers; their questions take the
    default and stay open (see Questions).
- **Services:** start, stop and logs for llama and Chatterbox.
- **Settings:** the settings above.

The rest of the tabs show the story. Each tab has a toolbar with Refresh and Run for the pass behind it, and for
some passes a Start over button (`--fresh`) that first asks you to confirm what it throws away:

| Tab | Run starts | Start over |
|---|---|---|
| Clean | `clean` | yes |
| Segments | `segment` | no |
| Cast | `cast` | yes |
| Script | `attribute` | yes |
| Chunks | `chunk` | yes |
| Output | `render` | no; has its own render limit and continuity |

Run starts the same background job as the Run tab, and the toolbar shows whether it started.

The Chunks tab compares each chunk's audio with its current text and voice:

| State | Meaning |
|---|---|
| current | a file with this chunk's content key exists |
| outdated | a file sits at this position, made from older text, another voice, or other render settings |
| not rendered | no audio yet |
| broken | the audio fails the speech-rate check |

Counts sit at the top. Each chunk row has a ↻ beside its player (a new audio take, or its first render when it has
none) that generates new audio for that chunk's text as chunked, with a new seed; it doesn't re-chunk. The ↻ beside the
chunk number re-chunks its paragraph (`chunk --only <paragraph>`): it splits and normalizes that paragraph's script again even
when the script hasn't changed, which picks up changes to chunking itself, and the paragraph's audio shows as outdated
if its text changed. Start chunk over does the same for every paragraph. While a chunk job is queued or running, the
chunks of every paragraph it will redo show "re-chunking…" beside their text, and the list refreshes itself until it's
done. Audio badges (outdated, not rendered, broken, rendering, what a broken take said, trimmed pauses) sit with the
player, since they describe the audio, not the text. It also has a details
section showing its file name and what render sent: text, speaker, delivery, voice clip, continuity, seed and take. It
also lists each attempt with what it started from (the previous chunk's file or the reference clip), its seed, length,
speaking rate and verdict. Render keeps this as a record named for each wav, `audio/<chunk>.json`. While a render runs on the story
you're viewing, the tab updates itself: the chunk in progress shows "rendering…", and new audio appears as each chunk
finishes. Audio URLs include the file's modification time, so a fresh take never plays from the browser cache. The "Chunks to
re-render" field comes filled with every chunk that isn't current. "Re-render these
chunks" renders only those, always as fresh takes, and rebuilds `story.mp3` once every chunk has audio. From the CLI:
`render work/<story> --only "4, 9-11"`. The seed and continuity of the last render are kept in
`work/<story>/audio/render.json`, because they're part of each chunk's key. A status bar shows each pass with its counts, whether its output is out of date, and
how many questions are open. The tabs:

- **Chapters:** the first tab; see [the chapters design](../design/chapters.md). A chapter names a range of original
  paragraphs, from its start to the next chapter's, kept in `chapters.json`; a story without one is a single chapter.
  Chapters only organize the story: passes still run over all of it, and the audio has no break at a chapter start.
  - **Making them:** Suggest finds break marks (`***`, `---`) and heading lines (`Chapter 3`, `Part II`), and asks
    before replacing chapters you have. For a story with neither, Find chapters with llama runs the `chapters` pass:
    llama reads the cleaned text and proposes where scenes change, each with a title and a reason, into
    `chapter_suggestions.json`. Nothing changes until you Add a suggestion, Use them all, or Dismiss them. Each Clean card has Start a chapter here; each chapter row has a title field,
    Merge with previous, and its paragraph range (¶ 278–290), which opens the chapter's paragraphs with their opening
    words and a Split here on each.
  - **Each row:** who speaks in it (from the script), and a chip per pass counting what's left within the chapter
    (clean flags, marked paragraphs, paragraphs to attribute and lines to review, paragraphs to chunk, chunks not
    current, open questions). A chip opens its tab filtered to the chapter and to that work (flagged paragraphs,
    paragraphs to review, the worst chunk state). Chapters stay in story order. The chips above them, one per pass plus
    "clear", count the chapters with work in each and hide or show them like the lab's: click toggles, shift+click
    solos.
  - **Range actions:** Re-attribute, Re-chunk, Render what's not current and Stitch as a part, each the story-wide
    action limited to the chapter's paragraphs or chunks.
  - **Summaries:** Summarize on a row (or Summarize what's out of date above them) runs the `summarize` pass. llama
    writes two things in one call: a description of at most three sentences for the chapter list, saying who's
    involved and the situation without giving away how it turns out, and the story beats (spoilers, for generation and
    continuity; folded away on the row under "beats"). Both come from its script (speakers and lines, hand edits applied,
    dropped lines left out), the cast descriptions and the previous chapter's beats; who's in it comes from the
    script, not the model. Any change to the chapter's script marks its summary outdated. A chapter with paragraphs
    not attributed yet can't be summarized.
  - **Branches:** each chapter's end shows where the story goes from there: the next chapter, each branch that
    follows it (↳, opening its Lab), and Branch from here to start one. See [the Narrative Lab design](../design/narrative-lab.md).
  - **On the other tabs:** Clean, Segments, Script and Chunks get a chapter picker beside their search
    (`?chapter=2`) and a divider where each chapter starts; Questions takes `?chapter=` too.
- **Clean:** the original and the cleaned text side by side, with changed words highlighted and flags shown.
  - **Flagged paragraphs:** the flagged chip shows only them (`?show=flagged`). Each flagged card has Accept (the
    cleaned text is fine; clears the flags without touching `cleaned.txt`) and Keep original beside ✎, so most flags
    are settled with one click. Answering a clean question on the Questions tab clears the paragraph's flags too.
  - **Editing:** each paragraph's ✎ opens its cleaned text for editing (a blank line splits it in two), with Keep
    original as the other choice. It is the same change answering its clean question makes, and it answers that
    question if one is open and clears the paragraph's flags. `cleaned.txt` is rewritten, so segment shows as out of
    date. Run segment, attribute (just the paragraphs whose spans changed), chunk and render to carry the edit through.
  - **Clean again:** each card's Clean again queues clean for that paragraph alone, from the story's text, as if it
    had never been cleaned. Save and clean again, in the editor, saves your edit and has the model clean that instead:
    fix the small thing that threw it off and let it do the rest. If the new version fails its checks, your edit
    stays and the job log says why. The card shows "cleaning…" while its job is queued or running and updates when
    it's done.
  - **Tone down exclamation marks:** a checkbox for authors who end most sentences with "!". Clean then keeps "!"
    only where a line is really shouted, alarmed or astonished, and ends other sentences with a period. Saved per
    story in `clean_options.json`; each cleaned paragraph records which way it was cleaned, so changing the choice
    shows clean as incomplete until it rewrites those paragraphs (replacing hand edits to them).
- **Paragraph page:** the "edit" link beside every paragraph (and chunk) opens `/story/<name>/paragraph/<n>`, every
  text layer of one original paragraph on one page: its Clean card, then the Segments and Script cards and the chunks'
  text of each paragraph clean made of it, all editable as on their tabs. A save on one layer redraws the others from
  the files. A line at the top names what's out of date for this paragraph, with a button per text pass: Run segment
  (no model; while it's out of date the later layers are hidden, as their numbers may belong to other text),
  Attribute (just these paragraphs) and Run chunk (no model). Audio stays on the Chunks tab; each chunk links there.
  Previous and Next step through the paragraphs.
- **Moving between tabs:** each paragraph on Clean, Segments and Script, and each chunk, links to the same paragraph
  on the other three tabs. A link is `/story/<name>/<tab>?at=<paragraph>`: it clears the search, opens the page
  holding that paragraph, scrolls to it and outlines it. Clean can split a paragraph, so the Clean tab's numbers
  drift from the others; the links convert between them (`paragraph_map` in `views.py`). So a bad chunk leads to its
  paragraph's Clean, Segments or Script card, where it can be fixed and the later passes run again.
- **Segments:** narration and dialogue spans in different colors.
  - **Editing:** the ✎ after a span changes its words, makes it narration or dialogue, or skips it. Quotes typed into the
    words split the span at them (`p3s1` becomes `p3s1a`, `p3s1b`, …), so speech buried in narration can be pulled
    out. Edits are kept in `segment_edits.jsonl` (one row per paragraph) and apply only while segment still
    gives the paragraph the text they were made against, so rerunning segment keeps them unless the cleaned text
    changed. Undo edits puts the paragraph back as segment split it.
  - **Attribute again:** once a paragraph's spans differ from its script (a hand edit) it shows "to attribute again"
    with an Attribute now button, and the next attribute run redoes just those paragraphs.
- **Cast:** one editable card per speaker.
  - **Fields:** voice, other names (for the narrator: who the narrator is, plus a Speaking voice for their quoted
    lines, whose clips show beside the narration clips) and description, edited in place. Picking a voice
    saves the card at once and reloads its clips, story needs and preview; other fields are saved
    with the card's Save. Characters also have Merge into and Delete.
  - **Cast changes reach the script:** taking a speaker out of the cast moves their script lines, so the script never
    names someone who isn't in the cast and `attribute` needn't run again. Merging moves them to the speaker kept
    (merging into the narrator, or naming the narrator in its question, moves them to the narrator). Delete moves them
    to `unknown` and marks their paragraphs to attribute again (a "to attribute again" badge on the Script tab, and
    the next attribute run does them); a dialog offers to attribute them right away. The lines are flagged for review
    too. Those paragraphs' chunks then show as outdated, and the next `chunk` run redoes just them.
  - **Rendering after a cast change:** render refuses a chunk plan the script has moved past, since its chunks would
    still name the old speaker (rendered in the narrator's voice) or say old lines. A full render from the viewer runs
    chunk first; rendering chunk numbers asks you to run chunk and pick again, since chunk numbers can shift. Voice
    and sampling changes need no rechunk: they're part of each chunk's audio key, so that speaker's chunks show as
    outdated right away.
  - **Add a character:** the form below the cards adds someone the cast pass missed, with a name, other names and a
    description; a name someone already goes by is refused. It starts `cast.json` if the pass never ran. The new
    character gets the library voice named after them, if there is one.
  - **Merge into:** for two entries that are one person, e.g. "The Woman" who turns out to be Irene. Pick the
    character to keep and Merge: the merged character's name and aliases become the keeper's aliases, and the keeper's
    voice, description and sampling stay. Picking the narrator makes the character the first-person narrator: their
    names join the narrator's. The merged character's script lines move to the keeper, so `attribute`
    doesn't need to run again; re-run `chunk`, then render the outdated chunks.
  - **Chatterbox:** the speaker's own temperature, top-p, top-k and repetition penalty, saved in `cast.json`. A blank
    field uses the story's value, shown greyed out. They apply to that speaker's chunks and previews (an unknown
    speaker uses the narrator's), are part of those chunks' keys so only that speaker's chunks show as outdated, and
    each chunk's details show the values it was rendered with.
  - **Clips and needs:** every clip in the speaker's voice folder with a player, and which deliveries the story needs
    from them, with the clip each will use (fallbacks highlighted).
  - **Preview:** the card's Preview section fills in a real line for a delivery. It plays the rendered chunk if there is
    one, otherwise Generate renders the line in that voice through the Chatterbox service, which must be running.
    Sample from script swaps in a random line: the speaker's own in that delivery, else any of theirs, else anyone's
    dialogue. The narrator's preview also picks narration or speaking, to hear either voice. Changing the card's voice
    leaves the preview as it was, so you can generate the same line again to compare. Previews are cached in
    `work/<story>/previews/`.
- **Status chips:** each pass's chip above the tabs links to its tab, filtered to what's left: flagged paragraphs on
  Clean, paragraphs to review on Script, the worst audio state on Chunks.
- **Script:** one line per span, colored by speaker. The "to review" chip shows only paragraphs with a line flagged for
  review or that attribute has to redo (`?show=review`). It shows delivery and tags, strikes out dropped narration, shows
  the original next to rewrites, and highlights spans that need review.
  - **Editing:** each line's left side holds its controls, and any change saves at once: a Skip box at the far left,
    then the speaker (a dropdown for dialogue; narration is always the narrator) with the delivery under it. Saved
    edits are marked "edited" and close any open question about that line.
  - **Suggestions:** when the attribute model wants to skip or reword narration that isn't a short speech tag, the line
    keeps the story's text, is flagged, and shows "Suggested: …" with **Use it** and **Keep the original**.
  - **Re-attribute part of it:** each paragraph's ↻ re-attributes just that paragraph, and the field above the script
    re-attributes any list (`3, 9-12`). The field comes filled with every paragraph whose text changed since it was
    attributed, e.g. one whose dialogue version you just accepted. From the CLI: `attribute work/<story> --only "3, 9-12"`.
    Re-attributing a paragraph replaces your hand edits to it.
  - **After editing:** run chunk, then render the chunks that show as outdated. Starting attribute over discards hand
    edits.
  - **Voice changes:** for a character whose voice changes partway through: picking up a telephone, calling from the
    next room, getting older, turning out to be a ghost. A line's ♪ puts a cast member through a voice effect (one
    from the [Effects page](effects.md)) at a strength from that line on; it holds for all their later lines until
    their next change, and none goes back to the voice as rendered. One effect at a time: a change replaces the one
    before rather than adding to it. The line can be anyone's: the narration where he lifts the receiver can start his
    telephone voice. Saved per story in `voice_changes.json`, each change naming its segment paragraph, line (span id),
    cast member, effect, strength and glide.
    - **Base effect:** a speaker's Base effect on the Cast tab is the effect they start with (the narrator's only
      reaches their spoken lines). A ♪ change replaces it from its line on.
    - **Glide:** a change can arrive gradually instead of at once, moving from the strength before it: over their
      first line from the change ("glide over this line"), or across every line of theirs until their next change.
      Each line takes its share by length, so a chunk is heard ramping from one strength to the next (♪ shows it as
      `size 0.25→1`). Gliding on from another effect starts the new one from 0 (the one before stops there); gliding
      to none fades the one before out. See [voice effects](effects.md#glides) for how it's rendered.
    - **On the line:** each line shows the effect its speaker is heard through (♪ beside delivery), and the changes set
      on it with a × to remove.
    - **Trying it:** each Cast tab Preview has an effect and strength. Changing either replays the take in the preview
      (a rendered chunk or a spoken line) through it, with no Speak and no render; Speak is only for a new line. A
      rendered chunk starts with the effect the script gives it.
    - **No render:** each chunk takes its speaker's effect at its first line. ffmpeg applies it to the chunk's heard
      copy (see Denoise), which the chunk players and the stitch use. Changing an effect, here or on the Effects page,
      never outdates a chunk.
    - **Finding them:** each character's card on the Cast tab lists their changes, linking to the line on the Script
      tab ("line gone" marks a change whose line left the script, "effect gone" one whose effect was deleted; either
      then does nothing). The Segments tab has a "voice changes" filter, and a badge on each such paragraph links back
      to the Script tab.
- **Chunks:** two sections above the list keep text and audio apart. "Text → chunks" reruns `chunk` (splitting and
  normalizing, no model). "Chunks → audio" re-renders the chunk numbers you give as fresh takes with Chatterbox, which
  has to be running. Below them, every chunk with an audio player.
  - **Filtering by state:** the audio counts above the list (current, outdated, missing, broken) are chips; click one
    to show only those chunks, again to show all. Search and paging keep the filter.
  - **Render broken chunks again (with retries):** beside the counts whenever any chunk is broken. It renders every
    chunk broken at that moment with up to three takes each, even when the story has retries off. With retries off,
    the Render these chunks form also has a "with retries" box for the chunks you type.
  - **Retry a take with a problem:** on by default. Turned off (saved per story in `audio/options.json`), render keeps
    the first take of each chunk even when it fails a check, flags it broken, and later full renders leave it alone;
    render it again by number when you want another take.
  - **Trimming pauses:** chunks whose audio has a pause longer than 1.2 s inside it are listed above the chunks with a
    Trim those pauses button, and each one has its own trim. Trimming cuts every such pause down to 0.5 s in the wav you
    have, without rendering again, and re-checks the take (one whose only problem was the pause is no longer broken).
    The seconds cut show as a "trimmed" badge and in `pauses_trimmed` in its render record. Stitch again to hear it in
    the story.
  - **Voice effects:** each chunk shows the effect the script puts it under (♪ beside its delivery), and its player
    plays it through that effect. Effects are set on the Script tab (Voice changes, above), never per chunk.
- **Questions:** pick an open question, see its context, choose an answer (with text for edit or rewrite answers) and
  apply it. Every question says where it is (its paragraph, with links to it on the other tabs, or the whole story)
  and, beside each answer, what that answer changes and what then has to run again ("gives the line to Irene; chunk
  redoes paragraph 11"); each kind's `Review` in `reviews.py` supplies both. It's written to the pass's files the same way `review` writes it. Delete closes an outdated or irrelevant
  question without changing any file, and Delete all shown closes every open one on the topic you're looking at. A
  deleted question is recorded as `discarded` in `questions.jsonl`, and a later pass run asks it again if the problem
  is still there. The history of answered, settled and deleted questions is listed below.
  - **Topics:** chips above the questions filter them to one topic (speakers, narrator, narration,
    clean) with a count for each, so you can work through one kind at a time.
  - **Speaker questions:** listed here as one row each, with the classifier's top guess (`Holmes · 72%`), linking to
    the line on the Script tab, where you answer them with the script around them. A flagged line there offers its
    likeliest speakers: click one to give it the line, or the current speaker to keep it. "to review" counts the
    paragraphs, and "next to review" hops between them. Editing a line any other way closes its question too.
  - **Settled questions:** each question kind knows when later changes have made it moot (`current()` in
    `reviews.py`), and every cast change, line edit and answer checks the open ones. The narrator question closes
    once the narrator has a name. A speaker question closes once its line is edited by hand or attributed again from other text. When the
    cast changes under an open speaker question, it's rebuilt with the current cast and the merged speaker's score
    goes to whoever goes by that name now. Closed questions are recorded as `settled`. `review` in the terminal does
    the same check before each question and skips the ones an earlier answer settled.
- **Output:** a player for `story.mp3`, and Parts: chunk ranges like `1-120; 121-240` stitched into one file per
  range in `parts/` (`story_1-120.mp3`), with the same pauses as `story.mp3`. No model; a range with a chunk that has
  no current audio is refused, naming the chunks to render. Chunk numbers shift when the script changes, so stitch
  after the last chunk run.
- **Denoise:** a story's audio is heard through ffmpeg's spectral denoiser (`afftdn`), which takes off the static
  Turbo's vocoder adds to speech: chunk players, Cast tab previews, `story.mp3` and stitched parts. Each chunk or
  preview gets a heard copy in `audio/heard/`, denoised and then through the script's voice effect, remade when
  either, the effect's chain or its audio changes; the stitch joins those copies. On by default for each story; untick it on the Output
  tab (saved in the story's render options), or pass `render --no-denoise` for one run. Rendered chunk wavs are never
  changed, so turning it off undoes it (stitch again for `story.mp3`).
- **Keeping what you typed:** paging and search swap only the list, and any re-render (a job finishing, a cast change)
  puts back what you'd typed or picked in other forms. Switching tabs or stories is a real page load and doesn't.

Each of the Clean, Segments, Script and Chunks tabs has its own search box above its list. It filters by text, and on
Script and Chunks also by speaker; press Enter to apply it, or clear to drop it. On Segments it keeps the active
filter. While a search or filter narrows the list, each result's paragraph heading (a chunk's number on
Chunks) is a link that clears the search, opens the page holding that paragraph and scrolls to it. Long views are split
into pages of 40; the pager links the first and last page and the two on each side of the current one.

Each tab also keeps its own search and page: leave a tab and come back through the tab bar and it opens where you left
it. This lives in the browser (`localStorage`, per story and tab), not on the server. After an `?at=` link lands, the
address switches to the page it landed on, so a refresh or a return stays put instead of jumping again.

The URL keeps the view state, so a refresh or a shared link opens the same view:
`?story=bohemia&tab=cast&speaker=Holmes&delivery=tender&q=window&page=2`.

When a job on the story you're viewing finishes a pass, the chips and the open tab reload in place, keeping your
scroll position. They wait while a script line is open for editing or a form field has focus; the Refresh button
reloads by hand. Audio is only served from the work and voice folders.

## API

The viewer serves the same controls as JSON under `/api`:

| Route | Does |
|---|---|
| `GET /api/state` | jobs (with progress), and each service's status and what's using it |
| `GET /api/events` | server-sent events: the state again whenever it changes |
| `GET /api/stories` | every story with each pass's status (`not run`, `incomplete`, `stale`, `current`) and its open questions |
| `GET /api/stories/<name>/<record>` | `cleaned`, `segments`, `cast`, `script`, `chunks`, `questions` or `render-settings`, as the pipeline wrote them |
| `POST /api/jobs` | queue `{"story", "passes", "options", "stale_only"}` |
| `POST /api/jobs/<id>/stop` | stop a running job or cancel a queued one |
| `POST /api/services/<llama\|chatterbox>/<start\|stop>` | the Services page's buttons; refused while the service is in use |

