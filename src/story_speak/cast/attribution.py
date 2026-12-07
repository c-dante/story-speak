import re
from collections.abc import Callable
from dataclasses import dataclass

from story_speak.core.schema import (
    ACTIONS,
    DELIVERIES,
    EVENT_TAGS,
    NARRATOR,
    UNKNOWN,
    AttributedParagraph,
    AttributedSpan,
    Cast,
    Character,
    Narrator,
    SegmentedParagraph,
    Span,
)

CONTEXT_PARAGRAPHS = 3

CAST_SYSTEM = """You read fiction and list the characters who speak aloud.
List only people who say something inside quotation marks in the excerpt. Skip anyone only talked about or remembered,
places, objects, animals that don't talk, groups, unnamed people ("a guy"), and the first-person narrator ("I").
One person per entry: never join names or things with "and".
- name: the fullest name the excerpt gives.
- aliases: {aliases}
- description: a few plain words on how they look, then a few on how they come across ("Tall, grey beard. Gruff, few
  words."); no story events or relationships.
- line: one thing they say in the excerpt, copied exactly from inside the quotation marks.
When a speaker is someone in "Characters found so far", use that exact name and put any new names for them in aliases.
narrator_name: the first-person narrator's name if the excerpt gives it, otherwise ""."""

ATTRIBUTE_SYSTEM = f"""You prepare fiction for a multi-voice audiobook. The current paragraph is split into numbered spans: dialogue spans are the words inside quotation marks, narration spans are everything else.

Return one entry for every span:
- speaker: for dialogue, who says it, using a cast name. Use "{NARRATOR}" for narration and for dialogue spoken by a first-person narrator. Use "{UNKNOWN}" only when the text gives no way to tell.
- delivery: how the span should sound, one of {", ".join(DELIVERIES)}. Take it from dialogue tags and actions ("he snapped" -> angry, "she asked, puzzled" -> curious, "she murmured softly" -> tender, "she purred" -> flirty, "he ordered" -> commanding); otherwise neutral.
- tags: for dialogue only, sounds the speaker makes right before speaking the span, only when the text describes them (a sigh, a laugh, a gasp). Narration always has no tags. Usually empty.
- action: for narration only. "drop" when the span only attributes speech ("she said", "he whispered softly", "asked Tom"); move what it tells you into the dialogue's speaker and delivery. "rewrite" when it mixes attribution with something worth hearing ("she said, slamming the door" -> "She slammed the door."). Otherwise "keep". Dialogue is always "keep".
- rewrite: the rewritten narration when action is "rewrite", otherwise "".

A name inside the quotes is usually the person being spoken to, not the speaker. Use the previous paragraphs to follow who is talking in back-and-forth dialogue."""


