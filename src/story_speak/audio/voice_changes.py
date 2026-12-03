from dataclasses import dataclass

from story_speak.audio.effects import effect_named, heard_effect, load_library, strength_problem
from story_speak.core.schema import (
    CAST, GLIDES, NARRATOR, NO_EFFECT, Chunk, EffectLibrary, Glide, HeardEffect, LineOverlay, VoiceChange,
)
from story_speak.core.store import Story


# The effect each line is heard through: for its speaker, the latest of their changes at or before the line in story
# order (order lists every line's span id), held until their next change. None where no effect is in force, its strength
# is 0, or its effect is gone from the library. Before their first change a speaker is at their base effect (bases),
# which a change replaces rather than adds to. Narration is never affected: a narrator's change is for the lines they
# say aloud. Changes on lines no longer in the script count for nothing.
#
# A gliding change moves from the change before it across its reach: their first line from the change on ("line"), or
# every line of theirs from a glide start through the first one at or after the change that ends it, each line taking
# its share of the glide by weight (its text's length; a line split across chunks shares it), so the glide reaches the
# end's strength as that line finishes. A start with no change after it holds the strength before it. See glide_ends
# for where a glide goes from.
def projected_effects(order: list[str], lines: list[tuple[str, str, str]], changes: list[VoiceChange],
                      library: EffectLibrary, bases: dict[str, VoiceChange] | None = None,
                      weights: list[float] | None = None) -> list[HeardEffect | None]:
    in_force = lines_in_force(order, lines, changes, bases)
    weights = weights or [1.0] * len(lines)
    first_line: dict[tuple[str, str], str] = {}
    for force, (span_id, _, _) in zip(in_force, lines):
        if force is not None and force.target is not None and (force.start is None or force.ends):
            first_line.setdefault(change_key(force.target), span_id)
    keys = [force.glide_key(first_line, line[0]) if force else None for force, line in zip(in_force, lines)]
    totals: dict[tuple[str, str], float] = {}
    for key, weight in zip(keys, weights):
        if key:
            totals[key] = totals.get(key, 0) + weight
    done: dict[tuple[str, str], float] = {}
    projected = []
    for force, key, weight in zip(in_force, keys, weights):
        target = force.target if force else None
        if force is None:
            projected.append(None)
        elif key is None or target is None:
            projected.append(heard_effect(library, force.held.effect, force.held.strength))
        else:
            so_far = done.get(key, 0)
            done[key] = so_far + weight
            effect, start, end = glide_ends(force.before, target)
            projected.append(glided(library, effect, along(start, end, so_far / totals[key]),
                                    along(start, end, (so_far + weight) / totals[key])))
    return projected


# What decides how one spoken line is heard: the settled change before (where a glide goes from), the change in force or
# the one a glide start is heading for (None while nothing ends it), that glide start, and whether the line is at or
# after the change that ends it (ends), where only the first such line still glides.
@dataclass(frozen=True)
class InForce:
    before: VoiceChange
    target: VoiceChange | None
    start: VoiceChange | None
    ends: bool = False

    @property
    def held(self) -> VoiceChange:
        return self.target if self.target is not None and (self.start is None or self.ends) else self.before

    def glide_key(self, first_line: dict[tuple[str, str], str], span_id: str) -> tuple[str, str] | None:
        if self.target is None:
            return None
        if self.start is not None:
            return change_key(self.start) if not self.ends or first_line[change_key(self.target)] == span_id else None
        if self.target.glide == "line" and first_line[change_key(self.target)] == span_id:
            return change_key(self.target)
        return None


