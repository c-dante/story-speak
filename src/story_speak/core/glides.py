from story_speak.core.schema import NO_EFFECT, VoiceChange


# Old "until their next change" glides as a glide start on their line and an end on the speaker's last line before that
# next change, at the old strength. One that reaches a single line of theirs glides over it; one that reaches none, or
# whose line is gone, happens at once. lines are the script's (paragraph, span id, speaker, kind) in story order.
def ended_glides(changes: list[VoiceChange], lines: list[tuple[int, str, str, str]]) -> list[VoiceChange]:
    position = {span_id: i for i, (_, span_id, _, _) in enumerate(lines)}
    upgraded = []
    for change in changes:
        if change.glide != "next":
            upgraded.append(change)
            continue
        if change.span_id not in position:
            upgraded.append(change.model_copy(update={"glide": ""}))
            continue
        start = position[change.span_id]
        later = [position[c.span_id] for c in changes
                 if c.speaker == change.speaker and c.span_id in position and position[c.span_id] > start]
        stop = min(later, default=len(lines))
        reach = [(paragraph, span_id) for i, (paragraph, span_id, speaker, kind) in enumerate(lines)
                 if start <= i < stop and speaker == change.speaker and kind == "dialogue"]
        if len(reach) < 2:
            upgraded.append(change.model_copy(update={"glide": "line" if reach else ""}))
            continue
        paragraph, last = reach[-1]
        upgraded += [change.model_copy(update={"glide": "start", "effect": NO_EFFECT, "strength": 0}),
                     change.model_copy(update={"paragraph": paragraph, "span_id": last, "glide": ""})]
    return upgraded