def strict_object(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def cast_schema(list_limits: dict | None = None, name_limits: dict | None = None) -> dict:
    alias = {"type": "string", **(name_limits or {})}
    return strict_object(
        {
            "characters": {
                "type": "array",
                "items": strict_object(
                    {
                        "name": {"type": "string"},
                        "aliases": {"type": "array", "items": alias, **(list_limits or {})},
                        "description": {"type": "string"},
                        "line": {"type": "string"},
                    }
                ),
            },
            "narrator_name": {"type": "string"},
        }
    )


def attribute_schema(span_ids: list[str], speakers: list[str]) -> dict:
    span = strict_object(
        {
            "id": {"type": "string", "enum": span_ids},
            "speaker": {"type": "string", "enum": speakers},
            "delivery": {"type": "string", "enum": DELIVERIES},
            "tags": {"type": "array", "items": {"type": "string", "enum": EVENT_TAGS}},
            "action": {"type": "string", "enum": ACTIONS},
            "rewrite": {"type": "string"},
        }
    )
    return strict_object({"spans": {"type": "array", "items": span}})


def _plain_words(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())


# Keeps the characters whose quoted line is in the excerpt's dialogue, so people only talked about never join the cast,
# each with the paragraph that line is in.
def speaking_characters(found: list[dict], window: list[SegmentedParagraph]) -> list[dict]:
    spoken = [(row.paragraph, _plain_words(s.text)) for row in window for s in row.spans if s.kind == "dialogue"]
    kept = []
    for character in found:
        line = _plain_words(character["line"])
        paragraph = next((p for p, text in spoken if line and line in text), None)
        if paragraph is not None:
            kept.append(character | {"paragraph": paragraph})
    return kept


# One cast window's request: the characters earlier windows found, so the same person keeps one name, then the excerpt.
def cast_prompt(excerpt: str, known: list[Character]) -> str:
    lines = [f"- {c.name}{f' (also {", ".join(c.aliases)})' if c.aliases else ''}: {c.description}" for c in known]
    found = "Characters found so far:\n" + "\n".join(lines) + "\n\n" if known else ""
    return f"{found}Excerpt:\n\n{excerpt}"


# The first person of a joined name ("Steve and the chemistry set" -> "Steve"); a name never holds two.
def _first_person(name: str) -> str:
    return re.split(r"\s+(?:and|&)\s+", name.strip(), maxsplit=1, flags=re.IGNORECASE)[0]


# Combines the characters found in separate windows: the same name found again adds its aliases. Characters that only
# share an alias stay apart, to merge by hand on the Cast tab.
def merge_cast(found: list[dict]) -> list[Character]:
    merged: dict[str, Character] = {}
    for character in found:
        names = [n.strip() for n in [_first_person(character["name"]), *character["aliases"]] if n.strip()]
        names = list(dict.fromkeys(n for n in names if n == _first_person(n)))
        if not names:
            continue
        entry = merged.setdefault(names[0].lower(), Character(name=names[0], description=character["description"].strip(),
                                                             found_in=character.get("paragraph")))
        known = {entry.name.lower(), *(a.lower() for a in entry.aliases)}
        entry.aliases += [n for n in names[1:] if n.lower() not in known]
        entry.description = entry.description or character["description"].strip()
    return list(merged.values())


ALIAS_MAX_WORDS = 4
ALIAS_MAX_TOTAL = 8
ALIAS_MIN_MENTIONS = 2


def _mentions(alias: str, story_text: str) -> int:
    return len(re.findall(rf"(?<!\w){re.escape(alias)}(?!\w)", story_text, re.IGNORECASE))


# Keeps the short aliases the whole story uses more than once, most used first; a window alone can't judge that.
def recurring_aliases(characters: list[Character], story_text: str) -> list[Character]:
    text = " ".join(story_text.split())
    tidied = []
    for character in characters:
        short = [a for a in character.aliases if len(a.split()) <= ALIAS_MAX_WORDS]
        mentions = {alias: _mentions(alias, text) for alias in short}
        recurring = sorted((a for a in short if mentions[a] >= ALIAS_MIN_MENTIONS), key=lambda a: -mentions[a])
        tidied.append(character.model_copy(update={"aliases": recurring[:ALIAS_MAX_TOTAL]}))
    return tidied


# One way to run the cast pass: what the model is told, what its output may be, and the clean-up after merging.
@dataclass(frozen=True)
class CastStyle:
    system: str
    schema: dict
    tidy: Callable[[list[Character], str], list[Character]]


DEFAULT_CAST_STYLE = "loose"
CAST_STYLES = {
    "loose": CastStyle(
        CAST_SYSTEM.format(aliases="other names or nicknames used for the same person, maximum 5."),
        cast_schema(),
        lambda characters, story_text: characters,
    ),
    "strict": CastStyle(
        CAST_SYSTEM.format(
            aliases="other names or nicknames used for the same person, maximum 5. "
            "Not terms of endearment, insults or descriptions (honey, sweetheart, the old man)."
        ),
        cast_schema({"maxItems": 5}, {"maxLength": 40}),
        recurring_aliases,
    ),
}


_PLACEHOLDER_NARRATOR_NAMES = {"narrator", "the narrator", "i", "me", "unnamed", "unknown", "none", "n/a"}


# Builds the cast with an unnamed narrator; who the narrator is gets asked, never guessed (see narrator_candidates).
def build_cast(found: list[dict], voice_library: str, style: CastStyle = CAST_STYLES[DEFAULT_CAST_STYLE], story_text: str = "") -> Cast:
    characters = [c for c in style.tidy(merge_cast(found), story_text) if c.name.lower() not in _PLACEHOLDER_NARRATOR_NAMES]
    return Cast(voice_library=voice_library, narrator=Narrator(), characters=characters)


# The names the excerpts gave the first-person narrator, most often given first, with how many excerpts gave each.
def narrator_candidates(narrator_names: list[str]) -> list[tuple[str, int]]:
    counts: dict[str, tuple[str, int]] = {}
    for name in (n.strip() for n in narrator_names):
        if name and name.lower() not in _PLACEHOLDER_NARRATOR_NAMES:
            spelling, count = counts.get(name.lower(), (name, 0))
            counts[name.lower()] = (spelling, count + 1)
    return sorted(counts.values(), key=lambda pair: -pair[1])


def speaker_lookup(cast: Cast) -> dict[str, str]:
    lookup = {NARRATOR: NARRATOR, UNKNOWN: UNKNOWN}
    for name in cast.narrator.names:
        lookup[name.lower()] = NARRATOR
    for character in cast.characters:
        for name in [character.name, *character.aliases]:
            lookup[name.strip().lower()] = character.name
    return lookup


def describe_cast(cast: Cast) -> str:
    names = f", also called {', '.join(cast.narrator.names)}" if cast.narrator.names else ""
    who = f": {cast.narrator.description}" if cast.narrator.description else ""
    lines = [f'- {NARRATOR}: the first-person narrator ("I"){names}{who}']
    for character in cast.characters:
        aliases = f" (also: {', '.join(character.aliases)})" if character.aliases else ""
        lines.append(f"- {character.name}{aliases}: {character.description}")
    return "\n".join(lines)


def describe_attributed(paragraph: AttributedParagraph) -> str:
    return "\n".join(f"[{s.speaker}, {s.delivery}] {s.text}" for s in paragraph.spans if s.action != "drop")


def attribute_prompt(paragraph: SegmentedParagraph, previous: list[AttributedParagraph], next_text: str, cast: Cast) -> str:
    spans = "\n".join(f"{s.id} ({s.kind}): {s.text}" for s in paragraph.spans)
    context = "\n\n".join(describe_attributed(p) for p in previous) or "(start of story)"
    return (
        f"Cast:\n{describe_cast(cast)}\n\n"
        f"Previous paragraphs:\n{context}\n\n"
        f"Next paragraph, for context only:\n{next_text or '(end of story)'}\n\n"
        f"Current paragraph spans:\n{spans}"
    )


def narration_only_labels(paragraph: SegmentedParagraph) -> list[dict]:
    return [
        {"id": s.id, "speaker": NARRATOR, "delivery": "neutral", "tags": [], "action": "keep", "rewrite": ""}
        for s in paragraph.spans
    ]


PRONOUN = "<pronoun>"
_PRONOUNS = {"he", "she", "they"}
SPEECH_VERBS = (
    r"(?:said|says|asked|asks|replied|answered|whispered|shouted|yelled|screamed|shrieked|cried|exclaimed|muttered|"
    r"murmured|called|added|teased|continued|laughed|sighed|snapped|mentioned|announced|gasped|told|began|insisted|"
    r"admitted|agreed|giggled|chuckled|snickered|groaned|growled|demanded|joked|suggested|stammered|breathed|spoke|"
    r"interrupted|explained|responded|remarked|observed|retorted|declared|repeated|pleaded|warned|wondered|stated|"
    r"noted|offered|urged|protested|objected|blurted)"
)
_SOUND_VERBS = {
    "laughed": "[laugh]", "giggled": "[chuckle]", "chuckled": "[chuckle]", "snickered": "[chuckle]", "sighed": "[sigh]",
    "gasped": "[gasp]", "groaned": "[groan]",
}
_SOUND_RE = re.compile(rf"\b(?:{'|'.join(_SOUND_VERBS)})\b")
_WHO = r"(?P<who>[Ii]|[Hh]e|[Ss]he|[Tt]hey|[A-Z][a-z]+(?: [A-Z][a-z]+)?)"
_OBJECT = r"(?:\s+(?:to\s+)?(?:me|him|her|them|us))?"
_ADVERB = r"(?:\s+\w+ly)?"
_TRAIL = r"[\s,.:;!?—–-]*$"
_LEAD = r"(?:(?:[A-Z][a-z]+,|[Tt]hen|[Aa]nd|[Ss]o|[Nn]ow|[Bb]ut|[Ff]inally|[Aa]t last),?\s+)*"
_TAG_RE = re.compile(rf"^{_LEAD}{_WHO}{_ADVERB}\s+{SPEECH_VERBS}{_OBJECT}{_ADVERB}{_TRAIL}")
_INVERTED_TAG_RE = re.compile(rf"^{_LEAD}{SPEECH_VERBS}\s+{_WHO}{_TRAIL}")
_ACTION_TAG_RE = re.compile(rf"^{_LEAD}{_WHO}\s+(?P<action>[^,]+?),?\s+and\s+{SPEECH_VERBS}{_OBJECT}{_ADVERB}{_TRAIL}")
_COLON_TAG_RE = re.compile(rf"^{_LEAD}{_WHO}{_ADVERB}\s+{SPEECH_VERBS}\b[^:\"“]*:\s*$")
_SENTENCE_GAP_RE =re.compile(r"(?:(?<=[.!?…])|(?<=[.!?…][\"”’']))\s+")
_LEADS_IN = (":", ",")


def _speaker_of(who: str, lookup: dict[str, str]) -> str | None:
    if who.lower() == "i":
        return NARRATOR
    if who.lower() in _PRONOUNS:
        return PRONOUN
    return lookup.get(who.lower()) or lookup.get(who.split()[-1].lower())


def _attributed_dialogue(spans: list[Span], index: int) -> list[str]:
    before = spans[index - 1] if index > 0 and spans[index - 1].kind == "dialogue" else None
    after = spans[index + 1] if index + 1 < len(spans) and spans[index + 1].kind == "dialogue" else None
    text = spans[index].text.rstrip()
    if after and text.endswith(":"):
        return [after.id]
    if after and text.endswith(","):
        return [after.id, *([before.id] if before and before.text.rstrip().endswith(",") else [])]
    return [s.id for s in (before or after,) if s]


# A speech tag in narration: the whole of it, or its last sentence when it leads into the quote after it ("He sat down.
# Then Holmes said:"). One ending in a colon may say how it's spoken ("she spoke in a warm, calm voice:"); that goes
# with it. Gives the match, whether it is a bare tag, and the narration before it.
def _read_tag(text: str, leads_into_quote: bool) -> tuple[re.Match, bool, str] | None:
    *head, tail = _SENTENCE_GAP_RE.split(text.strip()) if leads_into_quote else [text.strip()]
    tag = _TAG_RE.match(tail) or _INVERTED_TAG_RE.match(tail) or (_COLON_TAG_RE.match(tail) if leads_into_quote else None)
    match = tag or _ACTION_TAG_RE.match(tail)
    return (match, bool(tag), " ".join(head)) if match else None


def _tag_action(match: re.Match, tag: bool, head: str) -> tuple[str, str]:
    who = match.group("who")
    action = "" if tag else f"{who[0].upper()}{who[1:]} {match.group('action').strip(' ,')}."
    kept = " ".join(part for part in (head, action) if part)
    return ("rewrite", kept) if kept else ("drop", "")


def _leads_in(span: Span) -> bool:
    return span.kind == "narration" and span.text.rstrip().endswith(_LEADS_IN)


# Reads "I said," / "Holmes replied." / "He smiled and said," next to a quote: who spoke, and what to do with the tag.
# Narration ending in "said:" or "said," reaches across into the paragraph before or after when the quote is there, as
# in a story that sets "Then Holmes said:" on its own line. A sound in the tag ("Mary giggled.") becomes an event tag
# on the line, leading it when the tag comes first and trailing it otherwise, keyed by dialogue span id as the fields it sets.
def attribution_rules(
    paragraph: SegmentedParagraph, lookup: dict[str, str],
    before: SegmentedParagraph | None = None, after: SegmentedParagraph | None = None,
) -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, dict[str, list[str]]]]:
    speakers, actions, sounds = {}, {}, {}
    own = paragraph.spans
    lead = before.spans[-1] if before and before.spans and own and own[0].kind == "dialogue" and _leads_in(before.spans[-1]) else None
    follow = after.spans[0] if after and after.spans and own and _leads_in(own[-1]) and after.spans[0].kind == "dialogue" else None
    spans = [*([lead] if lead else []), *own, *([follow] if follow else [])]
    for index, span in enumerate(spans):
        if span.kind != "narration":
            continue
        quote_after = index + 1 < len(spans) and spans[index + 1].kind == "dialogue"
        read = _read_tag(span.text, quote_after and _leads_in(span))
        if not read:
            continue
        match, tag, head = read
        targets = _attributed_dialogue(spans, index)
        speaker = _speaker_of(match.group("who"), lookup)
        if not targets or not speaker:
            continue
        speakers.update({target: speaker for target in targets})
        actions[span.id] = _tag_action(match, tag, head)
        sound = _SOUND_RE.search(match.string, 0 if tag else match.end("action"))
        if sound:
            leads = quote_after and targets[0] == spans[index + 1].id
            sounds.setdefault(targets[0], {})["tags" if leads else "end_tags"] = [_SOUND_VERBS[sound.group()]]
    ids = {s.id for s in own}
    return ({k: v for k, v in speakers.items() if k in ids}, {k: v for k, v in actions.items() if k in ids},
            {k: v for k, v in sounds.items() if k in ids})


