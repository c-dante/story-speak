# Voice lab: ideas not built yet

Specs for later, and what's been learned on the way. Of the code, only `story_speak.tools.emotion_bank` exists here.
The experiments that load Chatterbox models in-process (`compare_references.py`, `style_transfer.py`) live with
Chatterbox, in its `scripts/`, since story-speak only talks to Chatterbox over HTTP.

## Where the current lab stops

The voice page today is one flow: take a single long recording of a speaker, slice it on the waveform, and file the
slices into delivery clips (`tender.wav`, `angry.wav`, …) that Turbo uses as voice prompts. Everything in it is a
segment, a range of that recording. It can only find a delivery the speaker already performed somewhere in it; a calm
interview has no `angry`.

The ideas below go past that. Some extend the slicing flow (matching, several speakers). Making clips the recording
lacks is a separate flow with its own page, which hands its results to the same deliveries.

## Why some voices sound tinny and shaky

Investigated 2026-11-05 on the lab voices and their Turbo previews. Shelved, not solved.

**Where it comes from**

- **The vocoder:** a reference's own mel played straight through S3Gen's HiFT vocoder, with nothing generated, already
  shakes, for voice A and for voice B alike. Every voice has it; what differs is how much it shows.
- **High voices show it most:** voice A (310–490 Hz) and voice C rate lowest; the 230–300 Hz voices rate
  highest. The source files don't explain it: all four lab voices come from 192 kbps MP3s through the same chain.
- **Voice A is past S3Gen's register:** converting her own 481 Hz `angry.wav` into herself with ChatterboxVC came
  out at 402 Hz, wobbly and strange. The decoder pulls pitch toward ordinary adult speech.
- **Nothing above 8 kHz is modelled:** S3Gen's mel stops at 8 kHz (`fmax` in `models/s3gen/utils/mel.py`), so
  8–12 kHz in every take is the vocoder's invention, and a reference's EQ above 8 kHz reaches nothing.

**Tried, and didn't help**

- **Post-processing:** low-passing at 8 or 6.5 kHz, or median-smoothing the band above 4 kHz over time. An 8 kHz cut
  sometimes sounds clearer, probably just as EQ.
- **Split conditioning:** acoustics from a neutral clip with T3's pacing tokens from a delivery clip wobbled more than
  either clip alone. A delivery's steadiness has to come from its own clip.
