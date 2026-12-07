import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from story_speak.core.schema import EffectLibrary, EffectStep, HeardEffect, Transform, VoiceEffect
from story_speak.core.settings import SETTINGS_PATH

EFFECTS_ENV = "STORY_EFFECTS"
LIMITER = "alimiter=limit=0.9:level=disabled"
REVERB_TAPS = (1, 1.65, 2.4, 3.5)
REVERB_FADES = (1, 0.8, 0.6, 0.4)
GLIDE_TICK = 0.04


# One parameter of a transform. A scaled one runs from neutral (strength 0) to the step's value (strength 1), on a log
# scale for frequencies; one with no neutral is a setting strength leaves alone, like a shelf's corner frequency.
@dataclass(frozen=True)
class Param:
    label: str
    low: float
    high: float
    default: float
    neutral: float | None = None
    unit: str = ""
    log: bool = False


# A filter whose settings can change while it runs: its ffmpeg name, the arguments that stay put, and the ones a glide
# moves, by command name. Built from scaled values and the audio's sample rate.
@dataclass(frozen=True)
class Live:
    filter: str
    fixed: str
    moving: dict[str, float]


# An ffmpeg filter a step can use: its parameters, and how their values (already scaled) become the filter. tag keeps
# filtergraph labels apart when a chain uses the transform twice. An empty filter means the step does nothing. live,
# when the filter takes runtime commands, is how a glide moves it smoothly; any other step glides as a wet/dry blend.
@dataclass(frozen=True)
class TransformSpec:
    label: str
    about: str
    params: dict[str, Param]
    build: Callable[[dict[str, float], str], str]
    live: Callable[[dict[str, float], int], Live] | None = None


# Rubber Band's R3 engine flag, passed through detector (default 0) since ffmpeg ORs all option fields; R2 sounds tinny.
RUBBERBAND_FINER = "detector=536870912"


def _rubberband(formant: str) -> Callable[[dict[str, float], str], str]:
    return lambda v, _: (f"rubberband=pitch={2 ** (v['semitones'] / 12):.5f}:formant={formant}:pitchq=consistency:{RUBBERBAND_FINER}"
                         if v["semitones"] else "")


def _live_rubberband(formant: str) -> Callable[[dict[str, float], int], Live]:
    return lambda v, _: Live("rubberband", f"formant={formant}:pitchq=consistency:{RUBBERBAND_FINER}", {"pitch": 2 ** (v["semitones"] / 12)})


def _reverb(v: dict[str, float], _: str) -> str:
    amount = v["amount"]
    if amount <= 0:
        return ""
    delays = "|".join(f"{v['room_ms'] * tap:.0f}" for tap in REVERB_TAPS)
    decays = "|".join(f"{amount * fade:.3f}" for fade in REVERB_FADES)
    return f"aecho=1:{1 - amount / 2:.2f}:{delays}:{decays}"


def _robotize(v: dict[str, float], tag: str) -> str:
    amount = v["amount"]
    if amount <= 0:
        return ""
    return (f"asplit[dry{tag}][wet{tag}];[wet{tag}]afftfilt=real='hypot(re,im)':imag='0':win_size=512[robot{tag}];"
            f"[dry{tag}][robot{tag}]amix=inputs=2:duration=first:weights='{1 - amount:.3f} {amount:.3f}':normalize=0")


def _overdrive(v: dict[str, float], _: str) -> str:
    gain = 1 + v["drive"] * 15
    return f"volume={gain:.3f},asoftclip=type=tanh,volume=0.7" if v["drive"] > 0 else ""


