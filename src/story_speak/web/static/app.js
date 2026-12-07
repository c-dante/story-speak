// A log with its "Autoscroll" box ticked stays scrolled to the newest line as it updates. A log without a box (the job
// log dialog) isn't followed, or every swap on the page would pull it down while you select text.
const followOn = (id) => document.getElementById(id)?.checked ?? true;

function scrollFollowedLogs() {
  document.querySelectorAll("pre.log[data-follow]").forEach((log) => {
    if (followOn(log.dataset.follow)) log.scrollTop = log.scrollHeight;
  });
}

document.addEventListener("htmx:afterSettle", scrollFollowedLogs);
document.addEventListener("DOMContentLoaded", scrollFollowedLogs);

// Fits a voice effect's strength slider to the effect just picked beside it: that effect's range, with the value kept
// inside it and shown.
function fitStrength(select) {
  const option = select.selectedOptions[0];
  const slider = select.closest(".effect-picker").querySelector("input[type=range]");
  slider.min = option.dataset.low;
  slider.max = option.dataset.high;
  slider.value = Math.min(Math.max(Number(slider.value), Number(slider.min)), Number(slider.max));
  slider.nextElementSibling.value = slider.value;
}

// A refresh (any GET) leaves the page alone when it brings back what the last one did, and waits while you have a
// dropdown open inside what it would redraw, unless that dropdown or its form sent it. A change you send (any other
// verb) forgets the last responses, since it may have redrawn those parts itself.
let lastResponses = new WeakMap();
document.addEventListener("htmx:beforeSwap", (event) => {
  const { requestConfig, target, xhr } = event.detail;
  if (!event.detail.shouldSwap) return;
  if (requestConfig?.verb !== "get") {
    lastResponses = new WeakMap();
    return;
  }
  const sender = requestConfig.elt;
  const active = document.activeElement;
  const choosing = active?.tagName === "SELECT" && target.contains(active) && sender !== active && sender?.tagName !== "FORM";
  if (choosing || lastResponses.get(target) === xhr.responseText) {
    event.detail.shouldSwap = false;
    return;
  }
  lastResponses.set(target, xhr.responseText);
});

// A player a swap replaces with another of the same take (data-keep: a preview heard again through a changed effect or
// strength) carries on from where it was, playing or paused, so you hear the change without starting over. A button's
// request (Preview, Speak) starts the new one from the top.
let keptPlayers = new Map();
document.addEventListener("htmx:beforeSwap", (event) => {
  const fromButton = event.detail.requestConfig?.elt?.tagName === "BUTTON";
  const players = fromButton ? [] : [...event.detail.target.querySelectorAll("audio[data-keep]")];
  keptPlayers = new Map(players.map((audio) => [audio.dataset.keep, { time: audio.currentTime, playing: !audio.paused && !audio.ended }]));
});
document.addEventListener("htmx:afterSwap", () => {
  document.querySelectorAll("audio[data-keep]").forEach((audio) => {
    const before = keptPlayers.get(audio.dataset.keep);
    if (!before) return;
    audio.currentTime = before.time;
    if (before.playing) audio.play().catch(() => {});
    else audio.pause();
  });
  keptPlayers = new Map();
});

// The Effects editor's Revert shows once you change the effect itself (not the clip or strength it's tried at).
document.addEventListener("input", (event) => {
  const form = event.target.closest?.("#effect-form");
  if (!form || ["sample", "strength", "glide", "strength_end"].includes(event.target.name)) return;
  form.querySelector(".revert").hidden = false;
});

// Refreshed panels come back from the server with each section in its default state; put back the ones you opened or
// closed.
let openSections = [];
let closedSections = [];
document.addEventListener("htmx:beforeSwap", () => {
  openSections = [...document.querySelectorAll("details[open][id]")].map((section) => section.id);
  closedSections = [...document.querySelectorAll("details[id]:not([open])")].map((section) => section.id);
});
document.addEventListener("htmx:afterSwap", () => {
  openSections.forEach((id) => document.getElementById(id)?.setAttribute("open", ""));
  closedSections.forEach((id) => document.getElementById(id)?.removeAttribute("open"));
});

