# Audio

## Audio files

Chunk wavs are named `<position>_<speaker>_<hash>.wav`, e.g. `0007_holmes_3f9c1a2b7e40.wav`. The hash covers the voice
clip, the text sent (after respellings), seed, continuity mode and the speaker's sampling values:

- After you edit a story, only chunks whose content changed are generated again.
- A chunk whose position shifts is renamed, not regenerated.
- Identical lines share one render.
- Unused wavs are deleted on any full render (without `--limit`).

Changing a voice in `cast.json` only needs `render` to run again.

Render safeguards, which apply to both new and cached chunks:

- **Speech-rate check:** a take whose audio is far too long or too short for its text (outside 7–35 characters per
  second) is retried.
- **Word check:** each take is transcribed with Whisper (`small.en` on the CPU, `asr.py`) and compared with the
  chunk's text. A word heard as a different word ("noticed → knotted") or missing is a failed take and is retried.
  It tolerates what recognition varies on by itself: short words, numbers heard as digits, contractions and
  near-spellings of names, and abbreviations Whisper writes for a spelled-out word ("Mr." for "mister", "Dr.", "OK").
  It also passes what an accent blurs: spoken reductions either way round ("wanna" for "want to", "gonna", "'em") and
  words that sound alike by the CMU pronouncing dictionary, where only vowels may differ and voiced pairs count as one
  sound ("raise" heard as "race"). A wrong consonant ("met" heard as "fed") is still flagged, and a word the dictionary
  doesn't know (most names) falls back to spelling. `render --no-word-check` skips it. The model downloads on first use. When Whisper is the one that's wrong, the × on
  a chunk's "said X → Y" badge dismisses that one badge (a repeated mismatch has one badge per time it was heard): the kept take's mismatch moves to `dismissed`
  in its render record (shown in the details table), the take is checked again, and the chunk stops showing as broken
  unless something else is still wrong with it (a long pause or an implausible length).
- **Pause check:** a take with a silence longer than 1.2 s inside it (`MAX_PAUSE_SECONDS` in `audio.py`) fails and
  is retried; silence before and after the speech doesn't count. The details table shows each take's longest pause.
- **Event tags:** `attribute` keeps tags like `[gasp]` only on dialogue. A tag on narration would be spoken by the
  narrator mid-chunk, and Turbo turns a stray tag into dead air.
- **Symbols read aloud:** before normalizing, `chunk` drops marks NeMo would otherwise say (`drop_spoken_symbols` in
  `text_prep.py`): a tilde ending a sentence ("Sure~ It's fine") becomes its full stop, one before a number ("~5
  minutes") becomes "about", and any other tilde or asterisk ("Hiii~ there", "*really*") is dropped as tone or emphasis.
- **Written sounds:** `chunk` swaps sounds written into dialogue for Turbo's tags before normalizing (`sound_tags` in
  `text_prep.py`), since NeMo would otherwise read "*sighs*" as "asterisk sighs asterisk". Stage directions in
  asterisks, brackets or parentheses ("*laughs*", "(clears her throat)") become `[laugh]`, `[clear throat]` and so on
  for every tag Turbo knows. So do sounds spelled as speech: "hahaha" → `[laugh]`, "heh heh" or "hehe" → `[chuckle]`,
  "ahem" → `[clear throat]`, "shhh" → `[shush]`, "ugh" → `[groan]`, "cough cough" → `[cough]`, "sniff sniff" →
  `[sniff]`. Words that are also ordinary speech ("don't shush me", "I groan") only count as stage directions.
  Narration is left alone. Chunk only redoes paragraphs whose script changed, so use Start chunk over to apply this to
  chunks made before it; the chunks it changes then show as outdated.
- **Retries:** up to 3 takes per chunk; the first continues from the previous chunk, the others start from the
  reference clip with new seeds. The best take is kept: one that passes both checks, else the fewest wrong words, then
  a believable length. A kept take that still says a word wrong shows as "broken" in the Chunks tab, with what was
  said ("said noticed → knotted"), and the details table lists what was heard for every take. With retries off on the
  Chunks tab, each chunk gets one take, kept and flagged broken if it fails a check.
- **Pronunciations:** the Chunks tab's Pronunciations box holds `word = respelling` lines (`pronunciations.json` in the
  story folder) for words Turbo says wrong every time, usually names. Only the text sent to TTS is respelled, whole
  words in any case; the script and the word check keep the real word. Respellings are part of the chunk key, so
  the chunks that use them show as outdated.
- **Chunk endings:** chunks never end on a comma, because Turbo then never stops talking until its 40 s limit.
- **Rolling continuity:** a chunk only starts from the previous chunk's tail when that tail is at least 3 s. A shorter
  clip conditions badly and the damage spreads to the following chunks.

## Audio engine

Chatterbox Turbo (`ChatterboxTurbo` in `schema.py`) is the only engine.

What Turbo's `generate()` accepts:

| Param | Turbo default | Ours | Where it's set |
|---|---|---|---|
| `temperature` | 0.8 | 0.6 | Settings, or a speaker's card |
| `top_p` | 0.95 | 0.9 | Settings, or a speaker's card |
| `top_k` | 1000 | 500 | Settings, or a speaker's card |
| `repetition_penalty` | 1.2 | 1.2 | Settings, or a speaker's card |

Turbo also takes `cfg_weight`, `exaggeration` and `min_p` in its signature, but it logs a warning and ignores them, so
none of them is offered. The original (non-Turbo) Chatterbox model does use CFG and exaggeration, so they come back
only if we switch to that model.

### Deferred: one strategy per engine

Not built, because no model switch is planned. If one happens, make the audio engine a Strategy that owns:

- **Text plan:** normalizer, the most characters per call, and pauses. Today this is `ENGINE_TEXT_PLANS`.
- **Speaker knobs:** what a cast card can set for a speaker. That's the Turbo params above, plus CFG and exaggeration
  for the original model. Store them in `cast.json` tagged with their engine, so knobs saved for another engine are
  ignored and the card says so.
- **Chunk request:** the text and params sent for one chunk, built from the story settings, the speaker's knobs and the
  delivery (the original model could map delivery to exaggeration). Render, preview and the chunk key would all use it
  instead of passing `Sampling` around.
- **Chunk boundaries:** a chunk splits when speaker or delivery changes. Per-speaker knobs line up with that today. An
  engine whose params vary more finely could instead merge consecutive spans while they'd send the same clip and params,
  and split when they differ. The chunk pass would then depend on the cast, so cast edits could outdate chunks.

## Known limits

- **Model quality:** the 9B model sometimes removes quotes from dialogue, even on the retry. Those paragraphs are
  flagged for `review`.
- **What the checks catch:** dropped numbers, large length changes and quote problems. They don't catch subtle changes
  of meaning, so skim `cleaned.txt`.
- **Rolling continuity:** a chunk that's reused keeps its audio even if the chunk before it was re-rendered.
- **Merging after attribution:** merging characters after `attribute` has run needs `attribute --fresh`.
- **Capitals:** words in capitals that the model leaves in place (e.g. "I AM") may be spelled out by TTS.
