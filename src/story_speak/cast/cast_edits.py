import re

from pydantic import ValidationError
from story_speak.audio.effects import effect_named, load_library, strength_problem
from story_speak.core.schema import NARRATOR, NO_EFFECT, UNKNOWN, Cast, Character, EffectLibrary, SamplingOverride


def _character(cast: Cast, name: str) -> Character:
    character = next((c for c in cast.characters if c.name == name), None)
    if character is None:
        raise ValueError(f"No character named {name} in the cast. Refresh and pick another speaker.")
    return character


def _unique(candidates: list[str], exclude: str = "") -> list[str]:
    names = []
    for name in (n.strip() for n in candidates):
        if name and name.lower() != exclude.lower() and name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return names


def _names(text: str, exclude: str = "") -> list[str]:
    return _unique(text.split(","), exclude)


SAMPLING_LIMITS = {"temperature": "above 0, at most 2", "top_p": "above 0, at most 1", "top_k": "a whole number, 1 or more",
                   "repetition_penalty": "from 1 to 2"}


# Reads a speaker's sampling fields from form text; a blank field uses the story's value.
def parse_sampling(fields: dict[str, str]) -> SamplingOverride:
    values = {name: text.strip() for name, text in fields.items() if text.strip()}
    try:
        return SamplingOverride.model_validate(values)
    except ValidationError as e:
        name = str(e.errors()[0]["loc"][0])
        raise ValueError(f"{name.replace('_', ' ')} must be {SAMPLING_LIMITS[name]}, or blank to use the story's.")


# Sets a speaker's voice, other names, description, sampling and base effect (one from library, heard from their first
# line until a voice change replaces it); for the narrator, the names are who the narrator is and dialogue_voice is
# the voice for their own quoted lines.
def update_speaker(
    cast: Cast, speaker: str, voice: str | None, aliases: str, description: str, sampling: SamplingOverride,
    dialogue_voice: str | None = None, base_effect: str = NO_EFFECT, base_strength: float = 0,
    library: EffectLibrary | None = None,
) -> Cast:
    if base_effect:
        found = effect_named(library or load_library(), base_effect)
        problem = strength_problem(found, base_strength) if found else f"No effect called {base_effect}. Pick one from the list."
        if problem:
            raise ValueError(problem)
    strength = base_strength if base_effect else 0
    cast = cast.model_copy(deep=True)
    if speaker == NARRATOR:
        cast.narrator.voice, cast.narrator.names, cast.narrator.sampling = voice, _names(aliases), sampling
        cast.narrator.description = description.strip()
        cast.narrator.dialogue_voice, cast.narrator.base_effect, cast.narrator.base_strength = dialogue_voice, base_effect, strength
        return cast
    character = _character(cast, speaker)
    character.voice, character.aliases, character.description = voice, _names(aliases, exclude=speaker), description.strip()
    character.sampling, character.base_effect, character.base_strength = sampling, base_effect, strength
    return cast


# A character's chosen color as #rrggbb, in place of the one their name picks.
def set_color(cast: Cast, speaker: str, color: str) -> Cast:
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError(f"“{color}” isn't a color. Pick one from the swatch.")
    cast = cast.model_copy(deep=True)
    _character(cast, speaker).color = color.lower()
    return cast


# One speaker's description replaced, the narrator's included.
def set_description(cast: Cast, speaker: str, description: str) -> Cast:
    cast = cast.model_copy(deep=True)
    if speaker == NARRATOR:
        cast.narrator.description = description
    else:
        _character(cast, speaker).description = description
    return cast


# Who already goes by one of the names, leaving out one character whose own names don't count.
def _name_owner(cast: Cast, names: list[str], ignoring: str = "") -> str | None:
    taken = {NARRATOR: NARRATOR, UNKNOWN: UNKNOWN, **{n.lower(): NARRATOR for n in cast.narrator.names}}
    for character in cast.characters:
        if character.name != ignoring:
            taken.update({n.lower(): character.name for n in [character.name, *character.aliases]})
    return next((taken[n.lower()] for n in names if n.lower() in taken), None)


