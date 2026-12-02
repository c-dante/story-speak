import re
from collections import Counter
from collections.abc import Callable

from story_speak.core.schema import AttributedParagraph, Chunk, ChunkPart, ChunkPlan, Delivery, SpanKind, TextPlan

_CLAUSE_RE = re.compile(r"(?<=[,;:])\s+")
_FEET_INCHES_RE = re.compile(r"(\d+)\s*'\s*(\d+)\s*(?:\"|'')")
_FEET_RE = re.compile(r"(\d+)'(?![\w'])")
_UNIT_NAMES = {"m": ("meter", "meters"), "s": ("second", "seconds"), "g": ("gram", "grams")}
_PLURAL_NUMBER_RE = re.compile(r"\b(\d+)'?s\b")
_UNITS_RE = re.compile(r"(\d+(?:\.\d+)?)(?:\s*([mg])|\s+(s))\b")
_NUMBER_WORD_POSSESSIVE_RE = re.compile(
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)'s\b"
)
_STRAY_QUOTE_PUNCT_RE = re.compile(r'"([?!])')
_TRAILING_CLAUSE_PUNCT_RE = re.compile(r"\s*[,;:—–-]+\s*$")


def _feet(n: str) -> str:
    return f"{n} {'foot' if n == '1' else 'feet'}"


def _inches(n: str) -> str:
    return f"{n} {'inch' if n == '1' else 'inches'}"


# Spells out unit abbreviations and feet/inch marks that NeMo would misread; "15s" is marked as a plural number.
def expand_units(text: str) -> str:
    text = _FEET_INCHES_RE.sub(lambda m: f"{_feet(m.group(1))} {_inches(m.group(2))}", text)
    text = _FEET_RE.sub(lambda m: _feet(m.group(1)), text)
    text = _PLURAL_NUMBER_RE.sub(r"\1's", text)
    return _UNITS_RE.sub(lambda m: f"{m.group(1)} {_unit(m.group(1), m.group(2) or m.group(3))}", text)


# Turns NeMo's "fifteen's" into "fifteens"; "one's" is left alone because it is usually the pronoun.
def pluralize_number_words(text: str) -> str:
    return _NUMBER_WORD_POSSESSIVE_RE.sub(lambda m: _plural(m.group(1)), text)


def _plural(word: str) -> str:
    if word.endswith("y"):
        return word[:-1] + "ies"
    if word.endswith(("x", "s")):
        return word + "es"
    return word + "s"


def _unit(number: str, abbreviation: str) -> str:
    singular, plural = _UNIT_NAMES[abbreviation]
    return singular if number == "1" else plural


_STAGE_SOUNDS = {
    "[laugh]": r"laugh(?:s|ing)?", "[chuckle]": r"chuckl(?:e|es|ing)|giggl(?:e|es|ing)", "[sigh]": r"sigh(?:s|ing)?",
    "[cough]": r"cough(?:s|ing)?", "[gasp]": r"gasp(?:s|ing)?", "[sniff]": r"sniff(?:s|ing|les?)?", "[groan]": r"groan(?:s|ing)?",
    "[clear throat]": r"clears? (?:his |her |their |my )?throat|throat clear(?:ing)?", "[shush]": r"shush(?:es|ing)?",
}
_SPOKEN_SOUNDS = {
    "[laugh]": r"ha(?:[\s-]+ha)+|(?:bw|mw|mu)?a?(?:ha){2,}h?|lol", "[chuckle]": r"heh(?:[\s-]+heh)+|hee(?:[\s-]+hee)+|he(?:h|he)+|tee-?hee",
    "[clear throat]": r"a-?hem|e-?hem", "[shush]": r"s+h{2,}", "[cough]": r"cough(?:[\s,]+cough)+|ko+ff",
    "[groan]": r"u+r?g+h+", "[sniff]": r"sniff(?:[\s,]+sniff)+",
}
_STAGE_RE = [(tag, re.compile(rf"[*(\[]\s*(?:{words})\s*[*)\]]", re.IGNORECASE)) for tag, words in _STAGE_SOUNDS.items()]
_SPOKEN_RE = [(tag, re.compile(rf"(?<![\w\-\[])(?:{words})(?![\w\-\]])[,!.]*", re.IGNORECASE)) for tag, words in _SPOKEN_SOUNDS.items()]
_SPACES_RE = re.compile(r"\s{2,}")
_REPEATED_TAG_RE = re.compile(r"(\[[^\]]+\])(?:\s*\1)+")


# Swaps written-out sounds in dialogue for Turbo's event tags: "Hahaha, stop!" → "[laugh] stop!", "*sigh*" → "[sigh]".
# Stage directions ("*laughs*", "(sighs)") and sounds spelled as speech ("heh heh", "ahem", "shhh", "ugh") both count;
# a word that is also ordinary speech ("I groan", "don't shush me") only counts as a stage direction.
def sound_tags(text: str) -> str:
    for tag, pattern in [*_STAGE_RE, *_SPOKEN_RE]:
        text = pattern.sub(f" {tag} ", text)
    return _REPEATED_TAG_RE.sub(r"\1", _SPACES_RE.sub(" ", text)).strip()


