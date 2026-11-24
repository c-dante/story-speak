import WaveSurfer from "https://unpkg.com/wavesurfer.js@7.9.5/dist/wavesurfer.esm.js";
import RegionsPlugin from "https://unpkg.com/wavesurfer.js@7.9.5/dist/plugins/regions.esm.js";
import TimelinePlugin from "https://unpkg.com/wavesurfer.js@7.9.5/dist/plugins/timeline.esm.js";

// The voice lab's segment editor: a source's waveform drawn from precomputed peaks while the audio streams, with its
// segments as regions you select, move, resize, draw and delete. Every change is saved to the server as it's made.

const UNPLAYED = (score) => `rgba(74, 222, 128, ${Math.min(0.2 + score * 0.1, 0.45)})`;
const PLAYED = (score) => `rgba(37, 99, 235, ${Math.min(0.15 + score * 0.12, 0.45)})`;
const SELECTED = "rgba(234, 179, 8, 0.45)";
const STATE_COLORS = {
  delivery: "rgba(147, 51, 234, 0.35)", kept: "rgba(13, 148, 136, 0.4)", rejected: "rgba(127, 127, 127, 0.28)",
};
const MAX_PX_PER_SECOND = 100;
const ZOOM_PER_WHEEL_PIXEL = 0.002;
const FOCUS_SHARE = 0.5;
const END_SLACK_SECONDS = 0.05;
let editor = null;

// The waveform's drawable width: the box minus the padding that keeps the first and last seconds off its edges.
function innerWidth(root) {
  const style = getComputedStyle(root);
  return root.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
}

async function mount(root) {
  editor?.wavesurfer.destroy();
  root.dataset.mounted = "1";
  const config = JSON.parse(root.dataset.config);
  const { seconds, peaks } = await (await fetch(config.peaks)).json();
  const fit = innerWidth(root) / seconds;
  const regions = RegionsPlugin.create();
  const wavesurfer = WaveSurfer.create({
    container: root, url: config.audio, peaks: [peaks], duration: seconds, height: 140, minPxPerSec: fit,
    waveColor: "#8a94a6", progressColor: "#4b5563", cursorColor: "#d97706", normalize: true, autoScroll: true,
    plugins: [regions, TimelinePlugin.create()],
  });
  editor = {
    root, wavesurfer, regions, fit, zoom: fit, url: config.segments_url, selected: null, playing: null,
    segments: new Map(config.regions.map((s) => [s.id, s])),
    slider: document.querySelector("[data-lab=zoom]"), note: document.querySelector("[data-lab=note]"),
  };
  root.addEventListener("wheel", wheel, { passive: false });
  wavesurfer.on("play", markPlaying);
  wavesurfer.on("timeupdate", stopAtSegmentEnd);
  wavesurfer.on("interaction", leaveSegment);
  wavesurfer.on("pause", () => {
    if (!wavesurfer.isPlaying()) editor.playing = null;
    markPlaying();
  });

  wavesurfer.on("ready", () => {
    for (const s of editor.segments.values()) {
      const editable = s.state !== "rejected";
      regions.addRegion({ id: s.id, start: s.start, end: s.end, color: colorOf(s), drag: editable, resize: editable });
    }
    if (editor.segments.has(config.segment)) select(config.segment);
    if (config.focus) centre(...config.focus);
  });
  regions.enableDragSelection({ color: UNPLAYED(0) });
  regions.on("region-created", (region) => editor.segments.has(region.id) || draw(region));
  regions.on("region-updated", (region) => editor.segments.has(region.id) && move(region));
  regions.on("region-clicked", (region, event) => {
    if (region.id === editor.selected) return;
    event.stopPropagation();
    pick(region.id);
  });
  regions.on("region-double-clicked", (region, event) => {
    event.stopPropagation();
    playSegment(region.id);
  });
}

// Moves to another segment: playback stops and the playhead goes to its start.
function pick(id) {
  stop();
  select(id);
  editor.wavesurfer.setTime(editor.segments.get(id).start);
}

