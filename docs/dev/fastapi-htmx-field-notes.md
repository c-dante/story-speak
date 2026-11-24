# Server-rendered webapps with FastAPI + htmx: field notes

## Why this stack

For a single-user or small-team tool that sits in front of a Python backend, FastAPI + Jinja + htmx gives an app with no build step, no client state, and no separate API to keep in sync.

- **The server owns all state.** Every interaction posts to an endpoint that changes something and returns the HTML for the part of the page that changed.
- **One language for logic.** Validation, formatting and permissions live in Python once, not duplicated in a JS client.
- **Pages stay linkable.** Every tab and view is a real URL, so reload, back and bookmarks just work.
- **Reach for a SPA instead** when the UI needs heavy client-side interaction (drag-and-drop editors, canvas work, offline use). Small islands of vanilla JS are fine; a growing pile of them is the signal.

## Project layout

Keep routes thin, put page-shaping logic in a views module, and keep domain code free of HTTP and HTML.

```
app/
  webapp.py          # FastAPI app, routes, Jinja env, render_page()
  views.py           # helpers that shape data for templates; no FastAPI imports
  <domain>.py        # one module per feature: records, jobs, storage...
  store.py           # persistence primitives (SQLite + files)
  static/app.css     # one stylesheet
  templates/
    base.html        # header, nav, banner slot, htmx script
    <page>.html      # extends base, includes its partial
    _<partial>.html  # the swappable fragment for that page
    _macros.html     # note lines, form rows, buttons
    _icons.html      # inline SVG icon macro
  test_webapp.py     # TestClient tests through real routes
  test_<domain>.py
```

- Underscore prefix = a fragment an endpoint may return on its own.
- A feature module (say `storage.py`) owns its data and actions; the route only calls it and picks a template.
- Views helpers take plain arguments (the job runner, a record) so tests can call them without HTTP.

## Pages and partials

A page is a thin wrapper around one partial, and every action on that page returns the same partial, so the first load and every later swap render through the same template.

```html
{# storage.html #}
{% extends "base.html" %}
{% block content %}{% include "_storage.html" %}{% endblock %}

{# _storage.html: root element has a stable id #}
<section class="card" id="storage">
  {{ note_line(note) }}
  ...
  <button hx-post="/item/{{ name|urlencode }}/storage/{{ key }}/clear"
          hx-target="#storage" hx-swap="outerHTML">Clear</button>
</section>
```

```python
@app.post("/item/{name}/storage/{key}/clear", response_class=HTMLResponse)
def clear_storage(request: Request, name: str, key: str):
    item = open_item(name)
    note = ("ok", storage.clear(item, key))
    return render_page(request, "_storage.html", name=name, note=note, usage=storage.usage(item))
```

- **One render helper.** `render_page(request, template, **context)` adds the shared context (nav state, banner, globals) so partials and full pages see the same variables.
- **Swap the whole fragment with `outerHTML`** on its own id. Patching pieces inside it drifts out of sync with the server.
- **Re-query after the change.** The response renders fresh state, never the state from before the action.
- **Tabs are routes:** `/item/{name}/{tab}` with an allow-listed `TABS` list picks `{tab}.html`; one branch per tab adds only that tab's context.

## htmx patterns that worked

A few attributes cover nearly every interaction; anything beyond them should be a small, named script.

| Need | Pattern |
| --- | --- |
| Action on a section | `hx-post` + `hx-target="#id"` + `hx-swap="outerHTML"` |
| Destructive action | `hx-confirm` that names the count, size and target: "Delete 12 files (40 MB) of previews from X?" |
| Live progress | the progress fragment polls itself with `hx-trigger="every 2s"` while work runs, and renders without the trigger once done, so polling stops on its own |
| Form save | `hx-post` on the `<form>`; the response is the form re-rendered with a note line |
| Create dialog | native `<dialog>` + `showModal()`; on success the server redirects or returns the new list |
| Status banner | a banner slot in `base.html` filled from server state, kept for a set time, so it survives reloads |
| Dropdown that changes a setting | `hx-post` with `hx-trigger="change"` on the `<select>` |

