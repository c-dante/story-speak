# Viewer UI guide: htmx patterns and pitfalls

What building the story viewer and voice lab (`src/story_speak/web/app.py`, `web/templates/`, `web/static/`) taught us.
Each section is a rule, the bug that taught it, and where the code or a test enforces it.

The viewer is server-rendered Jinja over FastAPI, with htmx 2 and the idiomorph `morph` extension for partial updates.
`app.js` holds the page-wide behaviour; `lab.js` (an ES module) holds the voice lab's waveform editor.

## Every element that fetches itself needs an explicit trigger

htmx gives an element with `hx-get` and no `hx-trigger` its default trigger, which for a `div` or `section` is
**click**. Any click inside it then refetches and swaps it.

- **The bug:** the lab's editor section only got `hx-trigger` while its source was still decoding. Once the waveform
  loaded, every click on the waveform, its buttons or inputs refetched the section and remounted the player. That
  wiped the selection and zoom, and reloaded the audio.
- **The rule:** if an element should only refresh sometimes, make the `hx-get` conditional along with the trigger,
  not just the trigger.
- **Enforced by:** `reloads_on_click()` in `test_webapp.py` flags any `div` or `section` with `hx-get` and no
  `hx-trigger`.

## Every form gets a unique id

`app.js` keeps what you typed across partial re-renders (see below). It identifies a field by its **form's id** and
its name.

- **The bug:** it used to identify fields by the form's address instead. Every segment row's "Add" form posts to the
  same URL with a field called `delivery`, so all rows shared one identity. Picking a delivery in one row put it into
  every row after the next refresh.
- **The rule:** every `<form>` has an `id`, unique on the page and derived from what it acts on:
  `segment-add-{{ s.id }}`, `delivery-segment-form-{{ d }}-{{ s.id }}`, `line-edit-{{ span.id }}`, `speaker-{{ card.name|slug }}`.
  Use the `slug` filter for names with spaces. One-per-page forms get a fixed id (`search`, `stitch`).
- **Fallback:** a field with no form id and no id of its own isn't restored at all, rather than risk filling the wrong
  row.
- **Enforced by:** `id_problems()` and `test_every_form_has_an_id_and_no_id_repeats_on_a_page` render every page with
  forms and fail on a form without an id or any id used twice.

## Re-renders must not wipe what you're doing

Several things re-render parts of a page while you work: job progress, a list refreshing after an edit, a cast change.
The defences, all in `app.js`:

- **Unsent values come back.** Before any htmx swap, every changed field (typed text, picked option, ticked box) is
  noted. After the swap it's put back, except in the form that sent the request, which is meant to show its result (a
  saved card, a cleared Add form).
- **Unless the server has something new for that field.** A field whose rendered value changed in the swap takes the
  server's value, unsent text or not. The bug: a beat's rewrite landed while its old paragraphs sat in the box as a
  stale value, and the old text was put back over the new. The same step also covers a morph that keeps an element
  but leaves its live value behind its new rendered one.
- **A reload shows what the server rendered.** Firefox restores field values on a normal reload (including the
  automatic one after a viewer restart), matched by position on the page. After a segment moved to another delivery,
  remembered choices landed in other rows' dropdowns until a hard refresh. `app.js` resets every field to its rendered
  value on `pageshow`, except on back/forward, where the page really is the one you left.
- **Open `<details>` stay open,** which needs an `id` on each `<details>`.
- **The story view's auto-refresh is skipped while you're editing** (a focused field, or an `.editing` line). A
  focused button doesn't count: a clicked button keeps focus, and the Lab's Generate beats button once stopped the
  Lab from ever showing the beats it made.
- **An auto-saving row redraws only itself.** The Lab's beat rows once redrew the whole Lab on every change, which
  disturbed the row you'd moved on to and the forms around it. A row's form targets and `hx-select`s its own block
  (a beat's block is its row and the paragraphs written for it), with `hx-disinherit="hx-select hx-target hx-swap"` so its buttons (which set their own target, the
  list) don't inherit them. Other parts that show the same data listen for an `HX-Trigger` event (`beats-changed`) and
  pick themselves out of the panel with `hx-select`.
- **Morph, not replace, for lists that refresh themselves** (`hx-swap="morph:outerHTML"`). This keeps playing audio
  elements and focus where the markup didn't change.

## Anything outside the swapped part needs its own way to refresh

A swap only redraws its target. Counts or state shown elsewhere on the page go stale.

- **The bug:** answering a question redrew the question list, but the status chips above the tabs kept the old
  "N open" until a page reload.
- **The rule:** a piece of the page that summarizes others gets an id and its own GET route that renders just it
  (`#status-chips`, `/chips/<story>`). `app.js` redraws the status chips after every successful non-GET request on a
  story page, so any edit (an answer, an accept, a line change) updates them without each route having to say so.