// Plays a segment from its start to its end, or pauses it if it's the one playing.
function playSegment(id) {
  select(id);
  if (editor.playing === id && editor.wavesurfer.isPlaying()) {
    stop();
    return;
  }
  playWithin(id);
}

// wavesurfer's own stop at a segment's end is forgotten whenever the playhead is set (a click inside the playing
// segment does that) and only checked while the tab draws frames, so the segment's end is enforced here too.
function stopAtSegmentEnd(time) {
  const segment = editor.segments.get(editor.playing);
  if (segment && editor.wavesurfer.isPlaying() && time >= segment.end) {
    stop();
    editor.wavesurfer.setTime(segment.end);
  }
}

// Pauses and updates the play buttons at once, rather than when the player's pause event arrives.
function stop() {
  editor.wavesurfer.pause();
  editor.playing = null;
  markPlaying();
}

// Clicking the waveform outside the playing segment while it plays turns it into plain playback from there; clicking
// where no segment is deselects.
function leaveSegment(time) {
  const segment = editor.segments.get(editor.playing);
  if (segment && (time < segment.start || time >= segment.end)) {
    editor.playing = null;
    markPlaying();
  }
  const inside = [...editor.segments.values()].some((s) => time >= s.start && time < s.end);
  if (!inside) select(null);
}

// Plays a segment from a point (its start by default) to its end; playing a segment marks it listened.
function playWithin(id, from) {
  const segment = editor.segments.get(id);
  editor.playing = id;
  markListened(id);
  markPlaying();
  editor.wavesurfer.play(from ?? segment.start, segment.end);
}

// Space and Play/pause: with the playhead inside the selected segment, plays from there and stops at the segment's
// end; at or past its end, replays it from its start; before it, the recording from the playhead.
function togglePlayback() {
  const { wavesurfer } = editor;
  if (wavesurfer.isPlaying()) {
    stop();
    return;
  }
  const segment = editor.segments.get(editor.selected);
  const now = wavesurfer.getCurrentTime();
  if (segment && now >= segment.end - END_SLACK_SECONDS) {
    playWithin(segment.id);
  } else if (segment && now >= segment.start) {
    playWithin(segment.id, now);
  } else {
    wavesurfer.play();
  }
}

// The segment to review after this one in the list's order, or the one before it when it's last.
function nextToReview(id) {
  const rows = [...document.querySelectorAll("#segments-review tr[data-segment]")];
  const ids = rows.filter((row) => !row.hidden || row.dataset.segment === id).map((row) => row.dataset.segment);
  const at = ids.indexOf(id);
  return at < 0 ? null : ids[at + 1] ?? ids[at - 1] ?? null;
}

// After adding or rejecting a segment, selects the next one to review and scrolls it into view.
function advance(next) {
  if (!next || !editor.segments.has(next)) return;
  pick(next);
  reveal(next);
}

// Shows ⏸ on the segment that's playing and ▶ on the rest.
function markPlaying() {
  const playing = editor?.playing ?? null;
  document.querySelectorAll("[data-lab-play]").forEach((button) => {
    button.textContent = button.dataset.labPlay === playing ? "⏸" : "▶";
    button.title = button.dataset.labPlay === playing ? "Pause" : "Select and play";
  });
}

// Playing a segment (its row's ▶, a double-click, Space or Ctrl+Space on it) marks an unheard one listened: its row and
// region change at once, then the server records it.
async function markListened(id) {
  const segment = editor.segments.get(id);
  if (!segment || segment.review !== "unreviewed") return;
  segment.review = "listened";
  if (segment.state === "unreviewed") segment.state = "listened";
  regionOf(id)?.setOptions({ color: colorOf(segment) });
  document.querySelector(`#lab-segments tr[data-segment="${id}"]`)?.classList.remove("unreviewed");
  try {
    await post(`${editor.url}/${id}/listened`, {});
    listChanged();
  } catch (error) {
    say(error.message);
  }
}