# Each line's InForce for its speaker; None for narration. Changes on lines no longer in order count for nothing.
def lines_in_force(order: list[str], lines: list[tuple[str, str, str]], changes: list[VoiceChange],
                   bases: dict[str, VoiceChange] | None = None) -> list[InForce | None]:
    position = {span_id: i for i, span_id in enumerate(order)}
    timeline: dict[str, list[VoiceChange]] = {}
    for change in sorted((c for c in changes if c.span_id in position), key=lambda c: position[c.span_id]):
        timeline.setdefault(change.speaker, []).append(change)
    found: list[InForce | None] = []
    for span_id, speaker, kind in lines:
        if kind != "dialogue":
            found.append(None)
            continue
        at = position.get(span_id)
        theirs = timeline.get(speaker, [])
        history = [c for c in theirs if at is not None and position[c.span_id] <= at]
        settled = [(bases or {}).get(speaker) or base_change(speaker, NO_EFFECT, 0), *(c for c in history if c.glide != "start")]
        latest = history[-1] if history else None
        if latest is not None and latest.glide == "start":
            end = next((c for c in theirs if position[c.span_id] > position[latest.span_id] and c.glide != "start"), None)
            found.append(InForce(settled[-1], end, latest))
        elif len(history) > 1 and history[-2].glide == "start":
            found.append(InForce(settled[-2], settled[-1], history[-2], ends=True))
        else:
            found.append(InForce(settled[-2] if len(settled) > 1 else settled[-1], settled[-1], None))
    return found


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


# The spoken lines after a glide start that a change could end it on, by span id: the start and the change it glides
# from (what an end there offers first); and the starts nothing ends yet, as (speaker, span id).
def glide_marks(story: Story) -> tuple[dict[str, InForce], set[tuple[str, str]]]:
    spans = [span for row in story.attributed() for span in row.spans]
    in_force = lines_in_force([s.id for s in spans], [(s.id, s.speaker, s.kind) for s in spans], story.voice_changes(),
                              base_changes(story))
    gliding = {span.id: force for span, force in zip(spans, in_force)
               if force is not None and force.start is not None and not force.ends and force.start.span_id != span.id}
    starts = {change_key(c) for c in story.voice_changes() if c.glide == "start"}
    ended = {change_key(force.start) for force in in_force if force is not None and force.start is not None and force.target is not None}
    return gliding, starts - ended


# Each spoken line's overlay as heard, by span id; overlays on narration, on lines gone from the script, or whose effect
# is gone from the library are left out.
def line_overlays(story: Story, library: EffectLibrary | None = None) -> dict[str, HeardEffect]:
    library = library or load_library()
    spoken = {span.id for row in story.attributed() for span in row.spans if span.kind == "dialogue"}
    heard = {o.span_id: heard_effect(library, o.effect, o.strength) for o in story.line_overlays() if o.span_id in spoken}
    return {span_id: effect for span_id, effect in heard.items() if effect}


# The overlay each chunk is heard with: the first one on a line it speaks.
def chunk_overlays(story: Story, chunks: list[Chunk], library: EffectLibrary | None = None) -> list[HeardEffect | None]:
    overlays = line_overlays(story, library)
    return [next((overlays[p.span_id] for p in chunk.parts if p.span_id in overlays), None) for chunk in chunks]


# Lays effect at strength over the spoken line span_id alone, replacing any overlay it had.
def set_line_overlay(story: Story, span_id: str, effect: str, strength: float, library: EffectLibrary | None = None) -> LineOverlay:
    if not effect:
        raise ValueError("Pick an effect to lay over the line, or remove its overlay with ×.")
    problem = change_problem(library or load_library(), effect, strength)
    if problem:
        raise ValueError(problem)
    row = next((row for row in story.attributed() if any(s.id == span_id for s in row.spans)), None)
    if row is None:
        raise ValueError(f"No line {span_id} in the script. Refresh the Script tab and pick the line again.")
    if next(s for s in row.spans if s.id == span_id).kind != "dialogue":
        raise ValueError("Overlays go on spoken lines; narration is always heard as rendered.")
    overlay = LineOverlay(paragraph=row.paragraph, span_id=span_id, effect=effect, strength=strength)
    story.write_line_overlays([*(o for o in story.line_overlays() if o.span_id != span_id), overlay])
    return overlay


def remove_line_overlay(story: Story, span_id: str):
    story.write_line_overlays([o for o in story.line_overlays() if o.span_id != span_id])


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
    if glide == "start":
        effect, strength = NO_EFFECT, 0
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


# Moves a renamed speaker's voice changes to their new name.
def rename_voice_changes(story: Story, old: str, new: str):
    changes = story.voice_changes()
    if any(c.speaker == old for c in changes):
        story.write_voice_changes([c.model_copy(update={"speaker": new}) if c.speaker == old else c for c in changes])