- **Filter chips that sit outside `#page-list`** (flagged on Clean, to review on Script, out of date and voice
  changes on Segments) are plain links, a full page load. A partial swap of just the list left the chip's active state and
  the search box's hidden `show` value from before the click.

## Hidden defaults in links

- **The bug:** the `qs` filter dropped any value equal to 1, meant to leave `page=1` out of links. Every link to
  chapter 1 lost `chapter=1` and opened the whole story.
- **The rule:** leave a default out of a link by its key and value together (`page` = 1), never by value alone.

## Buttons inside an element that refreshes itself

- **Inherited `hx-swap`:** `hx-swap` (with `hx-target`, `hx-select` and `hx-confirm`) is inherited by children. A
  container that refreshes itself with `hx-swap="morph:outerHTML"` passes that on to any button inside it without its
  own `hx-swap`. Give every htmx button inside such a container its own `hx-swap`.
- **Buttons the banner brings in:** the banner morphs its contents every 2 s. Its Show log button, written with
  `hx-get`, didn't open anything; the likely cause is that htmx never processed the button the morph brought in (not
  confirmed). It now calls `htmx.ajax(...)` from an `onclick`, which works however the button got into the page. Use
  the same for buttons in other self-polling regions if one stops responding.

## One component per layer, shared by the tab and the paragraph page

The paragraph page (`paragraph.html`) shows the same cards as the Clean, Segments and Script tabs, through the same
partials (`_clean_card.html`, `_paragraph.html`, `_script_paragraph.html`) and the same routes.

- **The rule:** a card's markup lives in one partial, and its buttons target ids inside the card, never an element
  that only one page has. The Script card's buttons once targeted `#reattribute-note`, which only the Script tab has.
- **Redrawing the other layers:** a route that saves an edit wraps its response in `tell_edited()`, which sends
  `HX-Trigger-After-Settle: story-edited`. On the paragraph page `app.js` then redraws `#story-view`, so later layers
  show the change; on the tabs the event is ignored.

## Dialogs a response brings in are one-shot

A `<dialog data-modal>` in a response opens as a modal after the swap settles (`app.js`).

- **The bug:** the opener reopened every closed `data-modal` dialog on every settle. Closing the job log left it in
  `#modal`, and the banner's next poll, 2 s later, opened it again.
- **The rule:** a response's dialog opens once and is removed when it closes. To show it again, ask the server again.

## Partial swaps, not page loads, for paging and search

A plain `<a href="?page=2">` reloads the whole page, so every form resets to server values.

- **The rule:** pagers and the search box use `hx-get` with `hx-target="#page-list" hx-select="#page-list"
  hx-push-url="true"`. Only the list changes, and the address bar, back button and reload still work.
- **Containers:** each paged tab wraps its list in `<div id="page-list">`.
- **Still full loads:** switching tabs or stories, which loses unsent input.

## Pick the right event for live updates

The server pushes its state over server-sent events (`/api/events`). `app.js` turns each message into events panels
listen for.

- **`state-changed`** fires on every change, including each progress tick of a running job. It's fine for small
  panels (the banner, service cards). It's wrong for anything you interact with: refreshing on every tick redrew the
  lab while you worked in it.
- **`voice-jobs-changed`** fires only when the set of voice-lab jobs or their status changes. The lab's sources,
  editor (while waiting) and deliveries listen to this.
- **Story pages** reload `#story-view` in place only when that story's jobs change (a job's status or its step), and
  only when you aren't editing.
- **`story-progress`** fires when this story's running job moves on to its next item (its `@progress` step or count).
  A job that writes results one at a time saves each just before moving on, so this is "a result landed".
  - **The bug:** summarize is one step that writes every chapter's summary. Nothing the page watched changed until
    it ended, so summaries only showed after a manual refresh.
  - **The rule:** a pass that saves results one at a time prints `@progress` before each item (`progress()` in
    `helper.py`). The panel that shows those results reloads itself on `story-progress`, skipping the reload while a
    field in it has focus: the Chapters list uses
    `hx-trigger="story-progress[!document.querySelector('#chapters :focus')] from:body"`, through its own GET route
    (`/story/<name>/chapters/list`).
- **Server-side events:** routes name what changed in the `HX-Trigger` response header, comma-separated when there
  are several (`"lab-changed, segments-changed"`). Panels listen with `hx-trigger="segments-changed from:body"`.
- **Filter syntax:** an event filter goes before `from:`, as in `state-changed[followOn(...)] from:body`. Putting it
  after threw a DOMException that silently broke every Start button.

## Don't re-render rich widgets; talk to them

