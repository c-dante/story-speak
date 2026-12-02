import re

from story_speak.core.schema import Span, SpanKind

_BLANK_LINE_RE = re.compile(r"\n\s*\n")
_NEWLINE_RE = re.compile(r"\n")
_HAS_WORD_RE = re.compile(r"\w")
_CLOSING_QUOTE = {'"': '"', "“": "”"}
_LEADING_PUNCT = " ,;:.!?-—–"
_SPEECH_PUNCT_RE = re.compile(r"[.,;:!?…—–]|-\s*$")
_TERM_MAX_WORDS = 3
_INDENTED_RE = re.compile(r"^[ \t]+\S")
_MID_SENTENCE_RE = re.compile(r"[\w,;-]$")
_SENTENCE_END_RE = re.compile(r"""(?:[.!?…:][\"”'’)\]*]*|[-—–]+[\"”'’])$""")
WRAP_MAX_WIDTH = 100
WRAP_NEAR_WIDTH = 15
WRAP_MID_SENTENCE_SHARE = 0.1


# Splits a document into paragraphs: a hard-wrapped one where a line that ends a sentence stops short of the wrap width or
# the next line is indented, else on blank lines when at least half the breaks are blank, else on single newlines. In a hard-wrapped document, a block with every
# line indented past the margin is a set-off passage (a letter, a note, verse) and stays one paragraph.
def split_paragraphs(raw: str) -> list[str]:
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
    width = _wrap_width(lines)
    if width is None:
        blank_lines = len(_BLANK_LINE_RE.findall(raw))
        separator = _BLANK_LINE_RE if blank_lines and 2 * blank_lines >= len(lines) - 1 else _NEWLINE_RE
        return [" ".join(block.split()) for block in separator.split(raw) if block.strip()]
    margin = min(_indent(line) for line in lines)
    blocks = [[line for line in block.splitlines() if line.strip()] for block in _BLANK_LINE_RE.split(raw)]
    return [" ".join(" ".join(paragraph).split())
            for block in blocks if block
            for paragraph in ([block] if _set_off(block, margin) else _unwrap(block, width))]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _set_off(block: list[str], margin: int) -> bool:
    return len(block) > 1 and all(_indent(line) > margin for line in block)


# The width a text was hard-wrapped at, or None when it wasn't: wrapped lines often break mid-sentence close to one
# width of 100 characters or less, which lines holding a whole paragraph each don't.
def _wrap_width(lines: list[str]) -> int | None:
    if not lines:
        return None
    lengths = sorted(len(line) for line in lines)
    width = lengths[int(0.95 * (len(lengths) - 1))]
    broken = sum(1 for line in lines if len(line) >= width - WRAP_NEAR_WIDTH and _MID_SENTENCE_RE.search(line))
    return width if width <= WRAP_MAX_WIDTH and broken >= WRAP_MID_SENTENCE_SHARE * len(lines) else None


# Whether a line stops at the end of its paragraph: the next line's first word would have fit on it, and it finishes a
# sentence, or is a title. Hand-reflowed text stops short mid-sentence, and a trailing sentence gap means the wrap fell
# between two sentences of one paragraph.
def _ends_paragraph(line: str, next_line: str, width: int) -> bool:
    text = line.rstrip()
    if line.endswith("  ") or len(text) + 1 + len(next_line.split()[0]) > width:
        return False
    return bool(_SENTENCE_END_RE.search(text)) or text.strip().isupper() or text.strip().istitle()


# Groups a block's wrapped lines into paragraphs, ending one where a line does or before any indented line.
def _unwrap(lines: list[str], width: int) -> list[list[str]]:
    paragraphs: list[list[str]] = []
    for line in lines:
        if not paragraphs or _ends_paragraph(paragraphs[-1][-1], line, width) or _INDENTED_RE.match(line):
            paragraphs.append([])
        paragraphs[-1].append(line)
    return paragraphs


# A quoted term rather than a line: a few words with no punctuation and not broken off with a hyphen, as in genetic
# "keying" or a lab called "Lab C"; one opened right after a word may end with the sentence's own stop, as in a "mini-vacation."
def _is_quoted_term(quoted: str, before: str) -> bool:
    words = quoted.rstrip(".,") if before.rstrip()[-1:].isalnum() else quoted
    return len(quoted.split()) <= _TERM_MAX_WORDS and not _SPEECH_PUNCT_RE.search(words)


# Splits a paragraph into narration and dialogue spans at quotation marks; quoted terms stay in the narration and a
# straight quote after a digit is an inch mark (5'-4").
def split_spans(paragraph: str, paragraph_index: int) -> list[Span]:
    pieces: list[tuple[SpanKind, str]] = []
    start, opened, closer = 0, 0, None
    for i, char in enumerate(paragraph):
        if char == '"' and i > 0 and paragraph[i - 1].isdigit():
            continue
        if closer is None and char in _CLOSING_QUOTE:
            opened, closer = i, _CLOSING_QUOTE[char]
        elif closer is not None and char == closer:
            if not _is_quoted_term(paragraph[opened + 1:i], paragraph[:opened]):
                pieces.extend([("narration", paragraph[start:opened]), ("dialogue", paragraph[opened + 1:i])])
                start = i + 1
            closer = None
    if closer:
        pieces.extend([("narration", paragraph[start:opened]), ("dialogue", paragraph[opened + 1:])])
    else:
        pieces.append(("narration", paragraph[start:]))

    kept: list[tuple[SpanKind, str]] = [
        (kind, text.lstrip(_LEADING_PUNCT).rstrip()) for kind, text in pieces if _HAS_WORD_RE.search(text)
    ]
    return [Span(id=f"p{paragraph_index}s{n}", kind=kind, text=text) for n, (kind, text) in enumerate(kept)]
