import hashlib
import time
from pathlib import Path
from typing import Literal, cast

import soundfile as sf
from story_speak.runtime.jobs import JobRunner
from story_speak.lab.audio import (
    JOIN_PAUSE_SECONDS, MIN_REFERENCE_SECONDS, cues, equalize, join, read, save_clip, scores, suggest_eq, tone,
)
from story_speak.core.schema import (
    DELIVERIES, EQ_PRESETS, HISS_RANGE_DB, LAB_BUNDLES, LAB_COMPARE, LAB_PREVIEWS, LAB_REPLACED, LAB_SOURCES, Delivery, DeliveryClip,
    DeliveryPreview, DeliverySettings, Eq, TURBO_SAMPLING, Membership, Segment,
)
from pydantic import ValidationError
from story_speak.core.store import VoiceLab
from story_speak.audio.voices import DEFAULT_CLIP, delivery_clip, library_voices

SEGMENT_SORTS = {"time": "in order", "score": "stands out most", "loud": "loudest", "quiet": "quietest", "swing": "most dynamic", "pitch": "widest pitch range"}
MIN_SEGMENT_SECONDS = 1.0
DELIVERY_COLORS = {"neutral": "#64748b", "amused": "#d97706", "excited": "#ea580c", "curious": "#0891b2",
                   "tender": "#db2777", "angry": "#dc2626", "flirty": "#c026d3", "commanding": "#4f46e5"}
assert set(DELIVERY_COLORS) == set(DELIVERIES), "Give every delivery in schema.DELIVERIES a colour in DELIVERY_COLORS."
PREVIEW_LINES = {
    "neutral": "The train leaves at half past eight, so we should get going soon. I packed some sandwiches for the trip, "
               "and there's water in the blue bag.",
    "amused": "Oh, you actually wore the hat? I told you it was a joke! No, no, keep it on. Honestly, it suits you.",
    "excited": "We got it! They said yes, the whole thing, every single part of it! I can't believe this is really "
               "happening. Come on, we have to tell everyone!",
    "curious": "Wait, where did this key come from? It wasn't here this morning. Do you think it opens the old shed "
               "out back?",
    "tender": "Hey, it's all right. You don't have to be brave tonight. I'm right here, and I'm not going anywhere.",
    "angry": "You read my letters? All of them? After everything I trusted you with, you went through my things like "
             "a stranger. Get out.",
    "flirty": "Well, look who finally found me. I was starting to think you'd never ask me to dance. Lucky for you, "
              "my card's still empty.",
    "commanding": "Everyone, listen to me. Stay together and keep your heads down. Nobody moves until I give the "
                  "signal. Is that clear?",
}
assert set(PREVIEW_LINES) == set(DELIVERIES), "Give every delivery in schema.DELIVERIES a test line in PREVIEW_LINES."
SegmentState = Literal["unreviewed", "listened", "rejected", "delivery", "kept"]


# Voices in the library: folders with a default.wav, plus ones started in the lab that don't have one yet.
def lab_voices(library: Path) -> list[str]:
    folders = [p for p in library.iterdir() if p.is_dir()] if library.is_dir() else []
    started = {p.name for p in folders if VoiceLab(p).has(LAB_SOURCES)}
    return sorted(set(library_voices(library)) | started)


def clip_file(delivery: str) -> str:
    return f"{DEFAULT_CLIP if delivery == 'neutral' else delivery}.wav"


def clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def as_delivery(text: str) -> Delivery | None:
    return cast(Delivery, text) if text in DELIVERIES else None


# Each delivery: whether the voice has its clip, how many segments are filed under it, how long its enabled segments
# join to, and whether that's long enough to be a reference.
def coverage(lab: VoiceLab) -> list[dict]:
    segments = lab.all_segments()
    disabled = set(lab.profile().disabled)
    rows = []
    for d in DELIVERIES:
        seconds = joined_seconds(lab, d)
        rows.append({"delivery": d, "file": lab.path(clip_file(d)).is_file(), "segments": sum(bool(s.membership(d)) for s in segments),
                     "seconds": round(seconds, 1), "enough": seconds >= MIN_REFERENCE_SECONDS, "disabled": d in disabled})
    return rows