_STUTTER_RE = re.compile(r"(?<![\w-])((?:[A-Za-z]{1,3}-)+)([A-Za-z]+)\b")
_VOWELS = set("aeiouy")
_DRAWN_ONSET_RE = re.compile(r"\b([b-df-hj-np-tv-z])\1{2,}(?=[aeiouy])", re.IGNORECASE)
_DRAWN_BREATH_RE = re.compile(r"(?<=[aeiouy])h{3,}\b", re.IGNORECASE)
_JAMMED_DOTS_RE = re.compile(r"(?<=\w)(\.{2,}|…)(?=[A-Za-z])")


def _is_stutter(fragment: str, word: str) -> bool:
    fragment = fragment.lower()
    return word.lower().startswith(fragment) and (len(fragment) == 1 or not _VOWELS & set(fragment))


def _smooth_stutter(match: re.Match) -> str:
    fragments, word = match.group(1).split("-")[:-1], match.group(2)
    if not all(_is_stutter(f, word) for f in fragments):
        return match.group(0)
    return word[0].upper() + word[1:] if fragments[0][0].isupper() else word


# Speaks stuttered words whole, which TTS stumbles on: "H-how" → "How", "w-w-what" → "what". A fragment only counts when
# the word starts with it and it is one letter or has no vowels ("Wh-where"), so "T-shirt" and "re-read" stay. Drawn-out
# sounds shrink to one letter where they open a syllable or trail a breath ("Pppuh..Puhhh" → "Puh.. Puh"); "Zzz",
# "Brrr" and "Nooo" stay.
def smooth_stutters(text: str) -> str:
    text = _DRAWN_BREATH_RE.sub("h", _DRAWN_ONSET_RE.sub(r"\1", text))
    return _STUTTER_RE.sub(_smooth_stutter, _JAMMED_DOTS_RE.sub(r"\1 ", text))


_APPROX_TILDE_RE = re.compile(r"~\s*(?=\d)")
_ENDING_TILDE_RE = re.compile(r"(?<=\w)~+(?=\s+[A-Z\"“]|\s*$)")
_EMPHASIS_RE = re.compile(r"[~*]+")


# Drops symbols NeMo would read aloud ("Sure~" as "Sure tilde", "*really*" as "asterisk really asterisk"): a tilde before
# a number means about, one ending a sentence ("Sure~ It's fine") is its full stop, and any other tilde or asterisk is
# tone or emphasis. Runs after sound_tags, so "*sighs*" is a tag by then.
def drop_spoken_symbols(text: str) -> str:
    text = _ENDING_TILDE_RE.sub(".", _APPROX_TILDE_RE.sub("about ", text))
    return _SPACES_RE.sub(" ", _EMPHASIS_RE.sub("", text)).strip()


# Moves ? and ! back inside closing quotes after NeMo pushes them out.
def repair_quote_punctuation(text: str) -> str:
    return _STRAY_QUOTE_PUNCT_RE.sub(r'\1"', text)


# Splits text into sentences and verbalizes numbers, units and symbols with NeMo.
class SentenceNormalizer:
    def __init__(self):
        from nemo_text_processing.text_normalization.normalize import Normalizer

        self._normalizer = Normalizer(input_case="cased", lang="en")

    def __call__(self, text: str) -> list[str]:
        sentences = [
            pluralize_number_words(
                repair_quote_punctuation(
                    self._normalizer.normalize(expand_units(s), verbose=False, punct_post_process=True)
                )
            ).strip()
            for s in self._normalizer.split_text_into_sentences(drop_spoken_symbols(text))
        ]
        return [s for s in sentences if s]


# Groups pieces in order into runs whose space-joined text stays under max_chars; a single longer piece stands alone.
def _pack(pieces: list[ChunkPart], max_chars: int) -> list[list[ChunkPart]]:
    packed: list[list[ChunkPart]] = []
    current: list[ChunkPart] = []
    length = 0
    for piece in pieces:
        candidate = length + 1 + len(piece.text) if current else len(piece.text)
        if current and candidate > max_chars:
            packed.append(current)
            current, candidate = [], len(piece.text)
        current.append(piece)
        length = candidate
    if current:
        packed.append(current)
    return packed


# Joins neighbouring pieces of the same span into one part.
def _merge(pieces: list[ChunkPart]) -> list[ChunkPart]:
    merged: list[ChunkPart] = []
    for piece in pieces:
        if merged and merged[-1].span_id == piece.span_id:
            merged[-1] = ChunkPart(span_id=piece.span_id, text=f"{merged[-1].text} {piece.text}")
        else:
            merged.append(piece)
    return merged