SEMITONES = Param("Semitones", -12, 12, 12, neutral=0, unit="st")
GAIN = Param("Gain", -12, 12, 6, neutral=0, unit="dB")
TRANSFORMS: dict[str, TransformSpec] = {
    "pitch": TransformSpec("Pitch", "Higher or lower, formants kept: the same voice, sung higher or lower.",
                       {"semitones": SEMITONES}, _rubberband("preserved"), _live_rubberband("preserved")),
    "pitch_formant": TransformSpec("Pitch with formants", "Pitch and formants together: up sounds smaller, down bigger.",
                               {"semitones": SEMITONES}, _rubberband("shifted"), _live_rubberband("shifted")),
    "tempo": TransformSpec("Tempo", "Quicker or slower delivery; changes the take's length.",
                       {"percent": Param("Change", -50, 100, -10, neutral=0, unit="%")},
                       lambda v, _: f"atempo={1 + v['percent'] / 100:.4f}" if v["percent"] else "",
                       lambda v, _: Live("atempo", "", {"tempo": 1 + v["percent"] / 100})),
    "low_shelf": TransformSpec("Bass", "Boost or cut everything below the corner frequency.",
                           {"hz": Param("Corner", 20, 1000, 250, unit="Hz"), "gain_db": GAIN},
                           lambda v, _: f"lowshelf=f={v['hz']:.0f}:g={v['gain_db']:.1f}" if v["gain_db"] else "",
                           lambda v, _: Live("lowshelf", f"f={v['hz']:.0f}", {"g": v["gain_db"]})),
    "high_shelf": TransformSpec("Treble", "Boost or cut everything above the corner frequency.",
                            {"hz": Param("Corner", 1000, 16000, 6000, unit="Hz"), "gain_db": GAIN},
                            lambda v, _: f"highshelf=f={v['hz']:.0f}:g={v['gain_db']:.1f}" if v["gain_db"] else "",
                            lambda v, rate: Live("highshelf", f"f={min(v['hz'], 0.45 * rate):.0f}", {"g": v["gain_db"]})),
    "lowpass": TransformSpec("Low-pass", "Cuts the highs above the frequency: duller, further, behind something.",
                         {"hz": Param("Cutoff", 200, 20000, 3000, neutral=20000, unit="Hz", log=True)},
                         lambda v, _: f"lowpass=f={v['hz']:.0f}" if v["hz"] < 19900 else "",
                         lambda v, rate: Live("lowpass", "", {"f": min(v["hz"], 0.45 * rate)})),
    "highpass": TransformSpec("High-pass", "Cuts the lows below the frequency: thinner, smaller, tinny.",
                          {"hz": Param("Cutoff", 20, 3000, 300, neutral=20, unit="Hz", log=True)},
                          lambda v, _: f"highpass=f={v['hz']:.0f}" if v["hz"] > 21 else "",
                          lambda v, rate: Live("highpass", "", {"f": min(v["hz"], 0.45 * rate)})),
    "echo": TransformSpec("Echo", "One distinct repeat after the delay.",
                      {"delay_ms": Param("Delay", 20, 1000, 250, unit="ms"), "decay": Param("Level", 0, 0.9, 0.4, neutral=0)},
                      lambda v, _: f"aecho=1:1:{v['delay_ms']:.0f}:{v['decay']:.3f}" if v["decay"] > 0 else ""),
    "reverb": TransformSpec("Room", "A room's reflections; a longer room time sounds like a bigger space.",
                        {"room_ms": Param("Room time", 10, 200, 40, unit="ms"), "amount": Param("Amount", 0, 0.6, 0.3, neutral=0)},
                        _reverb),
    "chorus": TransformSpec("Chorus", "Several slightly detuned copies at once: shimmering, unreal.",
                        {"depth": Param("Depth", 0, 1, 0.5, neutral=0)},
                        lambda v, _: (f"chorus=0.7:0.9:45|60:{0.5 * v['depth']:.3f}|{0.4 * v['depth']:.3f}:0.25|0.4:2|2.3"
                                      if v["depth"] > 0 else "")),
    "tremolo": TransformSpec("Tremolo", "The volume wavers at the rate.",
                         {"rate_hz": Param("Rate", 0.5, 20, 6, unit="Hz"), "depth": Param("Depth", 0, 1, 0.3, neutral=0)},
                         lambda v, _: f"tremolo=f={v['rate_hz']:.2f}:d={v['depth']:.3f}" if v["depth"] > 0 else ""),
    "vibrato": TransformSpec("Vibrato", "The pitch wavers at the rate: a tremble.",
                         {"rate_hz": Param("Rate", 0.5, 20, 5, unit="Hz"), "depth": Param("Depth", 0, 1, 0.3, neutral=0)},
                         lambda v, _: f"vibrato=f={v['rate_hz']:.2f}:d={v['depth']:.3f}" if v["depth"] > 0 else ""),
    "overdrive": TransformSpec("Overdrive", "Driven into soft clipping: gritty, harsh, a cheap speaker.",
                           {"drive": Param("Drive", 0, 1, 0.4, neutral=0)}, _overdrive),
    "robotize": TransformSpec("Robotize", "Phase thrown away, so the voice turns flat and mechanical.",
                          {"amount": Param("Mix", 0, 1, 1, neutral=0)}, _robotize),
    "volume": TransformSpec("Volume", "Louder or quieter.", {"db": Param("Change", -30, 12, -6, neutral=0, unit="dB")},
                        lambda v, _: f"volume={v['db']:.1f}dB" if v["db"] else "",
                        lambda v, _: Live("volume", "", {"volume": 10 ** (v["db"] / 20)})),
}


def step(transform: Transform, **params: float) -> EffectStep:
    return EffectStep(transform=transform, params=params)