# How long a delivery's enabled segments join to, with its trim; 0 when none are enabled.
def joined_seconds(lab: VoiceLab, delivery: str) -> float:
    return sf.info(render_bundle(lab, delivery)).duration if bundle_parts(lab, delivery) else 0.0


# Where a source is: decoding and analysis happen in a job, so a missing file means it's queued, running or failed.
def source_rows(lab: VoiceLab, runner: JobRunner) -> list[dict]:
    busy = any(j.scope == "voice" and j.subject == lab.name and j.status in ("queued", "running") for j in runner.jobs)
    rows = []
    for source in lab.sources():
        if lab.analysed(source.id):
            state = "ready"
        elif busy:
            state = "analysing" if lab.audio(source.id).exists() else "decoding"
        else:
            state = "stopped"
        rows.append({"source": source, "state": state, "segments": len(lab.segments(source.id)) if state == "ready" else 0})
    return rows


# Saves a segment's new range, or a new created segment when segment_id is empty. Its cues (and transcript, if it has
# one) go stale until Refresh (or Transcribe) re-measures them.
def save_segment(lab: VoiceLab, source_id: str, segment_id: str, start: float, end: float) -> Segment:
    lab.source(source_id)
    length = sf.info(lab.audio(source_id)).duration
    start, end = round(max(0.0, start), 2), round(min(length, end), 2)
    if end - start < MIN_SEGMENT_SECONDS:
        raise ValueError(f"A segment needs at least {MIN_SEGMENT_SECONDS:.0f} s; drag it wider.")
    if not segment_id:
        segment = Segment(id=lab.next_segment_id(source_id), source=source_id, start=start, end=end, origin="created", stale=True)
        lab.write_segments(source_id, [*lab.segments(source_id), segment])
        return segment
    old = lab.segment(segment_id)
    return lab.update_segment(old.model_copy(update={
        "start": start, "end": end, "adjusted": old.adjusted or old.origin == "suggested", "stale": True,
        "transcript_stale": bool(old.transcript),
    }))


# Re-measures a segment's cues on its current range, then re-scores its source, since scores compare its segments.
def refresh_segment(lab: VoiceLab, segment_id: str) -> Segment:
    segment = lab.segment(segment_id)
    wav, sample_rate = read(lab.audio(segment.source), segment.start, segment.end)
    measured = cues(wav, sample_rate)
    if segment.transcript and not segment.transcript_stale:
        measured.words_per_second = round(len(segment.transcript.split()) / measured.seconds, 1)
    lab.update_segment(segment.model_copy(update={"cues": measured, "stale": False}))
    rescore(lab, segment.source)
    return lab.segment(segment_id)


def rescore(lab: VoiceLab, source_id: str):
    segments = lab.segments(source_id)
    measured = [(s.id, s.cues) for s in segments if s.cues]
    new = dict(zip([i for i, _ in measured], scores([c for _, c in measured]))) if measured else {}
    lab.write_segments(source_id, [s.model_copy(update={"score": new.get(s.id, 0.0)}) for s in segments])


def delete_segment(lab: VoiceLab, segment_id: str):
    segment = lab.segment(segment_id)
    lab.write_segments(segment.source, [s for s in lab.segments(segment.source) if s.id != segment_id])


# Segments filed under a delivery whose transcript is missing or stale, skipping any a job is already transcribing.
def untranscribed(lab: VoiceLab, busy: set[tuple[str, str]]) -> list[str]:
    return [s.id for s in lab.all_segments()
            if s.deliveries and (not s.transcript or s.transcript_stale) and ("transcribe", s.id) not in busy]


# Deliveries long enough to be a reference with no preview of the prompt they're configured with now, skipping disabled
# ones and any a job is already speaking.
def unspoken(lab: VoiceLab, busy: set[tuple[str, str]]) -> list[str]:
    disabled = set(lab.profile().disabled)
    return [d for d in DELIVERIES if d not in disabled and ("speak", d) not in busy and joined_seconds(lab, d) >= MIN_REFERENCE_SECONDS
            and not any(row["current"] for row in preview_rows(lab, d))]