// A section marked data-remember (a voice's delivery cards and Reviewed list) keeps whether you opened or closed it in
// this browser, keyed by that scope and its id, and is put back that way whenever it renders.
const rememberKey = (section) => `open:${section.dataset.remember}:${section.id}`;

function readRemembered(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function applyRemembered() {
  document.querySelectorAll("details[data-remember][id]").forEach((section) => {
    const stored = readRemembered(rememberKey(section));
    if (stored !== null) section.open = stored === "1";
  });
}

document.addEventListener("toggle", (event) => {
  const section = event.target;
  if (!(section instanceof HTMLDetailsElement) || !section.dataset.remember || !section.id) return;
  try { localStorage.setItem(rememberKey(section), section.open ? "1" : "0"); } catch {}
}, true);
document.addEventListener("DOMContentLoaded", applyRemembered);
document.addEventListener("htmx:afterSwap", applyRemembered);

// A card marked data-collapse (a cast member) folds to its one-line header, remembered in this browser like data-remember.
const collapseKey = (card) => `collapsed:${card.dataset.collapse}:${card.id}`;

function setCollapsed(card, collapsed) {
  card.classList.toggle("collapsed", collapsed);
  try { localStorage.setItem(collapseKey(card), collapsed ? "1" : "0"); } catch {}
}

function toggleCollapsed(card) {
  setCollapsed(card, !card.classList.contains("collapsed"));
}

function collapseAll(within, collapsed) {
  document.querySelectorAll(`${within} [data-collapse][id]`).forEach((card) => setCollapsed(card, collapsed));
}

function applyCollapsed() {
  document.querySelectorAll("[data-collapse][id]").forEach((card) => {
    card.classList.toggle("collapsed", readRemembered(collapseKey(card)) === "1");
  });
}

document.addEventListener("DOMContentLoaded", applyCollapsed);
document.addEventListener("htmx:afterSwap", applyCollapsed);

// Cast cards sort by lines, first appearance or name, remembered per story; pinned cards (the narrator) stay first.
const castSorts = {
  cast: (a, b) => a.cast - b.cast,
  lines: (a, b) => b.card.dataset.lines - a.card.dataset.lines || a.cast - b.cast,
  first: (a, b) => (a.card.dataset.first === "") - (b.card.dataset.first === "") || a.card.dataset.first - b.card.dataset.first,
  name: (a, b) => a.card.dataset.name.localeCompare(b.card.dataset.name, undefined, { sensitivity: "base" }),
};

function setCastSort(select) {
  try { localStorage.setItem(document.getElementById(select.dataset.sortFor).dataset.sortKey, select.value); } catch {}
  applyCastSort();
}

function applyCastSort() {
  const list = document.getElementById("cast-cards");
  if (!list) return;
  let sort = "cast";
  try { sort = localStorage.getItem(list.dataset.sortKey) || "cast"; } catch {}
  if (!castSorts[sort]) sort = "cast";
  document.querySelector('[data-sort-for="cast-cards"]').value = sort;
  const rows = [...list.querySelectorAll(":scope > [data-name]")].map((card) => ({ card, cast: Number(card.dataset.cast) }));
  const pinned = rows.filter((row) => "pinned" in row.card.dataset);
  const rest = rows.filter((row) => !("pinned" in row.card.dataset)).sort(castSorts[sort]);
  list.append(...pinned.map((row) => row.card), ...rest.map((row) => row.card));
}

document.addEventListener("DOMContentLoaded", applyCastSort);
document.addEventListener("htmx:afterSwap", applyCastSort);

// An open dropdown menu closes when you click anywhere outside it.
document.addEventListener("click", (event) => {
  document.querySelectorAll("details.menu[open]").forEach((menu) => {
    if (!menu.contains(event.target)) menu.open = false;
  });
});

// The option the server marked selected, or the first, which a browser shows when none is.
function rendered(select) {
  return [...select.options].find((option) => option.defaultSelected) ?? select.options[0];
}

// A field you've changed but not sent: its value, choice or tick differs from what the server rendered.
function changed(field) {
  if (field.type === "checkbox" || field.type === "radio") return field.checked !== field.defaultChecked;
  if (field instanceof HTMLSelectElement) return field.value !== rendered(field)?.value;
  return field.value !== field.defaultValue;
}

// On a reload, Firefox puts back the values fields had before, matched by their position on the page, not by what they
// belong to: once rows have moved (a segment filed under another delivery), a remembered choice lands in another row's
// field. A freshly loaded page shows what the server rendered. Back and forward (a page restored as you left it) keep
// theirs.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) return;
  fields().forEach((field) => {
    if (!changed(field)) return;
    if (field.type === "checkbox" || field.type === "radio") field.checked = field.defaultChecked;
    else if (field instanceof HTMLSelectElement) field.value = rendered(field)?.value ?? "";
    else field.value = field.defaultValue;
  });
});