BUILT_IN = [
    VoiceEffect(name="pitch", signed=True, steps=[step("pitch_formant", semitones=6), step("low_shelf", hz=200, gain_db=-12)],
                description="Higher and lighter (half an octave at 1) or lower and rumblier (at -1)."),
    VoiceEffect(name="size", signed=True, description=(
        "Bigger at 1: half an octave down, slower, booming deep bass, in a room. Smaller at -1: up, quicker and thin."),
        steps=[step("pitch_formant", semitones=-6), step("tempo", percent=-12), step("low_shelf", hz=250, gain_db=12),
               step("low_shelf", hz=100, gain_db=6), step("reverb", room_ms=37, amount=0.15)]),
    VoiceEffect(name="aged", description="Older and frailer: lower, slower, with a tremble.",
                steps=[step("pitch", semitones=-2), step("tempo", percent=-10), step("vibrato", rate_hz=5.5, depth=0.3),
                       step("tremolo", rate_hz=4, depth=0.15)]),
    VoiceEffect(name="telephone", description="On a telephone, radio or intercom.",
                steps=[step("highpass", hz=300), step("lowpass", hz=3400), step("overdrive", drive=0.25), step("volume", db=-3)]),
    VoiceEffect(name="distant", description="Calling from far off, or from another room.",
                steps=[step("lowpass", hz=2500), step("volume", db=-10), step("reverb", room_ms=60, amount=0.3)]),
    VoiceEffect(name="muffled", description="Through a door or a wall, or under a blanket.",
                steps=[step("lowpass", hz=500), step("volume", db=-5)]),
    VoiceEffect(name="hall", description="A cavern, a cathedral or a great hall.", steps=[step("reverb", room_ms=90, amount=0.5)]),
    VoiceEffect(name="inner", description="Thoughts, memories, telepathy: close, soft and a little unreal.",
                steps=[step("highpass", hz=120), step("volume", db=-4), step("reverb", room_ms=20, amount=0.2), step("chorus", depth=0.3)]),
    VoiceEffect(name="ghostly", description="A ghost or a spirit.",
                steps=[step("highpass", hz=250), step("chorus", depth=0.7), step("vibrato", rate_hz=3, depth=0.3),
                       step("reverb", room_ms=70, amount=0.45)]),
    VoiceEffect(name="monstrous", description="A monster, a demon or a beast.",
                steps=[step("pitch_formant", semitones=-7), step("low_shelf", hz=200, gain_db=6), step("overdrive", drive=0.45)]),
    VoiceEffect(name="robotic", description="A machine or an android.", steps=[step("robotize", amount=1), step("chorus", depth=0.15)]),
]


# A step's parameters as strength makes them: scaled ones moved from neutral toward their value (on past it above 1,
# past neutral the other way for a negative strength), settings as written, each kept within its range.
def scaled(step: EffectStep, strength: float) -> dict[str, float]:
    values = {}
    for name, param in TRANSFORMS[step.transform].params.items():
        full = step.params.get(name, param.default)
        if param.neutral is None:
            value = full
        elif param.log:
            value = param.neutral * (full / param.neutral) ** strength
        else:
            value = param.neutral + strength * (full - param.neutral)
        values[name] = min(param.high, max(param.low, value))
    return values


# The ffmpeg chain an effect makes at a strength, steps in order and a limiter last so boosts and echoes can't clip;
# empty when nothing in it does anything at that strength. tag prefixes its filtergraph labels, so a second effect
# layered after it in one chain doesn't reuse them.
def effect_filters(effect: VoiceEffect, strength: float, tag: str = "") -> str:
    filters = [TRANSFORMS[s.transform].build(scaled(s, strength), f"{tag}{n}") for n, s in enumerate(effect.steps)]
    filters = [f for f in filters if f]
    return ",".join([*filters, LIMITER]) if filters else ""


