import argparse
import json
from pathlib import Path

from story_speak.core.util import progress, timer
from story_speak.lab.audio import analyse, decode, equalize, read, save_clip, write_peaks
from story_speak.core.profiler import run_profiled
from story_speak.core.schema import EQ_PRESET_NOTES, EQ_PRESETS, LAB_BUNDLES, LAB_REPLACED, Membership, Segment
from story_speak.core.store import StoryError, VoiceLab

# The voice lab's steps, run by the viewer's job queue (one process per step, logged to lab/logs/) or by hand.


def run_decode(args):
    lab = VoiceLab(args.voice)
    source = lab.source(args.source)
    with timer(f"Decoding {source.name}"):
        decode(lab.source_dir(source.id) / source.original, lab.audio(source.id))
    wav, sample_rate = read(lab.audio(source.id))
    write_peaks(wav, sample_rate, lab.peaks(source.id))
    print(f"{len(wav) / sample_rate / 60:.1f} minutes -> {lab.audio(source.id)}")


def run_analyse(args):
    lab = VoiceLab(args.voice)
    source = lab.source(args.source)
    with timer(f"Finding segments in {source.name}"):
        segments = analyse(lab.audio(source.id), source.id, lambda n, total: progress("Segment", n, total))
    lab.write_segments(source.id, segments)
    print(f"{len(segments)} segments in {lab.name}'s lab")


# Transcribes segments on their current range; words per second joins their cues when those are current too.
def run_transcribe(args):
    from story_speak.audio.asr import WhisperChecker

    lab = VoiceLab(args.voice)
    whisper = WhisperChecker()
    for n, segment_id in enumerate(args.segments, 1):
        progress("Segment", n, len(args.segments))
        segment = lab.segment(segment_id)
        wav, sample_rate = read(lab.audio(segment.source), segment.start, segment.end)
        transcript = whisper.hear(wav, sample_rate)
        update: dict = {"transcript": transcript, "transcript_stale": False}
        if segment.cues and not segment.stale:
            update["cues"] = segment.cues.model_copy(update={"words_per_second": round(len(transcript.split()) / segment.seconds, 1)})
        lab.update_segment(lab.segment(segment_id).model_copy(update=update))
        print(f"{segment_id}: {transcript}")


# Speaks each delivery's test line in Turbo with its configured prompt, kept and logged like Preview in Turbo's takes.
def run_speak(args):
    from story_speak.lab.views import PREVIEW_LINES, preview_delivery
    from story_speak.core.settings import load_settings

    lab = VoiceLab(args.voice)
    tts_url = load_settings().tts_url
    for n, delivery in enumerate(args.deliveries, 1):
        progress("Delivery", n, len(args.deliveries))
        spoken = preview_delivery(lab, delivery, PREVIEW_LINES[delivery], tts_url)
        print(f"{delivery}: {spoken.name}")


# Transcribes a delivery's saved clip, the whole joined reference, onto its latest saved record.
def run_transcribe_clip(args):
    from story_speak.audio.asr import WhisperChecker

    lab = VoiceLab(args.voice)
    record = lab.delivery_clips().get(args.delivery)
    if record is None:
        raise ValueError(f"{args.delivery} has no saved clip in {lab.name}'s lab. Save it first.")
    wav, sample_rate = read(lab.path(record.file))
    transcript = WhisperChecker().hear(wav, sample_rate)
    lab.save_delivery_clip(record.model_copy(update={"transcript": transcript}))
    print(f"{record.file}: {transcript}")


# Applies an EQ profile to a library clip the lab didn't make (voices/<name>/<delivery>.wav), keeping the original in
# the voice's lab/replaced/. Clips saved from the lab get their EQ on their delivery card instead.
def run_eq(args):
    clip = Path(args.clip)
    if not clip.is_file():
        raise ValueError(f"No clip at {clip}. Give a path like voices/<name>/tender.wav.")
    lab = VoiceLab(clip.parent)
    if any(record.file == clip.name for record in lab.delivery_clips().values()):
        raise ValueError(f"{clip.name} was saved from {lab.name}'s lab. Pick its EQ on the delivery card, then Save.")
    shaped = lab.path(LAB_BUNDLES) / f"{clip.stem}-{args.profile}.wav"
    equalize(clip, shaped, EQ_PRESETS[args.profile])
    save_clip(shaped, clip, lab.path(LAB_REPLACED))
    print(f"{clip}: {args.profile} ({EQ_PRESET_NOTES[args.profile]}); the original is in {lab.path(LAB_REPLACED)}")