# Played through while selected: an unreviewed segment becomes listened; anything further along stays as it is.
def mark_listened(lab: VoiceLab, segment_id: str) -> Segment:
    segment = lab.segment(segment_id)
    if segment.review != "unreviewed":
        return segment
    return lab.update_segment(segment.model_copy(update={"review": "listened"}))


# Rejects a segment (heard and left out, greyed on the waveform, and out of every delivery) or restores it for review.
def reject_segment(lab: VoiceLab, segment_id: str, rejected: bool) -> Segment:
    segment = lab.segment(segment_id)
    update = {"review": "rejected", "deliveries": []} if rejected else {"review": "unreviewed"}
    return lab.update_segment(segment.model_copy(update=update))


def chosen_delivery(delivery: str) -> Delivery:
    chosen = as_delivery(delivery)
    if not chosen:
        raise ValueError(f"No delivery “{delivery}”. Use one of {', '.join(DELIVERIES)}.")
    return chosen


# A delivery's segments in its order, each with its membership there.
def members(segments: list[Segment], delivery: str) -> list[tuple[Segment, Membership]]:
    found = [(s, m) for s in segments if (m := s.membership(delivery))]
    return sorted(found, key=lambda pair: pair[1].order)


# Adds a segment to a delivery, at the end of its order; a segment already there stays where it is.
def assign_segment(lab: VoiceLab, segment_id: str, delivery: str, enabled: bool = True) -> Segment:
    segment = lab.segment(segment_id)
    if segment.review == "rejected":
        raise ValueError(f"{segment.label} is rejected; restore it to add it to a delivery.")
    chosen = chosen_delivery(delivery)
    if segment.membership(chosen):
        return segment
    order = max((m.order for _, m in members(lab.all_segments(), chosen)), default=-1) + 1
    return lab.update_segment(segment.with_membership(chosen, {"order": order, "enabled": enabled}))


# Takes a segment out of one delivery; out of all of them, it's back in the review list.
def remove_segment(lab: VoiceLab, segment_id: str, delivery: str) -> Segment:
    return lab.update_segment(lab.segment(segment_id).with_membership(chosen_delivery(delivery), None))


# Saves a segment's row in one delivery's card: its name, whether it's enabled there, the other deliveries it's in
# (others; None leaves them as they are), and a move to another delivery (moved_to).
def change_segment(lab: VoiceLab, segment_id: str, delivery: str, name: str, enabled: bool, moved_to: str = "",
                   others: list[str] | None = None) -> Segment:
    segment = lab.segment(segment_id).model_copy(update={"name": " ".join(name.split())})
    segment = lab.update_segment(segment.with_membership(chosen_delivery(delivery), {"enabled": enabled}))
    if others is not None:
        wanted = {chosen_delivery(other) for other in others if other} - {delivery}
        current = {m.delivery for m in segment.deliveries} - {delivery}
        for added in sorted(wanted - current):
            assign_segment(lab, segment_id, added)
        for dropped in current - wanted:
            remove_segment(lab, segment_id, dropped)
        segment = lab.segment(segment_id)
    if moved_to and moved_to != delivery:
        assign_segment(lab, segment_id, moved_to, enabled)
        segment = remove_segment(lab, segment_id, delivery)
    return segment


# Moves a segment one place earlier (-1) or later (+1) in one delivery's order.
def move_segment(lab: VoiceLab, segment_id: str, delivery: str, step: int):
    siblings = members(lab.all_segments(), chosen_delivery(delivery))
    at = next(i for i, (s, _) in enumerate(siblings) if s.id == segment_id)
    if not 0 <= at + step < len(siblings):
        return
    (segment, mine), (other, theirs) = siblings[at], siblings[at + step]
    lab.update_segment(segment.with_membership(delivery, {"order": theirs.order}))
    lab.update_segment(lab.segment(other.id).with_membership(delivery, {"order": mine.order}))