# The chain and its command schedule for an effect gliding from strength start to end across seconds of audio at
# rate: a filter that takes commands is moved along the glide every GLIDE_TICK; any other step runs at whichever end is
# stronger, blended in with the dry signal by how far along the glide is. The schedule is in the source's time, so a
# tempo step stretching the audio doesn't put the rest of the glide out of step with the words.
def glide_filters(effect: VoiceEffect, start: float, end: float, seconds: float, rate: int) -> tuple[str, str]:
    strongest = end if abs(end) >= abs(start) else start
    filters, moving = [], []
    for n, s in enumerate(effect.steps):
        spec = TRANSFORMS[s.transform]
        if spec.live:
            live = spec.live(scaled(s, start), rate)
            name = f"{live.filter}@glide{n}"
            settings = ":".join([*([live.fixed] if live.fixed else []), *(f"{k}={v:.6g}" for k, v in live.moving.items())])
            filters.append(f"{name}={settings}")
            moving.append(lambda strength, s=s, spec=spec, name=name: {
                (name, k): v for k, v in spec.live(scaled(s, strength), rate).moving.items()})
            continue
        wet = spec.build(scaled(s, strongest), str(n))
        if not wet:
            continue
        filters.append(f"asplit[dry_glide{n}][wet_glide{n}];[wet_glide{n}]{wet},volume@wet_glide{n}=volume=0[blend_wet{n}];"
                       f"[dry_glide{n}]volume@dry_glide{n}=volume=1[blend_dry{n}];"
                       f"[blend_dry{n}][blend_wet{n}]amix=inputs=2:duration=first:normalize=0")
        moving.append(lambda strength, n=n: {(f"volume@wet_glide{n}", "volume"): min(1.0, max(0.0, strength / strongest)),
                                             (f"volume@dry_glide{n}", "volume"): 1 - min(1.0, max(0.0, strength / strongest))})
    if not filters:
        return "", ""
    ticks = math.ceil(seconds / GLIDE_TICK)
    schedule = []
    for tick in range(ticks + 1):
        at = min(tick * GLIDE_TICK, seconds)
        strength = start + (end - start) * (at / seconds if seconds else 1)
        values = {key: value for move in moving for key, value in move(strength).items()}
        schedule.append(f"{at:.3f} " + ", ".join(f"[enter] {name} {command} {value:.6g}" for (name, command), value in values.items()) + ";")
    return ",".join([*filters, LIMITER]), "\n".join(schedule)


# Each problem names the step and the fix; an empty list means the effect is usable.
def effect_problems(effect: VoiceEffect) -> list[str]:
    problems = []
    for n, s in enumerate(effect.steps, 1):
        params = TRANSFORMS[s.transform].params
        for name in s.params.keys() - params.keys():
            problems.append(f"Step {n} ({TRANSFORMS[s.transform].label}) has no setting {name}. It takes {', '.join(params)}.")
        for name, value in s.params.items():
            param = params.get(name)
            if param and not param.low <= value <= param.high:
                problems.append(f"Step {n} ({TRANSFORMS[s.transform].label}): {param.label} goes from {param.low:g} to "
                                f"{param.high:g}{param.unit and ' ' + param.unit}, not {value:g}.")
    return problems


# The range an effect's strength runs over: 0 (or -max for a signed effect) to its max strength.
def strength_range(effect: VoiceEffect) -> tuple[float, float]:
    return (-effect.max_strength if effect.signed else 0, effect.max_strength)


def strength_problem(effect: VoiceEffect, strength: float) -> str:
    low, high = strength_range(effect)
    if not low <= strength <= high:
        return f"{effect.name} takes a strength from {low:g} to {high:g}, not {strength:g}."
    return ""


def effects_path() -> Path:
    return Path(os.environ.get(EFFECTS_ENV) or SETTINGS_PATH.parent / "effects.json")


# The effect library: effects.json once anything is saved, the built-in effects until then.
def load_library(path: Path | None = None) -> EffectLibrary:
    path = path or effects_path()
    if not path.exists():
        return EffectLibrary(effects=BUILT_IN)
    return EffectLibrary.model_validate_json(path.read_text(encoding="utf-8"))


def save_library(library: EffectLibrary, path: Path | None = None):
    path = path or effects_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(library.model_dump_json(indent=2), encoding="utf-8")


def effect_named(library: EffectLibrary, name: str) -> VoiceEffect | None:
    return next((e for e in library.effects if e.name == name), None)


# Saves effect in place of the one named replacing (a new effect when that's empty), refusing a name another effect
# has or a chain with a bad setting.
def save_effect(library: EffectLibrary, effect: VoiceEffect, replacing: str = "") -> EffectLibrary:
    problems = effect_problems(effect)
    if problems:
        raise ValueError(" ".join(problems))
    if effect.name != replacing and effect_named(library, effect.name):
        raise ValueError(f"There's already an effect called {effect.name}. Pick another name.")
    if replacing and not effect_named(library, replacing):
        raise ValueError(f"No effect called {replacing}. Refresh the Effects page.")
    effects = [effect if e.name == replacing else e for e in library.effects] if replacing else [*library.effects, effect]
    return library.model_copy(update={"effects": effects})


def delete_effect(library: EffectLibrary, name: str) -> EffectLibrary:
    if not effect_named(library, name):
        raise ValueError(f"No effect called {name}. Refresh the Effects page.")
    return library.model_copy(update={"effects": [e for e in library.effects if e.name != name]})


# What a voice change or base effect sounds like with the library's current chain; None for no effect, no strength, or
# an effect no longer in the library.
def heard_effect(library: EffectLibrary, name: str, strength: float) -> HeardEffect | None:
    effect = effect_named(library, name) if name else None
    if effect is None or not strength:
        return None
    return HeardEffect(effect=effect, strength=strength)