// A field's identity across a re-render: its form's id and its name (a radio or checkbox also by its value, since a set
// of them share a name), or its own id outside a form. Every form carries a unique id for this; a field with neither
// isn't restored rather than risk filling the wrong row, as when every segment row's delivery once took the value
// picked in one.
function fieldKey(field) {
  const ticked = field.type === "radio" || field.type === "checkbox";
  if (field.form?.id) return `${field.form.id}|${field.name}${ticked ? `=${field.value}` : ""}`;
  return field.id ? `#${field.id}` : null;
}

const fields = () => document.querySelectorAll("input[name]:not([type=hidden]):not([type=file]), textarea[name], select[name]");

// What the server rendered into a field, to tell whether a re-render brought it something new.
function renderedValue(field) {
  if (field.type === "checkbox" || field.type === "radio") return field.defaultChecked;
  if (field instanceof HTMLSelectElement) return rendered(field)?.value;
  return field.defaultValue;
}

function setValue(field, value) {
  if (field.type === "checkbox" || field.type === "radio") field.checked = value;
  else field.value = value;
}

// Re-renders come back with server values; put back what you'd typed anywhere except the form that sent the request,
// which is meant to show its result (a saved card, a cleared Add form). The server wins where it rendered something
// new: a rewrite that landed while its old text sat unsent in the box once stayed hidden behind that old text. A
// field the morph kept holding a stale value gets the new one too. An untouched field in another form that the swap
// left showing something else goes back to what the server rendered: a select whose options were swapped in place
// keeps the old option selected over the new one marked selected, then falls back to the first once the old ones go.
// The sending form's own fields are never reset, since a request that only fills a note leaves them as you set them.
// htmx runs afterSwap right after its beforeSwap.
let drafts = new Map();
document.addEventListener("htmx:beforeSwap", (event) => {
  const sender = event.detail.requestConfig?.elt?.closest?.("form") ?? null;
  drafts = new Map();
  fields().forEach((field) => {
    const key = fieldKey(field);
    if (!key) return;
    const fromSender = field.form === sender;
    drafts.set(key, { draft: !fromSender && changed(field), untouched: !fromSender && !changed(field),
                      value: field.type === "checkbox" || field.type === "radio" ? field.checked : field.value,
                      rendered: renderedValue(field) });
  });
});
document.addEventListener("htmx:afterSwap", () => {
  fields().forEach((field) => {
    const before = drafts.get(fieldKey(field));
    if (!before) return;
    if (before.rendered !== renderedValue(field)) setValue(field, renderedValue(field));
    else if (before.draft) setValue(field, before.value);
    else if (before.untouched && changed(field)) setValue(field, renderedValue(field));
  });
});

// An ?at= link opens the page holding that paragraph: bring it (or the #chunk it names) into view, then swap ?at= for
// that page in the address, so a refresh or a return to the tab stays on the page instead of jumping again.
document.addEventListener("DOMContentLoaded", () => {
  const params = new URLSearchParams(location.search);
  if (!params.has("at")) return;
  const named = location.hash && document.getElementById(location.hash.slice(1));
  (named || document.querySelector(".target"))?.scrollIntoView({ block: "center" });
  params.delete("at");
  const page = document.getElementById("page-list")?.dataset.page;
  if (page && page !== "1") params.set("page", page);
  history.replaceState(history.state, "", location.pathname + (params.size ? `?${params}` : "") + location.hash);
});