- **Vocoder inference:** float64 phase (float32's error is under 0.01 rad, measured) and interpolating the vocoder's
  pitch between its 20 ms frames instead of holding it made no audible difference.
- **Another vocoder:** CosyVoice2's `hift.pt` (same architecture and mel settings, separately trained) loads into the
  same class and wobbles much the same.
- **The AMD GPU:** CPU decodes shake the same (voice A's `lab/cpu-compare/`).

**Left to try**

- **An enhancer after rendering:** resemble-enhance or a similar speech enhancer on each chunk, in its own
  environment. Hides the shake rather than removing it.
- **Fine-tuning the vocoder** (and for voice A's register, S3Gen's decoder) on a voice's own recordings plus the
  emotion bank, with CosyVoice's GAN training code. The only fix for the cause.

**Measuring:** `compare_references.py` prints HF harmonic and HF jitter columns (4–10 kHz harmonicity and level
jitter). Turbo takes score 4–6 dB noisier than their references there, but the columns didn't track what's heard
(they rated the bad voice A round trip cleaner), so judge by ear.

## Make clips the recording lacks

A flow beside slicing, for deliveries the recording doesn't have, or has too little of to reach the 6 s a reference
needs. It produces candidate takes; the ones you keep become delivery clips the same way sliced ones do.

### Generate: the original Chatterbox speaks it

- **Model:** the original (non-Turbo) Chatterbox, which honours `exaggeration` and `cfg_weight` where Turbo ignores
  them. It clones the voice from a reference clip, by default the voice's `default.wav`, or a delivery clip closer to
  the target (generating `excited` from `amused`).
- **Input:** lines written for the delivery, starting from that delivery's preview lines, plus the knobs:
  `exaggeration` (around 0.7 and up for strong emotion), `cfg_weight` (around 0.3 to slow the pacing that high
  exaggeration speeds up), `temperature` and a seed.
- **Takes:** emotion strength is hit-or-miss, so each line is generated several times with different seeds, and you
  pick. A run is: lines × takes per line, each take kept with everything that made it.
- **Good for:** deliveries the speaker never performed but that the model can push toward (excited, amused, tender).

### Convert: ChatterboxVC re-voices a performance

- **Model:** ChatterboxVC keeps a performance's pitch, timing and intensity and replaces its timbre with this voice's
  (from a reference clip, as above).
- **Input:** a performance that already has the emotion: a recording you act yourself, a clip uploaded from elsewhere,
  or another library voice's delivery clip (another voice's `angry.wav`).
- **Good for:** deliveries a model won't reach by exaggeration alone (angry, commanding, a laugh), since the emotion
  comes from a real performance.

### The emotion bank: performances shared by every voice

Most source recordings never perform most deliveries, so conversion needs a fixed baseline: a few clean, acted
performances per delivery, chosen once and converted into each voice.

- **Source:** [Expresso](https://speechbot.github.io/expresso) (Meta, CC BY-NC 4.0, personal use only): 4 speakers
  (2 female), studio 48 kHz, read and improvised styles. The Hugging Face copy has the read styles only; angry,
  desire, projected and sympathetic are only in the improvised dialogues of the full release
  (`expresso.tar`, 36 GB, stereo with one actor per channel).
- **Mapping:** neutral ← default, excited ← happy, angry ← angry, tender ← sympathetic or calm, flirty ← desire,
  commanding ← projected or enunciated, curious ← confused or awe, amused ← laughing or sarcastic.
- **Picking:** `story_speak.tools.emotion_bank` cut 6–15 s solo stretches of the two female speakers (ex02, preferred, and
  ex04), 20 per style, ranked by distance from each speaker's default cues, into
  an emotion-bank folder with `bank.jsonl`. Review stays by ear.
- **Register limit:** ChatterboxVC renders through the same S3Gen decoder as Turbo, which pulls pitch toward ordinary
  adult speech. ex02's 226 Hz angry converted into voice A landed at 309 Hz, below her 335–490 Hz. Conversion suits
  voices near the bank's 245–300 Hz (voice B, voice D, untested yet); a voice far above it
  keeps the deliveries its own recordings have. `compare_references.py --convert-to <clip>` runs the test.
- **Emotion doesn't survive (tried 2026-11-05):** `style_transfer.py` converted ex02's angry, sympathetic,
  calm, laughing and sarcastic clips into voice B and spoke a Turbo take from each. The timbre carried over
  (speaker similarity 0.88–0.92 to her default, against 0.93–0.95 for her own clips), but the emotion didn't. Conversion
  keeps loudness swing and drops pitch movement (sympathetic's 28–35 semitone range came out at 6–22), because S3Gen
  rebuilds pitch from the target voice. Every Turbo take then landed at 17–21 dB swing and 8–16 semitones, whatever
  the delivery. The ex02 clips were mild to begin with: the angry ones (12–18 dB, 7–12 st) swing less than voice B's
  own `default.wav` (18 dB, 14 st).
- **Baseline picks:** `baseline.json` in the bank maps each delivery to the chosen performance (angry so far:
  `ex02/angry/ex04-ex02_angry_006_c2_305.62.wav`).

### Review and filing

- **Takes are reviewed like segments:** play, played/unplayed, reject, add to a delivery. The interaction should match
  the slicing flow (chips, filters, Reviewed section, auto-advance) even though there's no long waveform.
- **Mixing:** a delivery can join sliced segments and generated or converted takes. Its saved clip still records what
  it was joined from, and for a take, how the take was made.
- **Checking a take:** Whisper confirms the words came out right (generation can skip or slur words); the cues we
  measure on segments (loudness, swing, pitch range) show whether the emotion moved the delivery at all, compared with
  the voice's neutral clip.

### Provenance

Each take records its method (generated or converted), the reference clip it cloned from, the text or the performance,
and every knob and seed, so any delivery clip still traces back to exactly how it was made. Takes live under the
voice's lab (for example `lab/takes/<run>/`), never only in a temporary folder.

### Running the models

- **A lab model service** loads the original Chatterbox and ChatterboxVC. Like the other services, it's started by
  you from the Services page, not automatically, and it may not fit in memory beside Turbo; the services page already
  lets you choose to run both.
- **Generation and conversion run as jobs** on the shared job queue, a run at a time, with progress per take.

### Open questions

- **How takes fit the segment model.** Today a delivery joins segments, and a segment is always a range of a recording.
  Either a run becomes its own generated source (all its takes in one `audio.wav`, each take a segment over it, so the
  existing review and filing work unchanged), or deliveries learn to join a second kind of part, a take file.
  The first reuses the most; the second matches the separate flow better.
- **Where performances come from** for conversion: the emotion bank first; upload, record in the browser, or another
  library voice's clip beside it.
- **Takes per line,** and whether a run should stop early once a take passes the checks.
- **Turbo-only alternatives:** paralinguistic tags or a different emotional TTS, if the original Chatterbox's
  exaggeration proves too weak.

## Find more segments like the ones in a delivery

Not built. An earlier version found the speaker with Chatterbox's speaker encoder, loaded into the viewer, and ranked a
delivery search by cue closeness. It was removed when story-speak split from Chatterbox, since it was little used and
pulled the model in-process. Bringing it back means a fingerprint endpoint on the Chatterbox server (`POST /embed`:
waveforms in, unit-length speaker vectors out), with the windowing and ranking here. Beyond that, the speaker encoder
can't tell deliveries apart by how they're spoken; that's the part below.

Once a delivery has a few segments, use them as examples to search the rest of the recording (and other sources of
the same voice) for segments that sound like them.

- **Input:** a delivery's segments, enabled or all of them.
- **Profile:** what they share, from the cues we already measure (loudness, loudness swing, pitch, pitch range, words
  per second where transcribed). Later, a speech-emotion or speaker embedding per segment if the cues aren't enough to
  tell deliveries apart.
- **Search:** score every segment not yet in a delivery or rejected by its distance to that profile, and offer a
  "like tender" sort in the segment list. Candidates could also come from stretches no segment covers yet: run the
  phrase finder over the gaps and score those.
- **Review stays manual:** matches are suggestions; they still go through play, Add or Reject.
- **Open questions:** how many examples make a usable profile; whether one profile per delivery is enough or a
  delivery needs several (a quiet tender and a breathy tender); whether rejected segments in the same neighbourhood
  should count against a match.

## Several voices from one recording

A long recording often has more than one speaker (an interview, a scene, a podcast). Today the whole source belongs to
one voice.

- **Diarization:** find who speaks when (a diarization model, pyannote or similar, on the CPU or as a job), and record
  each stretch's speaker label on the source.
- **Segments:** suggested segments take the speaker label of the stretch they fall in; segments that cross a speaker
  change are flagged, like overlaps are now.
- **Voices:** a source can feed more than one voice. Either the source moves to a shared place and each voice's lab
  points at it with a speaker filter, or importing into a second voice reuses the decoded audio by its sha1 instead of
  copying it.
- **UI:** the waveform shades or labels speakers; the segment list filters by speaker; Add files a segment under a
  delivery of the voice its speaker is assigned to.
- **Open questions:** where a source lives when two voices use it; naming speakers (labels from the model are just
  SPEAKER_00, SPEAKER_01); what happens when diarization is wrong and a segment needs moving to another speaker.
