from story_speak.audio.effects import effect_named, heard_effect, load_library, strength_problem
from story_speak.core.schema import CAST, GLIDES, NARRATOR, NO_EFFECT, Chunk, EffectLibrary, Glide, HeardEffect, VoiceChange
from story_speak.core.store import Story


# The effect each line is heard through: for its speaker, the latest of their changes at or before the line in story
# order (order lists every line's span id), held until their next change. None where no effect is in force, its strength
# is 0, or its effect is gone from the library. Before their first change a speaker is at their base effect (bases),
# which a change replaces rather than adds to. Narration is never affected: a narrator's change is for the lines they
# say aloud. Changes on lines no longer in the script count for nothing.
#
# A gliding change moves from the change before it across its reach: their first line from the change on ("line"), or
# every line of theirs it's in force for ("next"), each line taking its share of the glide by weight (its text's
# length; a line split across chunks shares it). See glide_ends for where it glides from.
def projected_effects(order: list[str], lines: list[tuple[str, str, str]], changes: list[VoiceChange],
                      library: EffectLibrary, bases: dict[str, VoiceChange] | None = None,
                      weights: list[float] | None = None) -> list[HeardEffect | None]:
    position = {span_id: i for i, span_id in enumerate(order)}
    timeline: dict[str, list[VoiceChange]] = {}
    for change in sorted((c for c in changes if c.span_id in position), key=lambda c: position[c.span_id]):
        timeline.setdefault(change.speaker, []).append(change)
    in_force: list[tuple[VoiceChange, VoiceChange] | None] = []
    for span_id, speaker, kind in lines:
        if kind != "dialogue":
            in_force.append(None)
            continue
        at = position.get(span_id)
        history = [(bases or {}).get(speaker) or base_change(speaker, NO_EFFECT, 0),
                   *(c for c in timeline.get(speaker, []) if at is not None and position[c.span_id] <= at)]
        in_force.append((history[-2] if len(history) > 1 else history[-1], history[-1]))
    weights = weights or [1.0] * len(lines)
    first_line: dict[tuple[str, str], str] = {}
    for pair, (span_id, _, _) in zip(in_force, lines):
        if pair is not None:
            first_line.setdefault(change_key(pair[1]), span_id)
    reach = [pair is not None and (pair[1].glide == "next" or (pair[1].glide == "line" and first_line[change_key(pair[1])] == line[0]))
             for pair, line in zip(in_force, lines)]
    totals: dict[tuple[str, str], float] = {}
    for pair, glides, weight in zip(in_force, reach, weights):
        if glides:
            totals[change_key(pair[1])] = totals.get(change_key(pair[1]), 0) + weight
    done: dict[tuple[str, str], float] = {}
    projected = []
    for pair, glides, weight in zip(in_force, reach, weights):
        if pair is None:
            projected.append(None)
            continue
        before, change = pair
        if not glides:
            projected.append(heard_effect(library, change.effect, change.strength))
            continue
        key = change_key(change)
        so_far = done.get(key, 0)
        done[key] = so_far + weight
        effect, start, end = glide_ends(before, change)
        projected.append(glided(library, effect, along(start, end, so_far / totals[key]),
                                along(start, end, (so_far + weight) / totals[key])))
    return projected


def change_key(change: VoiceChange) -> tuple[str, str]:
    return change.speaker, change.span_id


def along(start: float, end: float, share: float) -> float:
    return start + (end - start) * share


# The effect a change glides on and the strengths it goes between: from the strength before it on the same effect, down
# to nothing on the effect before it when it goes back to the voice as rendered, or up from nothing on a new effect
# (the one before stops where the glide starts).
def glide_ends(before: VoiceChange, change: VoiceChange) -> tuple[str, float, float]:
    if change.effect == before.effect:
        return change.effect, before.strength, change.strength
    if change.effect == NO_EFFECT:
        return before.effect, before.strength, 0
    return change.effect, 0, change.strength