- Show a button only when its action can do something (`{% if u.clearable and u.count %}`) rather than disabling it.
- Put `aria-current="page"` and an `active` class on the current nav item; tests can assert on it.
- Keep `hx-*` attributes in the template next to the element they drive. No global JS event wiring.

## Errors and validation

Split failures in two: a user can recover from them (show a note in the fragment), or the request itself is wrong (raise a 4xx).

- **Recoverable → a note.** Return the same partial with `note = ("error", "...")`. A `note_line` macro renders `ok` and `error` notes consistently.
- **Bad input → `HTTPException(400, message)`.** Domain code raises `ValueError` with a message that names the fix; the route turns it into a 400.
- **Name the fix in every message:** "`x` can't be cleared here. Clear one of: a, b, c." beats "invalid key".
- **Refuse unsafe actions while background work runs** and say why: "Nothing cleared: a job on X (export) may be using these files. Clear them once it finishes."
- **Missing prerequisites name the step to run:** "X has no index yet. Run the `build` step first."

```python
try:
    note = ("ok", storage.clear(item, key))
except ValueError as e:
    raise HTTPException(400, str(e))
```

## Background jobs

Anything slower than a second goes on an in-memory queue in the same process; the page polls for its progress rather than holding a request open.

- **A job is a list of named steps** with a scope and subject (`scope="item", subject="alpha"`), a status (`queued`, `running`, `done`, `failed`), and the current step. That is enough for the UI to say what is happening and to what.
- **One worker, one job at a time** is fine for a local tool, and it avoids locking. Add concurrency only after measuring a need.
- **Busy checks before mutating shared files.** One helper answers "is a job using this?" and every destructive route calls it:

```python
def busy_with(runner, subject):
    return next((j for j in runner.jobs
                 if j.subject == subject and j.status in ("queued", "running")), None)
```

- **Each job writes a log** that the UI can tail; the progress fragment shows the last few lines.
- **Resume instead of restart.** Steps check what is already done and pick up from there, so a stopped job can rerun cheaply.
- **The queue is lost on restart.** Accept that for a local tool, and keep results on disk so nothing finished is lost.

## Jinja conventions

Put shared formatting in env filters and globals, and drive repeated markup from a list in the template instead of copy-pasting it.