// Each tab keeps its own search and page: remember a tab's address whenever it changes, and point the tab links at
// where each tab was left.
const tabKey = (tab) => `tab:${document.body.dataset.story}:${tab}`;

function rememberTab() {
  if (!document.body.dataset.story || !document.body.dataset.tab) return;
  try { localStorage.setItem(tabKey(document.body.dataset.tab), location.search); } catch {}
}

function pointTabLinks() {
  document.querySelectorAll("nav.tabs a[data-tab]").forEach((link) => {
    let search = null;
    try { search = localStorage.getItem(tabKey(link.dataset.tab)); } catch {}
    if (search) link.search = search;
  });
}

document.addEventListener("DOMContentLoaded", () => { rememberTab(); pointTabLinks(); });
document.addEventListener("htmx:pushedIntoHistory", rememberTab);
document.addEventListener("htmx:historyRestore", rememberTab);

// A number-list field ("4, 9-11") marked data-count keeps the button it names saying how many it picks: "Render 4
// chunks". Same reading as parse_numbers in helper.py; a list it can't read says so, and the server names the problem.
function countNumbers(spec, total) {
  const picked = new Set();
  for (const part of spec.split(",").map((p) => p.trim()).filter(Boolean)) {
    const match = /^(\d+)(?:-(\d+))?$/.exec(part);
    if (!match) return null;
    const first = Number(match[1]), last = Number(match[2] ?? match[1]);
    if (first < 1 || last < first || last > total) return null;
    for (let n = first; n <= last; n++) picked.add(n);
  }
  return picked.size;
}

document.addEventListener("input", (event) => {
  const field = event.target;
  if (!(field instanceof HTMLInputElement) || !field.dataset.count) return;
  const button = document.querySelector(field.dataset.count);
  if (!(button instanceof HTMLElement)) return;
  const count = countNumbers(field.value, Number(field.dataset.total));
  const noun = button.dataset.noun;
  button.textContent = count === null ? `Render these ${noun}s` : `Render ${count} ${noun}${count === 1 ? "" : "s"}`;
});

// A toast clears itself a few seconds after its last message, unless it's an error, which stays until the next one.
const toastTimers = new WeakMap();
document.addEventListener("htmx:afterSwap", (event) => {
  const toast = event.detail.target;
  if (!(toast instanceof HTMLElement) || !toast.classList.contains("toast")) return;
  clearTimeout(toastTimers.get(toast));
  if (toast.querySelector(".note.error")) return;
  toastTimers.set(toast, setTimeout(() => { toast.textContent = ""; }, 4000));
});

// Puts text on the clipboard. The clipboard API only exists on https or localhost; on a LAN address over http, a hidden
// textarea and execCommand do it. The textarea goes in `parent`, as a modal dialog blocks selecting anything outside it.
async function copyText(text, parent = document.body) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  parent.append(area);
  area.select();
  document.execCommand("copy");
  area.remove();
}

// Says on a button what just happened, then puts its label back.
function flashLabel(button, text) {
  const label = button.dataset.label ??= button.textContent;
  button.textContent = text;
  setTimeout(() => { button.textContent = label; }, 2000);
}

// Copies the text a URL returns to the clipboard (the Lab's Copy prompt), sending the button's form as it is now (the
// box's unsaved text and note), and says on the button whether it worked.
async function copyPrompt(url, button) {
  const form = button.closest("form");
  const response = await fetch(url, { method: "POST", body: form ? new FormData(form) : undefined });
  const text = await response.text();
  if (!response.ok) {
    flashLabel(button, "Couldn't copy");
    button.title = text;
    return;
  }
  await copyText(text);
  flashLabel(button, `Copied ${text.length.toLocaleString()} characters`);
}