// Light green unplayed and blue played (darker stands out more), yellow selected, grey rejected, purple in a delivery,
// teal part of a saved delivery clip.
function colorOf(segment) {
  if (segment.id === editor.selected) return SELECTED;
  if (segment.state === "unreviewed") return UNPLAYED(segment.score);
  return STATE_COLORS[segment.state] ?? PLAYED(segment.score);
}

// Picks up each segment's state after changes elsewhere (listened, added, kept, rejected) and recolours it; rejected
// segments are locked.
async function refreshStates() {
  if (!editor) return;
  const response = await fetch(`${editor.url}.json`);
  if (!response.ok) return;
  const current = await response.json();
  const ids = new Set(current.map((segment) => segment.id));
  for (const id of [...editor.segments.keys()].filter((id) => !ids.has(id))) {
    regionOf(id)?.remove();
    editor.segments.delete(id);
  }
  for (const segment of current) {
    editor.segments.set(segment.id, segment);
    const editable = segment.state !== "rejected";
    const options = { color: colorOf(segment), drag: editable, resize: editable };
    const region = regionOf(segment.id);
    if (region) region.setOptions(options);
    else editor.regions.addRegion({ id: segment.id, start: segment.start, end: segment.end, ...options });
  }
  markRow();
}

function regionOf(id) {
  return editor.regions.getRegions().find((region) => region.id === id);
}

function select(id) {
  const previous = editor.selected;
  editor.selected = id;
  for (const changedId of [previous, id]) {
    const segment = editor.segments.get(changedId);
    if (segment) regionOf(changedId)?.setOptions({ color: colorOf(segment) });
  }
  markRow();
}

// Highlights the selected segment's rows, and the chips it counts under: each delivery it's in, or its review state.
function markRow() {
  document.querySelectorAll("#lab-segments tr[data-segment], #lab-deliveries .delivery-row[data-segment]").forEach((row) => {
    row.classList.toggle("selected", row.dataset.segment === editor?.selected);
  });
  const segment = editor?.segments.get(editor.selected);
  const filed = segment && ["delivery", "kept"].includes(segment.state);
  const keys = new Set(!segment ? [] : filed ? segment.deliveries.map((m) => `delivery:${m.delivery}`) : [segment.state]);
  document.querySelectorAll("[data-lab-filter]").forEach((chip) => chip.classList.toggle("current", keys.has(chip.dataset.labFilter)));
}