# Each segment's state for the tables and the waveform's colours: rejected, unreviewed, listened, in a delivery, or kept
# (part of a delivery's saved clip).
def segment_state(segment: Segment, saved: dict[str, DeliveryClip]) -> SegmentState:
    if segment.review == "rejected":
        return "rejected"
    if segment.deliveries:
        kept = any((record := saved.get(m.delivery)) and segment.id in record.parts for m in segment.deliveries)
        return "kept" if kept else "delivery"
    return segment.review


# For each segment, the other segments of its source whose range crosses its own.
def overlaps(segments: list[Segment]) -> dict[str, list[str]]:
    return {s.id: [o.id for o in segments if o.id != s.id and o.source == s.source and o.start < s.end and s.start < o.end]
            for s in segments}


# A source's segments in the chosen order, each with its state and the segments it overlaps.
def segment_rows(lab: VoiceLab, source_id: str, sort: str) -> list[dict]:
    segments = lab.segments(source_id)
    saved = lab.delivery_clips()
    crossing = overlaps(segments)
    measured = lambda pick: lambda s: pick(s.cues) if s.cues else float("inf")
    keys = {
        "time": lambda s: s.start, "score": lambda s: -s.score,
        "loud": measured(lambda c: -c.loudness_db),
        "quiet": measured(lambda c: c.loudness_db), "swing": measured(lambda c: -c.loudness_swing_db),
        "pitch": measured(lambda c: -(c.pitch_range_semitones or 0)),
    }
    return [{"s": s, "state": (state := segment_state(s, saved)), "overlaps": crossing[s.id], "filters": filter_keys(s, state)}
            for s in sorted(segments, key=keys.get(sort, keys["time"]))]


# The filter chips a segment's row answers to, space-separated: its review state, or each delivery it's in.
def filter_keys(segment: Segment, state: SegmentState) -> str:
    if state in ("delivery", "kept"):
        return " ".join(f"delivery:{m.delivery}" for m in segment.deliveries)
    return state


# Every segment of a source with its state, for the waveform to colour.
def segment_json(lab: VoiceLab, source_id: str) -> list[dict]:
    saved = lab.delivery_clips()
    return [{**s.model_dump(), "state": segment_state(s, saved)} for s in lab.segments(source_id)]


# A delivery's enabled segments in order: what its bundle is joined from.
def bundle_parts(lab: VoiceLab, delivery: str) -> list[Segment]:
    return [s for s, m in members(lab.all_segments(), delivery) if m.enabled]


# Fingerprints a bundle by its segments and ranges, and by how they're joined (noise floor, pause, trim), so clips saved
# before a change to joining show as changed.
def bundle_key(parts: list[Segment], settings: DeliverySettings, trim: bool | None = None) -> str:
    trim = settings.trim if trim is None else trim
    floor = "off" if settings.hiss_db is None else f"{settings.hiss_db:g}"
    joining = f"floor{floor}|pause{JOIN_PAUSE_SECONDS:g}|" + ("trim|" if trim else "")
    fingerprint = joining + "|".join(f"{s.id}:{s.start}:{s.end}" for s in parts)
    return hashlib.sha1(fingerprint.encode()).hexdigest()[:12]


# Joins a delivery's enabled segments, cut from their sources, into one clip under lab/bundles, reused while the
# composition holds; trim defaults to the delivery's setting.
def render_bundle(lab: VoiceLab, delivery: str, trim: bool | None = None) -> Path:
    parts = bundle_parts(lab, delivery)
    if not parts:
        raise ValueError(f"No segments enabled in {delivery}. Enable some, or add them from the segment list.")
    settings = lab.delivery_settings(delivery)
    trim = settings.trim if trim is None else trim
    bundle = lab.path(LAB_BUNDLES) / f"{delivery}-{bundle_key(parts, settings, trim)}.wav"
    if not bundle.exists():
        join([(lab.audio(s.source), s.start, s.end) for s in parts], bundle, trim, settings.hiss_db)
    return bundle