// Copies the log shown in the button's dialog.
async function copyLog(button) {
  const dialog = button.closest("dialog");
  try {
    await copyText(dialog.querySelector("pre.log").textContent, dialog);
    flashLabel(button, "Copied");
  } catch {
    flashLabel(button, "Couldn't copy");
  }
}

// A dialog a response brings in opens as a modal, once: closing it removes it, so a later swap anywhere on the page (the
// banner's every 2 s) doesn't open it again.
document.addEventListener("htmx:afterSettle", () => {
  document.querySelectorAll("dialog[data-modal]:not([open])").forEach((dialog) => {
    dialog.addEventListener("close", () => dialog.remove(), { once: true });
    dialog.showModal();
    dialog.querySelectorAll("pre.log").forEach((log) => { log.scrollTop = log.scrollHeight; });
  });
});

// Count chips that filter a server-rendered list (the Chapters tab), as the lab's do: click hides or shows a chip's
// rows, shift+click shows only them (again to show all). A row is hidden once every key it carries is hidden. The
// hidden keys live here per list, so they survive re-renders; a page reload clears them.
const hiddenKeys = new Map();

function applyListFilters() {
  document.querySelectorAll("[data-filter-scope]").forEach((scope) => {
    const hidden = hiddenKeys.get(scope.dataset.filterScope) ?? new Set();
    scope.querySelectorAll("[data-list-filter]").forEach((chip) => chip.classList.toggle("off", hidden.has(chip.dataset.listFilter)));
    scope.querySelectorAll("[data-filter]").forEach((row) => {
      row.hidden = row.dataset.filter.split(" ").every((key) => hidden.has(key));
    });
  });
}

document.addEventListener("click", (event) => {
  const chip = event.target.closest("[data-list-filter]");
  const scope = chip?.closest("[data-filter-scope]");
  if (!scope) return;
  const key = chip.dataset.listFilter;
  const hidden = hiddenKeys.get(scope.dataset.filterScope) ?? new Set();
  const others = [...scope.querySelectorAll("[data-list-filter]")].map((c) => c.dataset.listFilter).filter((k) => k !== key);
  if (event.shiftKey) {
    const alreadySolo = !hidden.has(key) && others.every((k) => hidden.has(k));
    hidden.clear();
    if (!alreadySolo) others.forEach((k) => hidden.add(k));
  } else {
    hidden.has(key) ? hidden.delete(key) : hidden.add(key);
  }
  hiddenKeys.set(scope.dataset.filterScope, hidden);
  applyListFilters();
});
document.addEventListener("htmx:afterSettle", applyListFilters);

// A delivery chip in the voice lab scrolls to that delivery's card, or to the deliveries section if it has none yet.
function showDelivery(delivery) {
  const card = document.getElementById(`delivery-${delivery}`) ?? document.getElementById("lab-deliveries");
  if (card instanceof HTMLDetailsElement) card.open = true;
  card?.scrollIntoView({ behavior: "smooth" });
}

// Scrolling a log up turns its autoscroll off, so new lines don't pull you back down; reaching the bottom turns it on.
document.addEventListener("scroll", (event) => {
  const log = event.target;
  if (!(log instanceof HTMLElement) || !log.matches("pre.log")) return;
  const box = document.getElementById(log.dataset.follow);
  if (box) box.checked = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
}, true);

// htmx leaves the page alone when a request fails, so say so instead of letting the click do nothing.
document.addEventListener("htmx:responseError", (event) => {
  const { xhr, requestConfig } = event.detail;
  let note = document.getElementById("request-error");
  if (!note) {
    note = document.createElement("div");
    note.id = "request-error";
    note.className = "banner failed";
    note.onclick = () => note.remove();
    document.getElementById("banner").after(note);
  }
  note.textContent = `${requestConfig.verb.toUpperCase()} ${requestConfig.path} failed (${xhr.status} ${xhr.statusText}). The viewer's terminal has the details. Click to dismiss.`;
});

const story = document.body.dataset.story;
let storyJobs = null;
let voiceJobs = null;

