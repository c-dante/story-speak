import argparse
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf
from story_speak.audio.processing import DENOISE_FILTER
from story_speak.lab.audio import eq_filters
from story_speak.core.schema import EQ_PRESETS

# Writes every source file through each post-process × EQ preset pair, level-matched to the source so louder never
# passes for better, for judging by ear which treatment takes the static off Turbo's takes.

POST_PROCESSES = {
    "none": "",
    "lowpass-8k": "lowpass=f=8000:poles=2,lowpass=f=8000:poles=2",
    "denoise": DENOISE_FILTER,
    "shelf-6db": "highshelf=f=5000:g=-6",
}
AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".ogg"}


def sources(paths: list[Path]) -> list[Path]:
    found = []
    for path in paths:
        if path.is_dir():
            found += sorted(p for p in path.iterdir() if p.suffix.lower() in AUDIO_SUFFIXES)
        elif path.is_file():
            found.append(path)
        else:
            raise SystemExit(f"No file or folder at {path}.")
    if not found:
        raise SystemExit(f"No audio files ({', '.join(sorted(AUDIO_SUFFIXES))}) in {', '.join(map(str, paths))}.")
    return found


def rms(wav: np.ndarray) -> float:
    return float(np.sqrt(np.mean(wav ** 2))) or 1e-9


# Runs one source through a filter chain into output, then scales it back to the source's level.
def treat(source: Path, output: Path, filters: str, level: float, rate: int):
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-ac", "1", "-ar", str(rate),
               *(["-af", filters] if filters else []), "-c:a", "pcm_f32le", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"ffmpeg couldn't apply {filters or 'no filter'} to {source.name}: {result.stderr.strip()[-400:]}")
    wav, _ = sf.read(output, dtype="float32")
    sf.write(output, np.clip(wav * level / rms(wav), -1, 1), rate, subtype="PCM_16")


def main():
    parser = argparse.ArgumentParser(description="Write each source through every post-process × EQ pair to compare by ear.")
    parser.add_argument("sources", type=Path, nargs="+", help="audio files or folders of them, e.g. work/bohemia/audio")
    parser.add_argument("--out", type=Path, required=True, help="a folder for the variants, one subfolder per source")
    parser.add_argument("--posts", nargs="+", choices=POST_PROCESSES, default=list(POST_PROCESSES))
    parser.add_argument("--eqs", nargs="+", choices=EQ_PRESETS, default=list(EQ_PRESETS))
    args = parser.parse_args()

    files = sources(args.sources)
    for source in files:
        info = sf.info(source)
        level = rms(sf.read(source, dtype="float32", always_2d=True)[0].mean(axis=1))
        folder = args.out / source.stem
        folder.mkdir(parents=True, exist_ok=True)
        for post in args.posts:
            for eq in args.eqs:
                filters = ",".join(f for f in (POST_PROCESSES[post], eq_filters(EQ_PRESETS[eq])) if f)
                treat(source, folder / f"{post}__{eq}.wav", filters, level, info.samplerate)
        print(f"{source.name}: {len(args.posts) * len(args.eqs)} variants in {folder}")


if __name__ == "__main__":
    main()