- **Filters for formatting:** `filesize`, `qs` (dict → query string), `slug`. Register them once, next to the env setup: `templates.env.filters["filesize"] = format_bytes`.
- **Globals for lookups** every page needs (a picker's options, the current job). Keep them cheap; they run on every render.
- **Macros for repeated UI:** `note_line(note)`, form rows, an `icon(name)` macro.
- **Data-driven nav** with an active state, so adding a page is one row:

```html
{% from "_icons.html" import icon %}
<nav class="global">
  {% for label, glyph, href, prefix in [
    ("Home", "home", "/", "/home"),
    ("Settings", "settings", "/settings", "/settings"),
  ] %}
  {% set open = request.url.path.startswith(prefix) %}
  <a href="{{ href }}" class="{{ 'active' if open }}"
     {{ 'aria-current="page"'|safe if open }}>{{ icon(glyph) }}{{ label }}</a>
  {% endfor %}
</nav>
```

- **Inline SVG icons** come from a dict of path strings plus one macro: no icon font, no extra requests, and `stroke: currentColor` makes them follow the link colour.

```html
{% set glyphs = {"settings": '<path d="..."/>'} %}
{% macro icon(name) %}<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">{{ glyphs[name]|safe }}</svg>{% endmacro %}
```

- **Always `|urlencode`** user-supplied names in hrefs and `hx-post` URLs.

## Styling and UI copy

One plain stylesheet with CSS variables is enough for a tool like this; a framework adds a build step and a vocabulary without buying much.

- **Variables for the palette:** `--panel`, `--border`, `--accent`, `--text`. Components only reference variables, so a dark theme is one block.
- **A few reusable classes:** `.card`, `.row`, `.grow`, `.muted`, `.number` (right-aligned), `button.danger`, `button.small`, `table.data`.
- **Scope one-off styles by a class on the component** (`table.storage td`) rather than adding new utilities.
- **No numbered section headings** ("Sources", not "1 · Sources"). Page order already shows the sequence, and numbers go stale when sections move.
- **Units go in the label, in parentheses:** "Pause (s)". Never a hint line under the input.
- **Descriptions say what something is and how to get it back:** "Cached thumbnails, made again when viewed" tells the user whether clearing it is safe.

## Testing

A few high-level tests through real routes catch more than many unit tests, because the HTML, the route and the domain code are checked together.

- **Use FastAPI's `TestClient`** with a fixture that points the app at a `tmp_path` work folder.
- **Assert on rendered HTML and on side effects:** a substring like `'aria-current="page"'` in the page, files gone from disk, a record removed.
- **Start each test with a comment naming the failure it catches.** "Catches clearing a file still in use, or clearing while a job could be writing." If you can't name one, drop the test.
- **Monkeypatch the job runner** to simulate a busy state instead of running real jobs:

```python
monkeypatch.setattr(webapp.runner, "jobs", [Job(1, "item", "alpha", work, [Step("export", ...)])])
refused = http.post("/item/alpha/storage/cache/clear").text
assert "job on alpha" in refused and cached.exists()
```

- **Check invariants, not just examples:** a size breakdown's parts must sum to the folder's real total, so a file no category claims can't go missing.
- **Test complex logic first** (status rules, resumable steps); test CRUD routes after they work.
- **Run the server with `--reload`** during development, so template and code changes show without a restart.

## Data and records

Small structured records go in SQLite, one database per top-level entity; large artifacts stay as files next to it, in the same folder.

- **One folder per entity** (`work/<name>/`) holding its `entity.db` and its artifact folders. Copying, deleting or backing up an entity is one folder operation.
- **Route every read and write through store primitives** (`write_x`, `x()`, `changed_at(name)`), so the storage format can change without touching routes.
- **Decide staleness from content, not timestamps** where you can. A step that finds nothing to redo never saves, so its timestamp never catches up, and a timestamp rule shows it as out of date forever. Store a fingerprint of each input and compare it instead.
- **Migrate old layouts once, on open,** and move the old files to a `pre-<format>/` folder rather than deleting them.
- **Use a table of definitions instead of branches** when many kinds of thing share one shape (Strategy via a list of dataclasses):

```python
@dataclass(frozen=True)
class Category:
    key: str
    label: str
    about: str
    files: Callable[[Folder], list[Path]]
    clear: Callable[[Folder], None] | None = None

CATEGORIES = [
    _folder("cache", "Cache", "Made again when viewed.", "cache"),
    _folder("logs", "Job logs", "What each job printed.", "logs"),
    Category("records", "Records", "The database.", _records),
]
CATEGORY_BY_KEY = {c.key: c for c in CATEGORIES}
```

The route, the template and the tests all loop over `CATEGORIES`. A new kind is one row, and `clear=None` makes a row read-only without an `if`.

## Pitfalls and a starter checklist

Most bugs came from state the server rendered once and then assumed, so re-render from the source of truth on every response.

Pitfalls:

- **Swapping a fragment whose id changed.** If the partial's root id differs from `hx-target`, the swap nests or vanishes. Keep the id on the partial's root element.
- **Deleting files a running job reads.** Check for busy jobs on the server, not just by hiding the button.
- **Timestamp-based "stale" flags that never clear.** See Data and records.
- **Context built only in the page route.** A partial returned from a POST misses it. Build context in `render_page` or a views helper.
- **Unencoded names in URLs.** Spaces and slashes break `hx-post`. Always `|urlencode`.
- **Polling that never stops.** Drop the `hx-trigger` from the rendered fragment once the work is done.

Starter checklist:

- [ ] FastAPI app, Jinja env with `filesize` / `qs` / `slug` filters, `render_page()` helper
- [ ] `base.html` with htmx, a data-driven nav with `active` and `aria-current`, and a banner slot
- [ ] `_macros.html` (`note_line`) and `_icons.html` (inline SVG macro)
- [ ] One stylesheet with palette variables and the few utility classes
- [ ] In-memory job runner with steps, status, logs and a `busy_with()` check
- [ ] Store primitives over SQLite + files, one folder per entity
- [ ] `TestClient` fixture on `tmp_path`, plus one end-to-end test per feature that names the failure it catches
- [ ] Dev server with `--reload`