# Splits a sentence longer than max_chars at clauses, then at words, keeping its span.
def _fit(sentence: ChunkPart, max_chars: int) -> list[ChunkPart]:
    if len(sentence.text) <= max_chars:
        return [sentence]
    clauses = _CLAUSE_RE.split(sentence.text)
    if len(clauses) == 1:
        pieces = [ChunkPart(span_id=sentence.span_id, text=word) for word in sentence.text.split()]
    else:
        pieces = [p for clause in clauses for p in _fit(ChunkPart(span_id=sentence.span_id, text=clause), max_chars)]
    return [_merge(group)[0] for group in _pack(pieces, max_chars)]


# Consecutive spoken spans with the same speaker, delivery and kind, as one sentence part per sentence; kind keeps a
# first-person narrator's quoted lines apart from their narration. Event tags lead the span's first sentence, end tags
# trail its last, and
# sounds written into dialogue become tags before normalizing (NeMo reads "*sighs*" as "asterisk sighs asterisk").
def _voice_runs(
    paragraph: AttributedParagraph, sentences: Callable[[str], list[str]]
) -> list[tuple[str, Delivery, SpanKind, list[ChunkPart]]]:
    runs: list[tuple[str, Delivery, SpanKind, list[ChunkPart]]] = []
    for span in paragraph.spans:
        if span.action == "drop":
            continue
        spoken = sentences(smooth_stutters(sound_tags(span.text)) if span.kind == "dialogue" else span.text)
        if not spoken:
            continue
        if span.tags:
            spoken[0] = f"{' '.join(span.tags)} {spoken[0]}"
        if span.end_tags:
            spoken[-1] = f"{spoken[-1]} {' '.join(span.end_tags)}"
        parts = [ChunkPart(span_id=span.id, text=sentence) for sentence in spoken]
        if runs and runs[-1][:3] == (span.speaker, span.delivery, span.kind):
            runs[-1][3].extend(parts)
        else:
            runs.append((span.speaker, span.delivery, span.kind, parts))
    return runs


# Ends a chunk with a full stop when it trails off at a comma; Turbo otherwise never stops generating.
def end_sentence(text: str) -> str:
    return _TRAILING_CLAUSE_PUNCT_RE.sub(".", text)


# Paragraphs whose chunks are missing or outdated: their script changed or went away since chunking, or the text plan
# changed (then every paragraph).
def paragraphs_to_chunk(previous: ChunkPlan | None, paragraphs: list[AttributedParagraph], plan: TextPlan) -> list[int]:
    current = {row.paragraph: row.fingerprint() for row in paragraphs}
    if previous is None or previous.text_plan != plan:
        return sorted(current)
    return sorted(p for p in current.keys() | previous.sources.keys() if previous.sources.get(p) != current.get(p))


# A plan with the `redo` paragraphs chunked afresh and every other paragraph's chunks kept from `previous`. The sentence
# splitter is only made when there's something to chunk, since loading the normalizer is slow.
def rechunk(
    previous: ChunkPlan | None, paragraphs: list[AttributedParagraph], redo: list[int],
    make_sentences: Callable[[], Callable[[str], list[str]]], plan: TextPlan,
    progress: Callable[[int, int], None] = lambda n, total: None,
) -> ChunkPlan:
    kept = [c for c in previous.chunks if c.paragraph not in redo] if previous and previous.text_plan == plan else []
    rows = [row for row in paragraphs if row.paragraph in redo]
    built = build_chunks(rows, make_sentences(), plan, progress) if rows else []
    return ChunkPlan(
        text_plan=plan, chunks=sorted([*kept, *built], key=lambda c: c.paragraph),
        sources={row.paragraph: row.fingerprint() for row in paragraphs},
    )


# Turns attributed paragraphs into TTS chunks under the plan's size, one voice per chunk, never crossing paragraphs;
# progress(n, total) is called before each paragraph.
def build_chunks(paragraphs: list[AttributedParagraph], sentences: Callable[[str], list[str]], plan: TextPlan,
                 progress: Callable[[int, int], None] = lambda n, total: None) -> list[Chunk]:
    chunks: list[Chunk] = []
    starts: Counter[str] = Counter()
    for n, paragraph in enumerate(paragraphs, 1):
        progress(n, len(paragraphs))
        first = len(chunks)
        for speaker, delivery, kind, sentence_parts in _voice_runs(paragraph, sentences):
            fitted = [piece for part in sentence_parts for piece in _fit(part, plan.max_chars)]
            for group in _pack(fitted, plan.max_chars):
                parts = _merge(group)
                parts[-1] = ChunkPart(span_id=parts[-1].span_id, text=end_sentence(parts[-1].text))
                chunk_id = f"{parts[0].span_id}.{starts[parts[0].span_id]}"
                starts[parts[0].span_id] += 1
                chunks.append(Chunk(
                    id=chunk_id, paragraph=paragraph.paragraph, speaker=speaker, delivery=delivery, kind=kind, parts=parts,
                    pause_after=plan.sentence_pause,
                ))
        if len(chunks) > first:
            chunks[-1].pause_after = plan.paragraph_pause
    return chunks