# An effect heard gliding from start to end; None when it's gone from the library or both ends are 0.
def glided(library: EffectLibrary, name: str, start: float, end: float) -> HeardEffect | None:
    held = heard_effect(library, name, start or end)
    if held is None:
        return None
    return held.model_copy(update={"strength": start, "strength_end": end if end != start else None})


# A speaker's effect before their first change, as a change in force from before the first line.
def base_change(speaker: str, effect: str, strength: float) -> VoiceChange:
    return VoiceChange(paragraph=-1, span_id="", speaker=speaker, effect=effect, strength=strength)


# Each speaker's base effect; a story with no cast has none.
def base_changes(story: Story) -> dict[str, VoiceChange]:
    if not story.has(CAST):
        return {}
    cast = story.cast()
    return {NARRATOR: base_change(NARRATOR, cast.narrator.base_effect, cast.narrator.base_strength),
            **{c.name: base_change(c.name, c.base_effect, c.base_strength) for c in cast.characters}}


# Every script line's span id in story order.
def script_order(story: Story) -> list[str]:
    return [span.id for row in story.attributed() for span in row.spans]


# The effect each chunk is heard through, from the effect in force for its speaker at its first line.
def chunk_effects(story: Story, chunks: list[Chunk], library: EffectLibrary | None = None) -> list[HeardEffect | None]:
    lines = [(chunk.parts[0].span_id, chunk.speaker, chunk.kind) for chunk in chunks]
    return projected_effects(script_order(story), lines, story.voice_changes(), library or load_library(), base_changes(story),
                             [max(1, len(chunk.text)) for chunk in chunks])


# The effect each script line's speaker is heard through on that line, by span id; lines heard as rendered are left out.
def line_effects(story: Story, library: EffectLibrary | None = None) -> dict[str, HeardEffect]:
    spans = [span for row in story.attributed() for span in row.spans]
    projected = projected_effects([s.id for s in spans], [(s.id, s.speaker, s.kind) for s in spans], story.voice_changes(),
                                  library or load_library(), base_changes(story), [max(1, len(s.text)) for s in spans])
    return {span.id: effect for span, effect in zip(spans, projected) if effect}


# The problem with hearing a speaker through effect at strength, or "" when it's usable; no effect is always usable.
def change_problem(library: EffectLibrary, effect: str, strength: float) -> str:
    if effect == NO_EFFECT:
        return ""
    found = effect_named(library, effect)
    if found is None:
        return f"No effect called {effect}. Pick one from the list, or make it on the Effects page."
    return strength_problem(found, strength)


# Sets speaker's effect from the script line span_id on, replacing a change they already had on that line. No effect
# goes back to the voice as rendered; glide is how it arrives (see Glide).
def set_voice_change(story: Story, span_id: str, speaker: str, effect: str, strength: float, speakers: list[str],
                     library: EffectLibrary | None = None, glide: Glide = "") -> VoiceChange:
    if speaker not in speakers:
        raise ValueError(f"{speaker} isn't in the cast. Pick one of: {', '.join(speakers)}.")
    if glide not in GLIDES:
        raise ValueError(f"There's no glide called {glide}. Pick one from the list: {', '.join(GLIDES.values())}.")
    problem = change_problem(library or load_library(), effect, strength)
    if problem:
        raise ValueError(problem)
    paragraph = next((row.paragraph for row in story.attributed() if any(s.id == span_id for s in row.spans)), None)
    if paragraph is None:
        raise ValueError(f"No line {span_id} in the script. Refresh the Script tab and pick the line again.")
    change = VoiceChange(paragraph=paragraph, span_id=span_id, speaker=speaker, effect=effect,
                         strength=strength if effect else 0, glide=glide)
    others = [c for c in story.voice_changes() if (c.span_id, c.speaker) != (span_id, speaker)]
    story.write_voice_changes([*others, change])
    return change


# Removes speaker's change on the line span_id; False when they had none there.
def remove_voice_change(story: Story, span_id: str, speaker: str) -> bool:
    changes = story.voice_changes()
    kept = [c for c in changes if (c.span_id, c.speaker) != (span_id, speaker)]
    story.write_voice_changes(kept)
    return len(kept) < len(changes)