# The bundle with an EQ applied: what Save writes and Preview in Turbo speaks from. Trim and EQ default to the
# delivery's settings; the trim × EQ comparison passes its own.
def finished_clip(lab: VoiceLab, delivery: str, trim: bool | None = None, eq: Eq | None = None) -> Path:
    bundle = render_bundle(lab, delivery, trim)
    eq = lab.delivery_eq(delivery) if eq is None else eq
    if eq.tag == "none":
        return bundle
    finished = bundle.with_name(f"{bundle.stem}-{eq.tag}.wav")
    if not finished.exists():
        equalize(bundle, finished, eq)
    return finished


# Sets a delivery's EQ: a named preset fills in the bands; "custom" keeps the current bands and opens them for editing;
# band values (without a preset) are hand settings, so the EQ stays custom.
def choose_eq(lab: VoiceLab, delivery: str, preset: str = "", bands: dict | None = None) -> Eq:
    if preset == "custom":
        lab.update_delivery_settings(delivery, custom=True)
        return lab.delivery_eq(delivery)
    if preset:
        if preset not in EQ_PRESETS:
            raise ValueError(f"No EQ preset {preset}. Use one of {', '.join(EQ_PRESETS)} or custom.")
        lab.update_delivery_settings(delivery, eq=EQ_PRESETS[preset], custom=False)
        return EQ_PRESETS[preset]
    try:
        eq = Eq(**(bands or {}))
    except ValidationError as e:
        problems = "; ".join(f"{p['loc'][0]}: {p['msg']}" for p in e.errors())
        raise ValueError(f"Those EQ settings are out of range ({problems}).")
    lab.update_delivery_settings(delivery, eq=eq, custom=True)
    return eq


# Saves a voice's rating (empty clears it) and description, refusing a rating outside 1 to 10.
def save_profile(lab: VoiceLab, rating: str, description: str):
    if rating and not (rating.isdigit() and 1 <= int(rating) <= 10):
        raise ValueError(f"A rating is a whole number from 1 to 10, not {rating}.")
    update = {"rating": int(rating) if rating else None, "description": " ".join(description.split())}
    lab.save_profile(lab.profile().model_copy(update=update))


# Disables a delivery for rendering (no good clip could be made) or enables it again. Neutral is the voice's default,
# what everything else falls back to, so it can't be disabled.
def set_delivery_disabled(lab: VoiceLab, delivery: str, disabled: bool):
    if disabled and delivery == "neutral":
        raise ValueError("Neutral is the voice's default.wav, what every other delivery falls back to; it can't be disabled.")
    profile = lab.profile()
    others = [d for d in profile.disabled if d != delivery]
    lab.save_profile(profile.model_copy(update={"disabled": [*others, cast(Delivery, delivery)] if disabled else others}))


def save_notes(lab: VoiceLab, delivery: str, notes: str):
    lab.update_delivery_settings(delivery, notes=notes.strip())


def long_enough(bundle: Path, delivery: str):
    seconds = sf.info(bundle).duration
    if seconds < MIN_REFERENCE_SECONDS:
        raise ValueError(f"{delivery} is {seconds:.1f} s; a reference clip needs at least {MIN_REFERENCE_SECONDS:.0f} s. "
                         "Enable or add more segments.")


# Saves a delivery's bundle as its clip in the voice folder (neutral is default.wav), recording what it was joined from.
def save_delivery(lab: VoiceLab, delivery: str) -> DeliveryClip:
    finished = finished_clip(lab, delivery)
    long_enough(finished, delivery)
    parts = bundle_parts(lab, delivery)
    save_clip(finished, lab.path(clip_file(delivery)), lab.path(LAB_REPLACED))
    settings = lab.delivery_settings(delivery)
    record = DeliveryClip(delivery=cast(Delivery, delivery), file=clip_file(delivery), parts=[s.id for s in parts],
                          key=bundle_key(parts, settings), saved_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                          eq=settings.eq.tag, eq_settings=settings.eq, trim=settings.trim)
    lab.save_delivery_clip(record)
    return record


