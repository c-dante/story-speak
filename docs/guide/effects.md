# Voice effects

A voice effect is a named chain of audio transforms a speaker's lines go through after rendering: a telephone line, a
voice from the next room, a ghost. Stories use them two ways: a speaker's **base effect** on the Cast tab, and a **voice
change** with ♪ on any Script line (see [the viewer](viewer.md)). Effects never render anything again; they're applied
to each chunk's heard copy, so trying, changing or removing one plays at once.

## Strength

Every use of an effect sets a strength on a slider. 0 is no effect, 1 the effect as built, and values between scale it:
each scaled setting moves from its neutral value (no change) toward the value in the chain, on a log scale for
frequencies. Settings like a shelf's corner frequency or an echo's delay aren't scaled; strength leaves them as written.

- **Past 1:** an effect's **max strength** (1 to 3, set on the Effects page) lets a story push it further for an
  exaggerated use. Past 1, every scaled setting carries on beyond its value in the chain, and stops at its transform's
  range (a low-pass can't go below 200 Hz, a pitch past an octave). The slider runs from 0 to the max.
- **Both ways:** a **±** effect also runs below 0, down to minus its max, every scaled setting moved the other way:
  `size` at 1 is a giant, at -1 a tiny voice.

## Glides

A voice change set to glide (see [the viewer](viewer.md)) makes each of its chunks a ramp from one strength to another,
rendered in one pass, with no copy per step. Settings a filter can change while it runs (pitch, pitch with formants, tempo,
bass, treble, low-pass, high-pass, volume) move smoothly, updated every 40 ms. The rest (echo, room, chorus, tremolo,
vibrato, overdrive, robotize) run at the glide's stronger end and are blended in with the dry voice by how far along it
is, which is close to scaling them, but not identical. A glide follows the take's own timing, so a tempo glide
stretches the audio but stays in step with the words.

## The built-in effects

| Effect | For |
|---|---|
| `pitch` ± | higher or lower, the voice itself unchanged (formants kept): up to an octave either way |
| `size` ± | bigger (down with the formants, slower, booming, in a room) or smaller (up, quicker, thin) |
| `aged` | older and frailer: lower, slower, with a tremble |
| `telephone` | a telephone, radio or intercom |
| `distant` | calling from far off, or from another room |
| `muffled` | through a door or a wall |
| `hall` | a cavern, a cathedral or a great hall |
| `inner` | thoughts, memories, telepathy |
| `ghostly` | a ghost or a spirit |
| `monstrous` | a monster, a demon or a beast |
| `robotic` | a machine or an android |

## The Effects page

`/effects` lists every effect and opens an editor on one. The library is shared by every story and kept in
`effects.json` beside the settings (`STORY_EFFECTS` overrides the location); until something is saved, it's the built-in
effects.

- **Steps:** an effect is its steps in order. Add a transform, set its values, move it up or down, change it to another
  transform (it starts from that one's defaults) or remove it. Hovering a setting says whether strength scales it and
  its range. Editing changes nothing until you Save.
- **Transforms:** pitch (formants kept), pitch with formants, tempo, bass and treble shelves, low-pass, high-pass, echo,
  room, chorus, tremolo, vibrato, overdrive, robotize and volume. Every chain ends in a limiter, so boosts and echoes
  can't clip.
- **Preview:** plays a clip through the draft as it stands, at a strength you pick, saved or not: a short public-domain
  LibriVox narration that ships with story-speak (so the page works before you add any voice; source in
  `web/static/samples/README.md`), or any clip in the voice library. Once it's playing, dragging the strength slider or
  changing a step's setting re-hears it from where it was, a moment after you stop (each change is rendered again, so
  there's a short skip rather than a smooth sweep). On the Cast tab, a preview's effect and strength do the same when
  you let go of the slider. Tick **glide to** to hear the clip ramp from the strength to a second one across its
  length, as a gliding voice change does over a line.
- **Save:** saving an effect changes how it sounds in every story that uses it, the next time each chunk plays. An
  effect a story uses can't be renamed (its changes would point nowhere); Duplicate makes a copy to rename instead.
- **Revert:** shows once you've changed the effect, and drops the changes back to it as last saved.
- **Delete:** asks first, and is refused while any story or branch uses the effect, naming where, so its changes can
  move to another first.