// Each job in a scope (on one subject, if given), with its status and the step it's on; a change means a step wrote new files.
function jobsIn(state, scope, subject = null) {
  const mine = state.jobs.filter((job) => job.scope === scope && (subject === null || job.subject === subject));
  return JSON.stringify(mine.map((job) => [job.id, job.status, job.current]));
}

// Which item this story's running job is on (its @progress step and n). A job that writes its results one at a time
// (a summary per chapter) moves to the next item just after saving one, so a change here means a result landed; panels
// that show those results listen for "story-progress". Unlike "state-changed" it skips the elapsed-time ticks.
let storyProgress = null;
function progressIn(state, subject) {
  const running = state.jobs.find((job) => job.scope === "story" && job.subject === subject && job.status === "running");
  return JSON.stringify(running?.progress ? [running.id, running.current, running.progress.step, running.progress.n] : null);
}

// A focused field means you're mid-edit; a focused button only means you clicked it (Generate beats kept focus and
// stopped the Lab from showing the beats it made).
function editing() {
  return document.querySelector("#story-view .editing, #story-view form :focus:not(button)") !== null;
}

// Reloads the chips, tabs and tab content in place, keeping scroll and open sections, unless you're mid-edit.
function refreshStoryView() {
  if (editing()) return;
  htmx.ajax("GET", location.href, { target: "#story-view", select: "#story-view", swap: "morph:outerHTML" });
}

// The status chips and a tab's own chips (flagged, to review) count flags, lines to review and open questions, so any
// change made on a story page (a POST that succeeded: an answer, an accept, a line edit) redraws them.
document.addEventListener("htmx:afterRequest", (event) => {
  const { requestConfig, successful } = event.detail;
  if (!successful || requestConfig.verb === "get" || !story) return;
  if (document.getElementById("status-chips"))
    htmx.ajax("GET", `/chips/${encodeURIComponent(story)}`, { target: "#status-chips", swap: "morph:outerHTML" });
  if (document.getElementById("page-chips"))
    htmx.ajax("GET", location.href, { target: "#page-chips", select: "#page-chips", swap: "morph:outerHTML" });
});

// On the paragraph page every layer shows the same paragraph, so a save on one layer redraws the others from the files.
document.body.addEventListener("story-edited", () => {
  if (document.body.dataset.tab === "paragraph") refreshStoryView();
});

// After the viewer restarts (a hot reload picking up new code), the page reloads to get it; if you've typed something
// unsent or are in a field, it asks instead of throwing that away.
let boot = null;
function restarted(now) {
  if (boot === null || now === boot) {
    boot = now;
    return false;
  }
  boot = now;
  const unsent = [...fields()].some(changed) || document.querySelector("form :focus, .editing") !== null;
  if (!unsent) {
    location.reload();
    return true;
  }
  if (!document.getElementById("restarted")) {
    const note = document.createElement("div");
    note.id = "restarted";
    note.className = "banner stale";
    note.textContent = "The viewer restarted with new code. Click here to reload when you've saved what you're doing.";
    note.onclick = () => location.reload();
    document.getElementById("banner").after(note);
  }
  return false;
}

// The server sends its state whenever a job, its progress or a service changes; panels listen for "state-changed", and
// voice lab panels for "voice-jobs-changed", which skips progress ticks so the lab doesn't redraw while you work in it.
new EventSource("/api/events").onmessage = (event) => {
  const state = JSON.parse(event.data);
  if (restarted(state.boot)) return;
  htmx.trigger(document.body, "state-changed");
  const voiceNow = jobsIn(state, "voice");
  if (voiceJobs !== null && voiceNow !== voiceJobs) htmx.trigger(document.body, "voice-jobs-changed");
  voiceJobs = voiceNow;
  if (!story) return;
  const now = jobsIn(state, "story", story);
  if (storyJobs !== null && now !== storyJobs) refreshStoryView();
  storyJobs = now;
  const progressNow = progressIn(state, story);
  if (storyProgress !== null && progressNow !== storyProgress) htmx.trigger(document.body, "story-progress");
  storyProgress = progressNow;
};