async function post(url, fields) {
  const response = await fetch(url, { method: "POST", body: new URLSearchParams(fields) });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function say(message) {
  editor.note.textContent = message;
  editor.note.className = message ? "note error" : "note";
}

function listChanged() {
  say("");
  htmx.trigger(document.body, "segments-changed");
}

// A region dragged out of empty waveform becomes a created segment once the server has saved it.
async function draw(region) {
  try {
    const segment = await post(editor.url, { start: region.start, end: region.end });
    region.setOptions({ id: segment.id, start: segment.start, end: segment.end });
    editor.segments.set(segment.id, { ...segment, state: segment.review });
    select(segment.id);
    listChanged();
  } catch (error) {
    region.remove();
    say(error.message);
  }
}

// A moved or resized segment is saved (and goes stale until refreshed); if the server refuses it, it snaps back.
async function move(region) {
  const before = editor.segments.get(region.id);
  try {
    const segment = await post(editor.url, { segment: region.id, start: region.start, end: region.end });
    editor.segments.set(segment.id, { ...before, ...segment });
    region.setOptions({ start: segment.start, end: segment.end });
    select(segment.id);
    listChanged();
  } catch (error) {
    region.setOptions({ start: before.start, end: before.end });
    say(error.message);
  }
}

// Rejects a segment (greyed and locked) and moves on to the next to review, or restores it for review.
async function reject(id, rejected) {
  const next = rejected ? nextToReview(id) : null;
  try {
    await post(`${editor.url}/${id}/reject`, { rejected });
    listChanged();
    advance(next);
  } catch (error) {
    say(error.message);
  }
}

// Re-measures a stale segment on its current range.
async function refreshSegment(id) {
  try {
    await post(`${editor.url}/${id}/refresh`, {});
    await refreshStates();
    listChanged();
  } catch (error) {
    say(error.message);
  }
}

async function remove(id) {
  try {
    await post(`${editor.url}/${id}/delete`, {});
    regionOf(id)?.remove();
    editor.segments.delete(id);
    if (editor.selected === id) editor.selected = null;
    listChanged();
  } catch (error) {
    say(error.message);
  }
}

// Target: zooms so the stretch fills FOCUS_SHARE of the waveform's width, centred.
function focusOn(start, end) {
  zoomTo((innerWidth(editor.root) * FOCUS_SHARE) / Math.max(end - start, 0.1));
  centre(start, end);
}

// Scrolls a segment as near the middle of the view as it goes, keeping the zoom.
function reveal(id) {
  const segment = editor.segments.get(id);
  if (segment) centre(segment.start, segment.end);
}

function centre(start, end) {
  editor.wavesurfer.setScroll(((start + end) / 2) * editor.zoom - innerWidth(editor.root) / 2);
}

// Ctrl+wheel zooms around the pointer, shift+wheel pans; a plain wheel is left to scroll the page.
function wheel(event) {
  const { wavesurfer, root } = editor;
  const delta = event.deltaY || event.deltaX;
  if (event.ctrlKey) {
    event.preventDefault();
    const x = event.clientX - root.getBoundingClientRect().left - parseFloat(getComputedStyle(root).paddingLeft);
    const time = (wavesurfer.getScroll() + x) / editor.zoom;
    zoomTo(editor.zoom * Math.exp(-delta * ZOOM_PER_WHEEL_PIXEL));
    wavesurfer.setScroll(time * editor.zoom - x);
  } else if (event.shiftKey) {
    event.preventDefault();
    wavesurfer.setScroll(wavesurfer.getScroll() + delta);
  }
}

function zoomTo(pxPerSecond) {
  editor.zoom = Math.min(Math.max(pxPerSecond, editor.fit), MAX_PX_PER_SECOND);
  editor.wavesurfer.zoom(editor.zoom);
  editor.slider.value = sliderFor(editor.zoom);
}

// The zoom slider runs 0-100 from the whole source fitting the width to MAX_PX_PER_SECOND, in even steps of
// magnification so each notch feels the same at any zoom.
function zoomFor(slider) {
  return editor.fit * (MAX_PX_PER_SECOND / editor.fit) ** (slider / 100);
}

function sliderFor(pxPerSecond) {
  return (100 * Math.log(pxPerSecond / editor.fit)) / Math.log(MAX_PX_PER_SECOND / editor.fit);
}

function mountAll() {
  const root = document.querySelector("#waveform:not([data-mounted])");
  if (root) mount(root);
  markRow();
  markPlaying();
  applyFilters();
}

// The segment list's filter chips (unplayed, played, each delivery, rejected) hide the rows they name; kept across the
// list's refreshes.
const hiddenRows = new Set();

// A click shows or hides one chip's rows; shift+click solos it (hides every other chip's), or shows all again if it was
// already the only one showing.
function toggleFilter(key, solo) {
  const others = [...document.querySelectorAll("[data-lab-filter]")].map((chip) => chip.dataset.labFilter).filter((k) => k !== key);
  if (solo) {
    const alreadySolo = !hiddenRows.has(key) && others.every((k) => hiddenRows.has(k));
    hiddenRows.clear();
    if (!alreadySolo) others.forEach((k) => hiddenRows.add(k));
  } else {
    hiddenRows.has(key) ? hiddenRows.delete(key) : hiddenRows.add(key);
  }
  applyFilters();
}

function applyFilters() {
  document.querySelectorAll("[data-lab-filter]").forEach((chip) => chip.classList.toggle("off", hiddenRows.has(chip.dataset.labFilter)));
  document.querySelectorAll("#lab-segments tr[data-filter]").forEach((row) => {
    row.hidden = row.dataset.filter.split(" ").every((key) => hiddenRows.has(key));
  });
}

document.addEventListener("click", (event) => {
  if (!editor) return;
  const target = event.target.closest("[data-lab], [data-lab-play], [data-lab-focus], [data-lab-delete], [data-lab-reject], [data-lab-refresh], [data-lab-filter]");
  if (!target) return;
  const { lab, labPlay, labFocus, labDelete, labReject, labRefresh, labFilter, rejected } = target.dataset;
  if (labFilter) {
    toggleFilter(labFilter, event.shiftKey);
    const reviewed = document.getElementById("segments-reviewed-details");
    if (reviewed && !hiddenRows.has(labFilter) && document.querySelector(`#segments-reviewed tr[data-filter~="${labFilter}"]`)) reviewed.open = true;
  }
  if (labReject) reject(labReject, rejected === "true");
  if (labRefresh) refreshSegment(labRefresh);
  if (lab === "play") togglePlayback();
  if (lab === "play-selected" && editor.selected) playSegment(editor.selected);
  if (lab === "delete-selected" && editor.selected) remove(editor.selected);
  if (labPlay && editor.segments.has(labPlay)) playSegment(labPlay);
  if (lab === "target" && editor.selected) {
    const segment = editor.segments.get(editor.selected);
    focusOn(segment.start, segment.end);
  }
  if (labFocus && editor.segments.has(labFocus)) {
    event.preventDefault();
    pick(labFocus);
    reveal(labFocus);
  }
  if (labDelete) remove(labDelete);
  if (target.tagName === "BUTTON") target.blur();
});

document.addEventListener("input", (event) => {
  if (editor && event.target.dataset.lab === "zoom") zoomTo(zoomFor(Number(event.target.value)));
});

// Space plays, Ctrl+Space replays the selected segment from its start, and Delete removes it, anywhere but a text field,
// so a focused button never eats them.
document.addEventListener("keydown", (event) => {
  if (!editor || event.target.closest("input, textarea, select")) return;
  if (event.code === "Space" && event.ctrlKey && editor.selected) {
    event.preventDefault();
    playWithin(editor.selected);
  } else if (event.code === "Space") {
    event.preventDefault();
    togglePlayback();
  } else if ((event.key === "Delete" || event.key === "Backspace") && editor.selected) {
    event.preventDefault();
    remove(editor.selected);
  } else if (event.key === "Escape" && editor.selected && !event.target.closest("dialog")) {
    select(null);
  }
});

// An Add form that worked (its response announces segments-changed) moves on to the next segment to review.
document.addEventListener("htmx:afterRequest", (event) => {
  const form = event.detail.elt;
  if (!editor || !form.id?.startsWith("segment-add-")) return;
  if (!event.detail.xhr.getResponseHeader("HX-Trigger")?.includes("segments-changed")) return;
  advance(nextToReview(form.id.slice("segment-add-".length)));
});

// A segment moved to another delivery from its row follows to its new card: that card opens, scrolls into view and the
// segment is selected, so the row doesn't just vanish.
let movingFrom = null;
document.addEventListener("htmx:beforeRequest", (event) => {
  const form = event.detail.elt;
  if (!form.id?.startsWith("delivery-segment-form-")) return;
  const card = form.elements.card.value, to = form.elements.delivery.value;
  movingFrom = to !== card ? { segment: form.dataset.segment, to } : null;
});
document.addEventListener("htmx:afterSettle", () => {
  if (!movingFrom) return;
  const { segment, to } = movingFrom;
  movingFrom = null;
  const row = document.getElementById(`delivery-segment-form-${to}-${segment}`);
  const moved = row?.closest("details");
  if (!row || !moved) return;
  moved.open = true;
  if (editor?.segments.has(row.dataset.segment)) select(row.dataset.segment);
  row.scrollIntoView({ behavior: "smooth", block: "center" });
});

document.addEventListener("htmx:afterSettle", mountAll);
document.addEventListener("segments-changed", refreshStates);
document.addEventListener("lab-changed", refreshStates);
document.addEventListener("voice-jobs-changed", refreshStates);
mountAll();