# Adds a character the cast pass missed, refusing a name that already belongs to someone.
def add_character(cast: Cast, name: str, aliases: str, description: str, voice: str | None) -> Cast:
    name = " ".join(name.split())
    if not name:
        raise ValueError("Type the character's name.")
    owner = _name_owner(cast, [name, *_names(aliases)])
    if owner:
        raise ValueError(f"{owner} already goes by one of those names. Add the name on {owner}'s card instead.")
    cast = cast.model_copy(deep=True)
    cast.characters.append(Character(name=name, aliases=_names(aliases, exclude=name), description=description.strip(), voice=voice))
    return cast


# Gives a character a new main name, which can be one of their aliases; everything else about them stays.
def rename_character(cast: Cast, name: str, new_name: str) -> Cast:
    new_name = " ".join(new_name.split())
    if not new_name:
        raise ValueError(f"Type {name}'s new name.")
    if new_name == name:
        raise ValueError(f"{name} already has that name. Type a different one.")
    owner = _name_owner(cast, [new_name], ignoring=name)
    if owner:
        raise ValueError(f"{owner} already goes by {new_name}. Merge {name} into {owner} instead.")
    cast = cast.model_copy(deep=True)
    character = _character(cast, name)
    character.name, character.aliases = new_name, _unique(character.aliases, exclude=new_name)
    return cast


def remove_character(cast: Cast, name: str) -> Cast:
    cast = cast.model_copy(deep=True)
    cast.characters.remove(_character(cast, name))
    return cast


# Makes a character the first-person narrator: their names join the narrator's, their description becomes the
# narrator's unless the narrator already has one, and the entry goes away.
def fold_into_narrator(cast: Cast, name: str) -> Cast:
    cast = cast.model_copy(deep=True)
    character = _character(cast, name)
    cast.narrator.names = _unique([*cast.narrator.names, character.name, *character.aliases])
    cast.narrator.description = cast.narrator.description or character.description
    cast.characters.remove(character)
    return cast


# The character who goes by a name or alias, any case.
def goes_by(cast: Cast, name: str) -> Character | None:
    return next((c for c in cast.characters if name.lower() in {n.lower() for n in [c.name, *c.aliases]}), None)


# Names the first-person narrator: the character who goes by that name is folded in, otherwise the name is just added.
def name_narrator(cast: Cast, name: str) -> Cast:
    character = goes_by(cast, name)
    if character:
        return fold_into_narrator(cast, character.name)
    cast = cast.model_copy(deep=True)
    cast.narrator.names = _unique([*cast.narrator.names, name])
    return cast


# Brings another story's cast into this one (a later part of the same story): a character who goes by any of the
# source's names keeps their name here and takes the source's voice, settings and description; source characters
# who are this narrator are left out, the rest are added, and characters only this story has stay as they are.
def copy_cast(cast: Cast | None, source: Cast, voice_library: str) -> Cast:
    if cast is None:
        return source.model_copy(deep=True, update={
            "voice_library": voice_library,
            "characters": [c.model_copy(deep=True, update={"found_in": None}) for c in source.characters],
        })
    cast = cast.model_copy(deep=True, update={"voice_library": voice_library})
    narrator_names = {n.lower() for n in cast.narrator.names}
    cast.narrator = source.narrator.model_copy(deep=True, update={
        "names": _unique([*cast.narrator.names, *source.narrator.names]),
        "description": source.narrator.description or cast.narrator.description,
    })
    for incoming in source.characters:
        names = [incoming.name, *incoming.aliases]
        if narrator_names & {n.lower() for n in names}:
            continue
        match = next((c for c in (goes_by(cast, n) for n in names) if c), None)
        if match is None:
            cast.characters.append(incoming.model_copy(deep=True, update={"found_in": None}))
            continue
        match.aliases = _unique([*match.aliases, *names], exclude=match.name)
        match.description = incoming.description or match.description
        match.voice, match.sampling = incoming.voice, incoming.sampling.model_copy()
        match.base_effect, match.base_strength = incoming.base_effect, incoming.base_strength
    return cast


# Folds one character into another who is the same person: their names become the keeper's aliases and the entry goes away.
def merge_into(cast: Cast, name: str, keeper_name: str) -> Cast:
    if not keeper_name or keeper_name == name:
        raise ValueError(f"Pick another character to merge {name} into.")
    cast = cast.model_copy(deep=True)
    merged, keeper = _character(cast, name), _character(cast, keeper_name)
    keeper.aliases = _unique([*keeper.aliases, merged.name, *merged.aliases], exclude=keeper.name)
    cast.characters.remove(merged)
    return cast