def _speaker_for_pronoun(model_speaker: str, lookup: dict[str, str]) -> str:
    if model_speaker not in (NARRATOR, UNKNOWN):
        return model_speaker
    characters = sorted(set(lookup.values()) - {NARRATOR, UNKNOWN})
    return characters[0] if len(characters) == 1 else UNKNOWN


TAG_MAX_WORDS = 6
_SPEECH_VERB_RE = re.compile(rf"\b{SPEECH_VERBS}\b", re.IGNORECASE)


# Whether narration is short enough, and about speaking enough, that the model may drop it without asking.
def looks_like_tag(text: str) -> bool:
    return len(text.split()) <= TAG_MAX_WORDS and bool(_SPEECH_VERB_RE.search(text))


def _resolve(span: Span, label: dict | None, lookup: dict[str, str], rule_speaker: str | None, rule_action) -> AttributedSpan:
    needs_review = label is None and not (rule_speaker or rule_action)
    label = label or {}
    delivery = label.get("delivery") if label.get("delivery") in DELIVERIES else "neutral"
    tags = [t for t in label.get("tags", []) if t in EVENT_TAGS] if span.kind == "dialogue" else []
    action, text, suggested = "keep", span.text, None

    if span.kind == "narration":
        speaker = NARRATOR
        rewrite = " ".join(label.get("rewrite", "").split())
        if rule_action:
            action, text = rule_action[0], rule_action[1] or span.text
        elif label.get("action") == "drop" and looks_like_tag(span.text):
            action = "drop"
        elif label.get("action") == "drop":
            suggested, needs_review = "", True
        elif label.get("action") == "rewrite" and rewrite and rewrite != span.text.strip():
            suggested, needs_review = rewrite, True
        elif label.get("action") == "rewrite" and not rewrite:
            needs_review = True
    else:
        speaker = lookup.get(label.get("speaker", "").strip().lower(), UNKNOWN)
        if rule_speaker == PRONOUN:
            speaker = _speaker_for_pronoun(speaker, lookup)
        elif rule_speaker:
            speaker = rule_speaker
        needs_review = needs_review or speaker == UNKNOWN

    return AttributedSpan.model_validate({
        "id": span.id, "kind": span.kind, "source": span.text, "text": text, "speaker": speaker,
        "delivery": delivery, "tags": tags, "action": action, "needs_review": needs_review, "suggested": suggested,
    })