The waveform editor (wavesurfer.js) holds state the server doesn't render: zoom, scroll, the playhead, playback and
the selected segment. Swapping its markup destroys all of that.

- **The rule:** once mounted, the editor's container is never swapped. Changes go through JSON endpoints
  (`POST …/segments`, `GET …/segments.json`), and the widget updates itself in place: region colour, lock and
  bounds.
- **Notifying lists:** after a JSON change, `lab.js` fires `segments-changed` so the server-rendered segment list
  next to it refreshes.
- **Remounting:** `lab.js` mounts on `htmx:afterSettle` for any `#waveform` without `data-mounted`, and destroys the
  previous instance first.

## Lists you work through: state, filters, sections

The lab's segment list is the model for any list you work through item by item (segments, questions, script lines).
Reuse its parts:

- **State is a colour, in the table and the widget alike.** Each item has one state, and that state has one colour
  used everywhere it shows: the row tint, the waveform region, the swatch in a legend or chip. The state that needs
  attention gets the tint (unplayed rows are light green); the "seen" state gets none, so the table reads as what's
  left. Categories that aren't states (deliveries) get their own colours, as border and text, so they never clash
  with state tints.
- **Counts are filters.** Every count in the list's header is a chip that hides or shows its rows: click toggles,
  shift+click solos (shift+click the soloed chip again to show everything). One row of chips at the top carries
  every count, including zero ones (dashed), so progress and gaps read from the top without scrolling. Hidden chips
  are faded and struck through.
- **Rows carry their filter key** (`data-filter="unreviewed"`, `"delivery:tender"`), and the chips carry the same key
  (`data-lab-filter`). Filtering only sets `hidden` on rows, in the browser; the server always renders everything.
- **Filters survive refreshes.** The list re-renders often (morph swaps on every change), so the hidden set lives in
  the page's script and is re-applied after every settle; a page reload clears it.
- **Done items move to a collapsed section,** not away: a `<details id=…>` closed by default, whose `<summary>` is just
  its heading with a ▸/▾ marker and a count, kept inline so only the heading toggles it (never put controls inside a
  `<summary>`; clicks on them toggle it too). Showing a filter whose rows are all in the collapsed section opens it.
- **Acting on an item moves you to the next one** in the visible order, skipping filtered-out rows, and scrolls it
  into view without changing the zoom; only an explicit control (Target) zooms.
- **The widget the lists act on is pinned** (`position: sticky` on its section), with the filter chips beside it, so
  working down a long list never scrolls it away. Explanations live behind an ⓘ dialog on the section, not in
  paragraphs between the controls.
- **Rows with mixed widths line up as a grid,** not inline text: a container with `grid-template-columns` and each row
  (a `<form>`, so it still auto-saves) spanning it with `grid-template-columns: subgrid`.
- **Sections default open stay closed once you close them:** `app.js` puts back both opened and closed `<details>`
  after a swap.
- **Buttons for heavy work appear where the work pays off.** Transcribe shows on segments already in a delivery, not
  on every candidate in the list.

## Ad-hoc TTS: the speak box

Anywhere you type a line and hear it in a voice uses one component, not a new form.

- **Template:** `speak_box(form_id, url, line, result, label)` in `_macros.html` renders the line, Speak, a "speaking…"
  indicator, the player and a note. Extra controls (a delivery picker, Sample from script) go in a `{% call %}` block
  and render before the line. The cast card's Preview and each delivery's Preview in Turbo use it.
- **Route:** posts `line` and renders the same box back with `result.audio` (or `result.error`). Nothing autoplays;
  you press play.
- **Server:** `render.speak(tts_url, text, reference, sampling, folder, stem)` renders one line through the Chatterbox
  service and caches it by reference, text and sampling, so asking again replays it. Callers only decide the reference
  clip, the text (respelled, for a story) and the sampling.

## Keyboard shortcuts versus focused buttons

A clicked button keeps focus, and Space on a focused button clicks it again.

- **The bug:** after clicking a "stands out most" chip, Space jumped back to that chip's segment instead of playing.
- **The rule:** shortcut handlers ignore only text fields (`input, textarea, select`), and call `preventDefault()`
  for keys they handle. Buttons inside the editor blur themselves after a click.
- **Lab keys:** Space toggles playback (inside the selected segment it plays to the segment's end; at or past its end
  it replays the segment), Ctrl+Space
  replays the selected segment from its start, and Delete or Backspace removes the selected segment.

## Long media

- **Waveforms are drawn from precomputed peaks** (`peaks.json`, 100 per second), passed to wavesurfer with the
  duration, so the browser never decodes an 11-minute file.
- **Audio streams from `/media` with HTTP range requests,** which Starlette's `FileResponse` supports, so seeking is
  instant.