# The voice prompt a delivery is configured with: its enabled segments, their ranges, trim and its EQ. A saved clip's is
# its key and EQ, so a preview can say which clip it was made with.
def prompt_fingerprint(lab: VoiceLab, delivery: str) -> str:
    settings = lab.delivery_settings(delivery)
    return f"{bundle_key(bundle_parts(lab, delivery), settings)}-{settings.eq.tag}"


def saved_fingerprint(record: DeliveryClip | None) -> str | None:
    return f"{record.key}-{record.eq}" if record else None


# Turbo speaking test lines with a delivery's configured prompt as the reference, kept under lab/previews and logged
# with that prompt's fingerprint.
def preview_delivery(lab: VoiceLab, delivery: str, line: str, tts_url: str) -> Path:
    from story_speak.audio.render import speak

    finished = finished_clip(lab, delivery)
    long_enough(finished, delivery)
    spoken = speak(tts_url, line, finished, TURBO_SAMPLING, lab.path(LAB_PREVIEWS), delivery)
    lab.save_preview(DeliveryPreview(delivery=cast(Delivery, delivery), line=" ".join(line.split()), file=spoken.name,
                                       prompt=prompt_fingerprint(lab, delivery), made_at=time.strftime("%Y-%m-%d %H:%M:%S")))
    return spoken


# Deletes one of a delivery's previews: its audio and its log row. Only a file logged for that delivery can go.
def delete_preview(lab: VoiceLab, delivery: str, file: str):
    if file not in {p.file for p in lab.previews(delivery)}:
        raise ValueError(f"No preview {file} in {delivery}. Refresh the page.")
    (lab.path(LAB_PREVIEWS) / file).unlink(missing_ok=True)
    lab.remove_preview(file)


# A delivery's previews, newest first, each tagged by whether it was made with the prompt configured now, the one in
# the saved clip, or an older one.
def preview_rows(lab: VoiceLab, delivery: str, limit: int = 12) -> list[dict]:
    current = prompt_fingerprint(lab, delivery)
    saved = saved_fingerprint(lab.delivery_clips().get(delivery))
    return [{"p": p, "path": lab.path(LAB_PREVIEWS) / p.file, "current": p.prompt == current, "saved": p.prompt == saved}
            for p in lab.previews(delivery)[:limit] if (lab.path(LAB_PREVIEWS) / p.file).is_file()]


# The EQ presets worth comparing; soften changes a voice too much to be a useful baseline.
COMPARE_EQS = ("none", "clear", "warm")
COMPARE_SEED = 7


# A delivery's trim × EQ grid for its last compared line: each cell's reference length and take, and whether it's what
# the delivery is set to now. Every take speaks with one seed, so the only difference between cells is the reference.
# With a tts_url, cells not spoken yet are spoken; without, the grid shows what's already been spoken.
def compare_grid(lab: VoiceLab, delivery: str, tts_url: str | None = None) -> dict:
    from story_speak.audio.render import speak, spoken_take

    settings = lab.delivery_settings(delivery)
    folder = lab.path(LAB_COMPARE)
    rows = []
    for trim in (False, True):
        cells = []
        for preset in COMPARE_EQS:
            clip = finished_clip(lab, delivery, trim, EQ_PRESETS[preset])
            seconds = sf.info(clip).duration
            take, _ = spoken_take(settings.compare_line, clip, TURBO_SAMPLING, folder, delivery, COMPARE_SEED)
            if tts_url and not take.exists() and seconds >= MIN_REFERENCE_SECONDS:
                speak(tts_url, settings.compare_line, clip, TURBO_SAMPLING, folder, delivery, COMPARE_SEED)
            chosen = settings.trim == trim and not settings.custom and settings.eq.tag == preset
            cells.append({"trim": trim, "eq": preset, "seconds": round(seconds, 1), "short": seconds < MIN_REFERENCE_SECONDS,
                          "take": take if take.exists() else None, "chosen": chosen})
        rows.append({"trim": trim, "cells": cells})
    return {"line": settings.compare_line, "eqs": COMPARE_EQS, "rows": rows}