# One-off: folds a lab from before segments carried everything (regions.jsonl per source, plus candidates.jsonl with
# clips in lab/clips) into segments.jsonl. The old files are renamed *.migrated; lab/clips is left for you to delete.
def run_migrate(args):
    lab = VoiceLab(args.voice)
    rows = lambda path: [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
    old_candidates = {row["id"]: row for row in rows(lab.path("lab/candidates.jsonl"))}
    by_region = {c["made"]["region"]: c for c in old_candidates.values() if c.get("made", {}).get("region")}
    for source in lab.sources():
        old = lab.source_dir(source.id) / "regions.jsonl"
        if not old.exists():
            continue
        segments = []
        for row in rows(old):
            segment = Segment(id=row["id"], source=row["source"], start=row["start"], end=row["end"], cues=row["cues"],
                              score=row["score"], origin="created" if row.get("made") == "drawn" else "suggested",
                              adjusted=row.get("adjusted", False), review="rejected" if row.get("rejected") else "unreviewed")
            candidate = by_region.get(segment.id)
            if candidate:
                trims = candidate.get("trim_start", 0.0), candidate.get("trim_end", 0.0)
                segment = segment.model_copy(update={
                    "name": candidate["name"], "transcript": candidate.get("transcript", ""),
                    "deliveries": [Membership(delivery=candidate["delivery"], enabled=candidate.get("included", True),
                                              order=candidate.get("order", 0))] if candidate.get("delivery") else [],
                    "start": round(segment.start + trims[0], 2), "end": round(segment.end - trims[1], 2),
                    "adjusted": segment.adjusted or any(trims), "stale": any(trims),
                })
            segments.append(segment)
        lab.write_segments(source.id, segments)
        old.rename(old.with_name("regions.jsonl.migrated"))
        print(f"{source.id}: {len(segments)} segments in {lab.name}'s lab")
    region_of = {cid: c["made"].get("region") for cid, c in old_candidates.items()}
    if old_candidates:
        for clip in lab.delivery_clips().values():
            lab.save_delivery_clip(clip.model_copy(update={"parts": [region_of.get(p) or p for p in clip.parts]}))
    if lab.path("lab/candidates.jsonl").exists():
        lab.path("lab/candidates.jsonl").rename(lab.path("lab/candidates.jsonl.migrated"))
        print(f"{len(by_region)} of {len(old_candidates)} candidates folded into their segments; lab/clips can be deleted.")


def main():
    parser = argparse.ArgumentParser(description="Voice lab steps on a voice folder (voices/<name>).")
    steps = parser.add_subparsers(required=True)
    for name, run, help_text in [("decode", run_decode, "decode a source to audio.wav and draw its waveform peaks"),
                                 ("analyse", run_analyse, "find a decoded source's regions worth hearing")]:
        step = steps.add_parser(name, help=help_text)
        step.add_argument("voice", type=Path)
        step.add_argument("source", help="source id, e.g. s1")
        step.set_defaults(run=run)
    transcribe = steps.add_parser("transcribe", help="transcribe segments with Whisper on the CPU")
    transcribe.add_argument("voice", type=Path)
    transcribe.add_argument("segments", nargs="+", help="segment ids, e.g. s1r3 s1r7")
    transcribe.set_defaults(run=run_transcribe)
    transcribe_clip = steps.add_parser("transcribe-clip", help="transcribe a delivery's saved clip with Whisper on the CPU")
    transcribe_clip.add_argument("voice", type=Path)
    transcribe_clip.add_argument("delivery", help="e.g. tender")
    transcribe_clip.set_defaults(run=run_transcribe_clip)
    speak = steps.add_parser("speak", help="speak each delivery's test line in Turbo with its configured prompt")
    speak.add_argument("voice", type=Path)
    speak.add_argument("deliveries", nargs="+", help="e.g. neutral tender")
    speak.set_defaults(run=run_speak)
    eq = steps.add_parser("eq", help="apply an EQ profile to a library clip the lab didn't make")
    eq.add_argument("clip", help="e.g. voices/bright-alto/tender.wav")
    eq.add_argument("profile", choices=list(EQ_PRESETS), help="; ".join(f"{k}: {v}" for k, v in EQ_PRESET_NOTES.items()))
    eq.set_defaults(run=run_eq)
    migrate = steps.add_parser("migrate", help="fold an older lab's regions and candidates into segments")
    migrate.add_argument("voice", type=Path)
    migrate.set_defaults(run=run_migrate)
    args = parser.parse_args()
    try:
        args.run(args)
    except (StoryError, ValueError) as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    run_profiled(main)