- **Zoom limits:** fully out fits the whole source in the width; fully in is capped at the peak resolution. Zooming
  past that only stretches the same data.
- **Mouse wheel:** a plain wheel scrolls the page; Ctrl+wheel zooms around the pointer and Shift+wheel pans. The
  handler is registered `{ passive: false }` so Ctrl+wheel can stop the browser's own page zoom.

## Forms and htmx details

- **What gets sent:** a non-GET request from an element inside a form sends the whole form. A GET from an element
  inside a form doesn't; add `hx-include="closest form"`.
- **Auto-saving rows** use `hx-trigger="change, submit"`, even with no submit button: Enter in a number or text field
  submits the form natively and reloads the page (the EQ bands did). With only `change`, a submit button inside the form does a
  native submit and leaves the page.
- **The clicked button's `name`/`value` is sent,** which is how one form carries several actions
  (`action=up|down|delete`).
- **An unticked checkbox sends nothing,** so give the route a default: `included: bool = Form(False)`.
- **Literal template text isn't escaped.** A `&` written in the template stays `&` in the HTML; only
  `{{ variables }}` are escaped. Tests that look for links should expect the raw `&`.
- **JSON inside an attribute:** use single quotes with `tojson`, as in `data-config='{{ editor|tojson }}'`. `tojson`
  escapes `'`, `<`, `>` and `&`.

## Routes

- **Order matters for overlapping paths.** `/story/{name}/script/{span_id}` swallowed `/story/{name}/script/reattribute`
  and returned 422. Give actions their own path (`/story/{name}/reattribute`), or declare them before the
  parameterised route.
- **Avoid paths a name could collide with.** Adding characters lives at `/story/{name}/characters`, not
  `/story/{name}/cast/add`, because a speaker could be called "add".
- **Errors are pages for the browser and JSON for `/api` and the lab's JSON endpoints.** Lab JSON errors are
  `{"error": "…"}` with status 400, which `lab.js` shows in the editor's note.
- **Server-sent event payloads use `json.dumps(…, default=str)`.** A `Path` in job state once killed the event stream
  for every tab.

## Show state, never leave the user guessing

- **Render cards with the page.** Cards fetched with `hx-trigger="load"` pop in one by one, and a slow one looks
  missing.
- **In-flight state comes from the server, not the button's response.** A "Queued…" note from a button's own response
  is wiped by the next refresh of its list, so queuing several transcribes lost all but the newest. Job steps name
  their `targets`, `lab_jobs.in_progress()` lists what queued and running jobs are working on, and templates render
  "transcribing…" from that on every render.
- **Don't rebuild players you didn't change.** Replacing a list rebuilds every `<audio>` in it, which stops whatever is
  playing. Deleting a row uses `hx-swap="delete"` on that row; a list that does come back from the server uses a
  morph swap with an `id` on each row, so unchanged players are kept.
- **Never replace a slow request's target from a side action.** Deleting a preview once re-rendered the whole preview
  block, the Speak box included, while a Speak was still rendering; its response then had no element to land in and
  vanished. Give side actions (delete a row) their own smaller target (the list), so the slow request's target stays
  in the page.
- **Show in-between states.** A model that's starting shows "starting · loading the model, 0:42", refreshing every
  2 s while starting, with "Cancel start" in place of "Stop".
- **Write long work's progress where the user can see it.** A job prints `@progress` lines for the banner. Anything
  slow and silent (a model download, a network check) should print what it's doing first. Whisper and Chatterbox
  hung for minutes on a Hugging Face network check, with nothing in the log saying why.

## Hot reload

`story-speak --reload` restarts on file changes in the `story_speak` package.

- **Open event streams never close by themselves,** so uvicorn's shutdown waited on them forever. It now has
  `timeout_graceful_shutdown=1`.
- **Each server start gets an id (`BOOT`), sent with every event.** When a tab reconnects and sees a new id, it reloads
  itself, unless you have unsent input or a focused field. Then it shows a "reload when ready" banner instead.
- **A reload forgets the job queue.** A pass that was running keeps going in its own process, untracked.

## Front-end dependencies

- **Link our own static files through `static_url('app.js')`,** never a bare `/static/…` path. It adds the file's
  modification time (`?v=…`), so an edited file gets a new URL and browsers can't keep running a cached copy. A stale
  cached `lab.js` once made a delivery change silently do nothing until a hard refresh.
  `test_static_files_are_linked_with_their_version` fails on a bare path.
- **Load scripts from a CDN with an exact version,** never a range (`htmx.org@2.0.4`, `wavesurfer.js@7.9.5`).
- **Check plugin options against the pinned version's `.d.ts` before using them.** The wavesurfer zoom plugin, for
  example, has no modifier-key option, so the lab handles the wheel itself.
