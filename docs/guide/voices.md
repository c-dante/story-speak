# Voices and the voice lab

## Voices

A voice is a folder in the library with a `default.wav`. Each story's `cast.json` refers to voices by name and stores
the library path once, so sharing a story means sharing its work directory plus those voice folders.

```
voices/
  warm-narrator/default.wav
  bright-alto/default.wav
  bright-alto/tender.wav      # optional delivery variants
```

```json
{"voice_library": "../../voices",
 "narrator": {"names": ["Watson"], "voice": "warm-narrator", "dialogue_voice": "watson-speaking"},
 "characters": [{"name": "Holmes", "aliases": [], "description": "...", "voice": "bright-alto"}]}
```

- **Clips:** 10–15 s of one speaker, no music or noise, mostly continuous speech. Chatterbox needs more than 5 s, takes
  the voice's sound from the first 10 s and its pacing from about the first 6 s. No transcript is needed.
- **Deliveries:** `neutral`, `amused`, `excited`, `curious`, `tender`, `angry`, `flirty` (playful, teasing, sultry) and
  `commanding` (dominant, demanding). They're chosen for what the stories use and what a clip can carry. Turbo ignores
  emotion settings, so a clip recorded in the right style is the main way to get a delivery. Dropped deliveries read as
  their nearest kept one (`RETIRED_DELIVERIES` in `schema.py`): whisper and sad as tender, shout as angry, scared as
  neutral.
- **Fallbacks:** a missing delivery uses the speaker's nearest recorded one, then their `default.wav`, then Turbo's
  built-in voice. The order is `DELIVERY_FALLBACKS` in `voices.py`. A delivery disabled in the voice's lab counts as
  missing even when its clip is on disk (`disabled` in `voices/<name>/voice.jsonl`). Before rendering, `render` lists every substitution
  with a chunk count, so you can see which clips are worth recording.
- **Narrator:** the narrator's names (e.g. Watson) make that character's dialogue use the narrator voice. Speakers labeled
  `unknown` also use the narrator voice.
- **Narrator's speaking voice:** in a first-person story the narrator both narrates and talks. `dialogue_voice` (the
  narrator card's Speaking voice) is the voice for the narrator's own quoted lines, with its own delivery clips and
  fallbacks; unset, those lines use the narration voice. Speakers labeled `unknown` keep the narration voice.
- **Missing clips:** if an assigned voice has no `default.wav`, `render` stops and names the speaker and voice.

## Voice lab

The viewer's Voices page makes delivery clips from one long recording of a speaker. A voice's page has the Waveform
(pinned to the top as you scroll), Segments and Deliveries sections.

- **Import:** only on the Voices page, one recording per voice: a new voice, or a library voice that has no recording
  yet (give its name). The recording (any audio or video ffmpeg reads) is copied into the voice's `lab/sources/s1/` as
  it came. A job then decodes it to mono 24 kHz `audio.wav` with waveform peaks (`story-lab decode`), and suggests the
  segments worth hearing (`story-lab analyse`). On an 11-minute mp3 that's about half a second plus two seconds.
  Nothing heavier runs on the whole recording.
- **Rating and description:** at the top of a voice's page, saved as you change them to `voices/<name>/voice.jsonl`.
  They show beside the voice in a cast's voice pickers (and under the chosen one) and in the Voices list, for picking
  voices without opening each lab.
- **Disable for stories:** a button on each delivery (not neutral, the default everything falls back to) for one no good
  clip could be made for. Stories then skip its clip, even a saved one, and use the nearest delivery that has one; the
  card says which, and its chip shows ⊘. Speak all skips it. Enable puts it back.
