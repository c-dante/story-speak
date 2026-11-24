import argparse
import json
import re
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
from story_speak.lab.audio import EDGE_SECONDS, cues, group, phrases
from story_speak.core.schema import LAB_SAMPLE_RATE

# Cuts an emotion bank out of the Expresso dataset's improvised dialogues: 6-15 s stretches where one of its two
# actresses speaks with nobody talking over her, grouped by style. Each (speaker, style) keeps the stretches that stand
# furthest from that speaker's default delivery (for default itself, the most typical), as 24 kHz wavs, with bank.jsonl
# recording where each came from and its cues.

FEMALE = ("ex02", "ex04")
OVERLAP_MARGIN = 0.25
SPAN = re.compile(r"\(([\d.]+), ([\d.]+)\)")
CUE_NAMES = ["loudness_db", "loudness_swing_db", "pitch_hz", "pitch_range_semitones"]

Span = tuple[float, float]


def parse_vad(text: str) -> dict[tuple[str, int], list[Span]]:
    spans = {}
    for line in text.splitlines():
        if line.startswith("#") or "/channel" not in line:
            continue
        name, values = line.split("\t")
        file, channel = name.split("/channel")
        spans[(file, int(channel))] = [(float(a), float(b)) for a, b in SPAN.findall(values)]
    return spans


# One actor's turns with every turn of the other actor (plus a margin) cut out of them.
def solo_spans(own: list[Span], other: list[Span], margin: float) -> list[Span]:
    kept = []
    for start, end in own:
        cursor = start
        for other_start, other_end in sorted(other):
            cut_start, cut_end = other_start - margin, other_end + margin
            if cut_end <= cursor or cut_start >= end:
                continue
            if cut_start > cursor:
                kept.append((cursor, cut_start))
            cursor = max(cursor, cut_end)
        if cursor < end:
            kept.append((cursor, end))
    return kept


def channel_styles(folder: str) -> tuple[str, str]:
    left, _, right = folder.partition("-")
    return left, right or left


def read_channel(path: Path, channel: int, start: float, end: float) -> np.ndarray:
    rate = sf.info(path).samplerate
    wav, _ = sf.read(path, start=int(start * rate), stop=int(end * rate), dtype="float32", always_2d=True)
    return librosa.resample(wav[:, channel - 1], orig_sr=rate, target_sr=LAB_SAMPLE_RATE)


# The 6-15 s stretches inside one solo span, cut at pauses, padded a little but never past the span.
def regions(wav: np.ndarray, span: Span) -> list[Span]:
    start, end = span
    return [(max(start, start + s - EDGE_SECONDS), min(end, start + e + EDGE_SECONDS))
            for s, e in group(phrases(wav, LAB_SAMPLE_RATE))]


def candidates(expresso: Path, vad: dict[tuple[str, int], list[Span]]) -> list[dict]:
    found = []
    for path in sorted((expresso / "audio_48khz" / "conversational").glob("*/*/*.wav")):
        speakers = path.parent.parent.name.split("-")
        styles = channel_styles(path.parent.name)
        for channel in (1, 2):
            speaker, style = speakers[channel - 1], styles[channel - 1]
            own, other = vad.get((path.stem, channel)), vad.get((path.stem, 3 - channel), [])
            if speaker not in FEMALE or own is None:
                continue
            for span in solo_spans(own, other, OVERLAP_MARGIN):
                if span[1] - span[0] < 6:
                    continue
                wav = read_channel(path, channel, *span)
                for start, end in regions(wav, span):
                    piece = wav[int((start - span[0]) * LAB_SAMPLE_RATE):int((end - span[0]) * LAB_SAMPLE_RATE)]
                    found.append({"speaker": speaker, "style": style, "file": str(path.relative_to(expresso)),
                                  "channel": channel, "start": round(start, 2), "end": round(end, 2),
                                  "cues": cues(piece, LAB_SAMPLE_RATE).model_dump()})
        print(f"{path.name}: {len(found)} stretches so far", flush=True)
    return found


# How far each stretch's cues sit from its speaker's default delivery, in that speaker's spreads.
def score(found: list[dict]):
    for speaker in FEMALE:
        mine = [c for c in found if c["speaker"] == speaker]
        table = np.array([[c["cues"][n] or 0.0 for n in CUE_NAMES] for c in mine])
        default = table[[c["style"] == "default" for c in mine]]
        if not len(default):
            raise SystemExit(f"No default-style stretches for {speaker}; is the conversational folder complete?")
        centre, spread = default.mean(axis=0), table.std(axis=0) + 1e-9
        for c, row in zip(mine, table):
            c["distance"] = round(float(np.mean(np.abs(row - centre) / spread)), 2)


def keep(found: list[dict], per_style: int) -> list[dict]:
    kept = []
    for key in sorted({(c["speaker"], c["style"]) for c in found}):
        pool = [c for c in found if (c["speaker"], c["style"]) == key]
        typical_first = key[1] == "default"
        kept += sorted(pool, key=lambda c: c["distance"] if typical_first else -c["distance"])[:per_style]
    return kept


def write(kept: list[dict], expresso: Path, out: Path):
    with (out / "bank.jsonl").open("w") as log:
        for c in kept:
            clip = Path(c["speaker"]) / c["style"] / f"{Path(c['file']).stem}_c{c['channel']}_{c['start']:.2f}.wav"
            (out / clip).parent.mkdir(parents=True, exist_ok=True)
            sf.write(out / clip, read_channel(expresso / c["file"], c["channel"], c["start"], c["end"]),
                     LAB_SAMPLE_RATE, subtype="PCM_16")
            log.write(json.dumps({**c, "clip": str(clip)}) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Cut an emotion bank of solo 6-15 s stretches out of Expresso.")
    parser.add_argument("expresso", type=Path, help="the extracted expresso/ folder")
    parser.add_argument("out", type=Path, help="a new folder for the bank")
    parser.add_argument("--per-style", type=int, default=20, help="stretches kept per speaker and style")
    args = parser.parse_args()
    vad_file = args.expresso / "VAD_segments.txt"
    if not vad_file.is_file():
        raise SystemExit(f"No VAD_segments.txt in {args.expresso}; pass the extracted expresso/ folder.")
    if args.out.exists() and any(args.out.iterdir()):
        raise SystemExit(f"{args.out} isn't empty; pass a new folder.")
    args.out.mkdir(parents=True, exist_ok=True)

    found = candidates(args.expresso, parse_vad(vad_file.read_text()))
    score(found)
    kept = keep(found, args.per_style)
    write(kept, args.expresso, args.out)
    seconds = sum(c["end"] - c["start"] for c in kept)
    print(f"Kept {len(kept)} of {len(found)} stretches ({seconds / 60:.0f} min) in {args.out}.")


if __name__ == "__main__":
    main()