# Sets a dialogue span's speaker from the classifier; anything below the confidence threshold goes to review.
def assign_speaker(row: AttributedParagraph, span_id: str, speaker: str, confidence: float, threshold: float) -> AttributedParagraph:
    update = {"speaker": speaker, "speaker_confidence": round(confidence, 3), "needs_review": confidence < threshold}
    spans = [s.model_copy(update=update) if s.id == span_id else s for s in row.spans]
    return row.model_copy(update={"spans": spans})


# Applies model labels to a segmented paragraph; explicit attribution in the text wins, anything doubtful is flagged, and
# the model's drops and rewrites of narration wait on the Script tab as suggestions, unless it's dropping a short speech tag.
def apply_labels(
    paragraph: SegmentedParagraph, labels: list[dict], lookup: dict[str, str],
    before: SegmentedParagraph | None = None, after: SegmentedParagraph | None = None,
) -> AttributedParagraph:
    by_id = {label["id"]: label for label in labels}
    speakers, actions, sounds = attribution_rules(paragraph, lookup, before, after)
    spans = [
        _resolve(span, by_id.get(span.id), lookup, speakers.get(span.id), actions.get(span.id)).model_copy(
            update=sounds.get(span.id, {}))
        for span in paragraph.spans
    ]
    return AttributedParagraph(paragraph=paragraph.paragraph, spans=spans)