- **Segments:** everything in the lab is a segment, a start and end in one source's `audio.wav`. A segment keeps that
  link to the source from suggestion to saved delivery clip.
  - **Origin:** suggested by the analysis (whole phrases between pauses, 6–15 s) or created by dragging across the
    waveform. Changing a segment's range marks it adjusted.
  - **Measurements:** loudness, loudness swing, pitch and pitch range, plus a score for how far those stand out from
    the source's other segments (outbursts and hushed moments rank high). A range change marks them stale; Refresh
    re-measures that segment's range only and re-scores its source.
  - **Transcript:** only on request, for segments in a delivery (Transcribe runs Whisper on the segment's range). A
    range change marks it stale.
  - **Review:** unplayed, played (its row's ▶, a double-click, or Space or Ctrl+Space with it selected) or rejected.
  - **Deliveries:** a segment can be in several, for a baseline of the voice beside each delivery's affect; in each it's
    enabled or disabled and ordered on its own (see Deliveries). Turbo takes its timbre from the first 10 s of a clip
    and its prosody from the first 15 s, so what comes first in a delivery weighs most.
  - **Overlaps:** segments may overlap; a row names the segments its range crosses.
- **Waveform:** the recording's waveform (wavesurfer.js, drawn from the peaks while the audio streams) shows every
  segment, with the player buttons, zoom and the filter chips. It stays pinned to the top of the page, so it's in view
  while you work through the lists below. The Segments section lists them, sortable by time, score or a cue; its ⓘ
  explains the controls and colours. If decoding or analysis stopped, the Waveform section offers Retry.
  - **Controls:** Ctrl+scroll zooms around the pointer, Shift+scroll pans, Space plays or pauses (with the playhead at
    or past the selected segment's end, it replays the segment from its start), and Ctrl+Space plays the selected
    segment from its start.
  - **Clicking:** a click selects a segment and moves the playhead to its start; a click on the selected segment
    moves the playhead to that spot; a click where there's no segment, or Esc, deselects; a double-click plays or
    pauses the segment.
  - **Colours:** light green unplayed (rows tinted too), blue played (darker stands out more), yellow selected, grey
    rejected, purple in a delivery, and teal part of a saved delivery clip.
  - **Finding a segment:** clicking its times in the list selects it, moves the playhead to its start and scrolls it
    into view at the current zoom; Target (beside the zoom slider) zooms so it fills half the width.
  - **Filters:** one row of chips under the waveform counts unplayed, played, each delivery (in its own colour, across
    the voice, with how long its enabled segments join to, dashed until that reaches the 6 s a reference needs, ✓ once
    its clip is saved) and rejected. Click a chip to show or hide its rows;
    shift+click to show only its rows (again to show all). Reviewed segments sit in a section that starts collapsed.
  - **Editing:** drag a segment or its edges to change it, drag across empty waveform to create one, and press
    Delete (or ✕ in the list) to remove clutter. Rejected segments are locked until restored. Every change saves at
    once.
  - **Reviewing:** the list shows unheard and listened segments, with a Reviewed list under it for progress. Add
    files a segment under the delivery you pick; Reject marks it heard and left out (Restore brings it back). Either
    moves it to Reviewed, where one in a delivery links to it, and selects the next segment to review.
- **Deliveries:** where segments are composed into a voice's delivery clips. Each delivery's clip is its enabled
  segments, cut from their sources, joined in order with a 0.25 s pause, over a faint noise floor (−62 dB, about a
  quiet room's tone). Turbo copies a reference's dead digital silence (a gated recording's gaps) as a robotic wobble
  in every line it speaks; the floor fills it, and always helps. The length shown is the joined clip's. Each delivery
  is a collapsible section (open by default).
  - **Trim:** a per-delivery box that tightens each segment before joining: silent ends cut to 50 ms, pauses inside
    capped at 0.25 s, every cut faded. It helps recordings with long pauses and hard edits and hurts others, so it's
    off until you turn it on, and a saved clip records whether it was trimmed.
  - **Compare trim × EQ:** the second button beside Speak in Preview in Turbo; speaks that line six ways, trim off and on by the `none`, `clear` and `warm` EQs, all with
    one seed so only the reference differs, in a small grid with a player per cell. Use sets the delivery to that
    cell's trim and EQ; "Use for every delivery" copies the delivery's trim and EQ to all of them, since what suits a
    recording tends to suit all its deliveries. Takes are kept in `lab/compare/`, so a re-run only speaks what's new.
    Chatterbox must be running.
  - **Rows:** aligned in columns: an enable box, ↑/↓ to reorder, the same ▶ and clickable range as the segment list
    (both act on the waveform, and the selected segment's row is highlighted here too), its length, a name you can
    edit (it shows the segment id until named, and is shared by every delivery it's in), its transcript on one line
    (click for all of it) or Transcribe, the delivery it's in, and "also in", a menu of the other deliveries to tick it
    into or out of. Changing the delivery
    moves it, following the segment to its new card, opened, scrolled into view and selected. The only player in a
    delivery is Listen, for its joined clip. Changes save as you make them. Disabling a segment keeps it, so you can try
    compositions; ✕ takes it out of that delivery, and out of every delivery it's back in the review list. To trim one,
    drag its edges on the waveform; the new range applies in every delivery it's in.
  - **Preview in Turbo:** always open at the bottom of each delivery, for iterating. Speaks test lines with Turbo's own sampling (0.8, 0.95, 1000, 1.2, not the story render settings) and the delivery's configured prompt (enabled segments plus EQ) as the
    reference (Chatterbox must be running). Every preview is kept in `lab/previews/` and logged in
    `lab/previews.jsonl` with the prompt's fingerprint (its segments, their ranges and the EQ), and listed under the
    box, newest first, tagged "current prompt", "saved clip" or "older prompt". ✕ deletes a preview and its audio.
  - **Transcribe all segments:** above the deliveries, queues one job for every delivery segment with no transcript
    or a stale one. Segments with a job queued or running show "transcribing…" until it finishes.
  - **Speak all:** beside it, queues one job (`story-lab speak`) that speaks each delivery's test line in Turbo with its
    configured prompt, for every delivery that joins to at least 6 s and has no preview of that prompt yet. The takes
    land in each delivery's preview list like Speak's; a delivery being spoken shows "speaking…". The job holds
    Chatterbox while it runs, like a render.
  - **The clip:** the top of each delivery plays its saved `<delivery>.wav` (neutral is `default.wav`), shows the
    joined length of its enabled segments, and badges it "up to date", "changed since saved" or "not saved".
  - **Saving:** Save joins the enabled segments into the clip in the voice folder and moves the clip it replaces into
    `lab/replaced/`. A clip under 6 s is refused, since Turbo takes its pacing from the first 6 s of a reference.
  - **EQ:** Chatterbox copies the sound of its reference, so a thin clip makes every line tinny and a muffled one
    makes it dull. Each delivery has a three-band EQ (`schema.Eq`), baked into the clip on Save and used by Preview
    in Turbo: a low shelf (Hz, dB), a middle band (Hz, width in octaves, dB) and a high shelf (Hz, dB), each ±12 dB.
    - **Presets** fill in the bands: `none`, `warm` (thin or tinny: lifts below 300 Hz, softens above 6 kHz),
      `clear` (muffled: lifts above 3 kHz, trims mud) or `soften` (harsh or hissy: cuts around 7 kHz). Choosing
      `custom` shows the bands, starting from the current settings, for editing by hand; a preset hides them again.
      The card suggests a preset from where the joined segments' energy sits.
    - **Tag:** the preset's name, or `custom-` plus a short hash of the bands, names the EQ in fingerprints and file
      names. A saved clip records the tag and the exact bands.
    - **Hearing it:** changing the EQ marks the clip "changed since saved", and the "unsaved" player beside the saved
      one plays exactly what Save would write, so you can compare before saving.
    - EQ shapes what's there; it can't restore a low end the recording never had. Above 8 kHz it does nothing,
      since S3Gen's mel stops there, and it can't remove the shake the vocoder adds to every voice, most on high
      ones (see "Why some voices sound tinny and shaky" in [the voice lab ideas](../design/voice-lab-ideas.md)). For a library clip the lab didn't
      make, `story-lab eq voices/<name>/<clip>.wav <preset>` applies a preset and keeps the original in the voice's
      `lab/replaced/`.
  - **Notes:** each delivery has a notes box that saves as you type (kept in `lab/delivery_settings.jsonl`).
  - **Transcript:** Transcribe runs Whisper on the whole saved clip (`story-lab transcribe-clip`); the transcript shows
    under the player and is kept on the saved record in `lab/deliveries.jsonl`, until the next save.
- **Provenance:** `lab/sources.jsonl` records each recording, and `lab/sources/<id>/segments.jsonl` holds its
  segments. `lab/deliveries.jsonl` records which segments, in what order, made each saved delivery clip. So any
  delivery clip traces back to the seconds of the recordings it came from.
- **Older labs:** `story-lab migrate voices/<name>` folds a lab from before segments carried everything
  (`regions.jsonl` plus `lab/candidates.jsonl`) into `segments.jsonl`, renaming the old files `*.migrated`.
- **Still to come:** the lab is one flow, slicing a recording into delivery clips. Making clips the recording lacks
  (generating with the original Chatterbox, converting a performance with ChatterboxVC) is a separate flow, specced
  with the other ideas in [the voice lab ideas](../design/voice-lab-ideas.md). Two offline tools ship with
  story-speak, outside the viewer:
  - **`python -m story_speak.tools.emotion_bank <expresso> <out>`** cuts acted performances per style out of the
    Expresso dataset, the shared source for converted deliveries.
  - **`python -m story_speak.tools.post_matrix <files or folders> --out <folder>`** writes each source through every
    post-process (none, 8 kHz low-pass, `afftdn` denoise, -6 dB shelf above 5 kHz) × EQ preset pair as
    `<post>__<eq>.wav`, one folder per source, each level-matched to its source. `--posts` and `--eqs` narrow the
    matrix.

  The experiments that load Chatterbox models directly (comparing references, ChatterboxVC style transfer) need the
  models in-process, so they stay with Chatterbox, not here.