# Speaks a line from every trim × EQ cell of a delivery that hasn't spoken it yet.
def compare_delivery(lab: VoiceLab, delivery: str, line: str, tts_url: str) -> dict:
    line = " ".join(line.split())
    if not line:
        raise ValueError("Type a line to compare with.")
    lab.update_delivery_settings(delivery, compare_line=line)
    return compare_grid(lab, delivery, tts_url)


# Sets a delivery's trim and EQ preset together, as a compare cell's Use does.
def choose_prompt(lab: VoiceLab, delivery: str, trim: bool, preset: str):
    if preset not in EQ_PRESETS:
        raise ValueError(f"No EQ preset {preset}. Use one of {', '.join(EQ_PRESETS)}.")
    lab.update_delivery_settings(delivery, trim=trim, eq=EQ_PRESETS[preset], custom=False)


def set_trim(lab: VoiceLab, delivery: str, trim: bool):
    lab.update_delivery_settings(delivery, trim=trim)


# Sets the hiss laid under a delivery's joined clip, in dB; blank turns it off.
def set_hiss(lab: VoiceLab, delivery: str, level: str):
    if not level.strip():
        lab.update_delivery_settings(delivery, hiss_db=None)
        return
    low, high = HISS_RANGE_DB
    try:
        db = float(level)
    except ValueError:
        raise ValueError(f"Hiss takes a level in dB from {low:g} to {high:g}, or blank for none, not {level!r}.")
    if not low <= db <= high:
        raise ValueError(f"Hiss takes a level in dB from {low:g} to {high:g}, or blank for none, not {db:g}.")
    lab.update_delivery_settings(delivery, hiss_db=db)


# Copies a delivery's trim, hiss and EQ to every other delivery, since what suits a recording tends to suit all of its
# deliveries.
def apply_everywhere(lab: VoiceLab, delivery: str):
    settings = lab.delivery_settings(delivery)
    for other in DELIVERIES:
        if other != delivery:
            lab.update_delivery_settings(other, trim=settings.trim, hiss_db=settings.hiss_db, eq=settings.eq, custom=settings.custom)


# One card per delivery that has segments or a saved clip: its segments in order, the joined length, the clip in the
# voice folder, whether that clip is unsaved, current with its segments and EQ or changed since, the EQ profile chosen,
# and the one the joined segments' tone suggests.
def delivery_cards(lab: VoiceLab) -> list[dict]:
    segments = lab.all_segments()
    crossing = overlaps(segments)
    saved = lab.delivery_clips()
    disabled = set(lab.profile().disabled)
    cards = []
    for delivery in DELIVERIES:
        rows = members(segments, delivery)
        record = saved.get(delivery)
        if not rows and not record:
            continue
        parts = [s for s, m in rows if m.enabled]
        bundle = render_bundle(lab, delivery) if parts else None
        seconds = joined_seconds(lab, delivery)
        clip = lab.path(clip_file(delivery))
        settings = lab.delivery_settings(delivery)
        eq = settings.eq
        key = bundle_key(parts, settings)
        current = bool(record and parts and record.key == key and record.eq == eq.tag)
        cards.append({
            "delivery": delivery, "seconds": round(seconds, 1), "short": seconds < MIN_REFERENCE_SECONDS, "saved": record,
            "rows": [{"s": s, "m": m, "overlaps": crossing[s.id]} for s, m in rows], "clip": clip if clip.is_file() else None,
            "status": "unsaved" if not record else ("current" if current else "changed"),
            "eq": eq, "suggested_eq": suggest_eq(tone(*read(bundle))) if bundle else None,
            "custom": settings.custom, "notes": settings.notes, "trim": settings.trim, "hiss_db": settings.hiss_db,
            "disabled": delivery in disabled, "renders_with": delivery_clip(lab.root, delivery)[0] if delivery in disabled else None,
            "draft": f"{key}-{eq.tag}" if parts and not current else None,
            "previews": preview_rows(lab, delivery),
            "compare": compare_grid(lab, delivery) if parts and settings.compare_line else None,
        })
    return cards
