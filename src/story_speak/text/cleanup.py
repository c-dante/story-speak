import re
from collections import Counter

from story_speak.core.schema import CleanOptions
from story_speak.text.segment import split_spans

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_SINGLE_QUOTED_DIALOGUE_RE = re.compile(r"(?:^|[\s,:;(])['‘][A-Z][^'‘’]*?[,.!?]['’](?=\s|$)")
_DOUBLE_QUOTED_RE = re.compile(r'("[^"]*")')
_SINGLE_QUOTE_PAIR_RE = re.compile(r"(?<![^\s(:;,—-])['‘](?=\S)(.+?)(?<=[.,!?…-])['’](?=\s|$|[)\].,;:!?—-])")
_BRACKETED_THOUGHT_RE = re.compile(r"<(?=\S)([^<>]+?)(?<=\S)>")
_GARBLED_APOSTROPHE_RE = re.compile(r"(?<=[A-Za-z])\?(?=[A-Za-z])")
_LINE_END = ",.!?…—-"
_AFTER_LINE = ")].,;:—-"
LOST_QUOTES = "dialogue lost its quotes"
MIN_LENGTH_RATIO = 0.6
MAX_LENGTH_RATIO = 1.6

CLEAN_SYSTEM = """You copy-edit fiction, often machine-translated, so it reads naturally when narrated aloud.
Rewrite the current paragraph:
- Fix grammar, tense and awkward phrasing. Keep the point of view, the tone, and every event, detail and name. Do not add, explain or summarize.
- Keep numbers and measurements exactly as written ("1.5m", "10 years").
- Put every line of spoken dialogue in straight double quotes ("..."), whatever the source uses: single quotes, dashes, guillemets, or no marks at all. Convert every single-quoted line, and never remove quotes from dialogue. Apostrophes stay apostrophes.
- Write feet and inch marks as words ("6'7"" becomes "6 feet 7 inches") so they never collide with quotation marks.
- Make everything speakable: letter-by-letter or stretched spellings become short stammers ("w.h.a.t" becomes "wh-what", "Nooooooo" becomes "Nooo"), texting shorthand becomes words ("u" becomes "you"), and words in capitals for emphasis become normal case.
{extra_rules}- Return a list of paragraphs. Usually one; split only where a different character starts speaking.
The previous paragraph is context only; do not repeat it."""

CLEAN_SCHEMA = {
    "type": "object",
    "properties": {"paragraphs": {"type": "array", "items": {"type": "string"}}},
    "required": ["paragraphs"],
    "additionalProperties": False,
}


TONE_EXCLAMATIONS_RULE = """- This author ends most sentences with "!" out of habit, which makes a narrator shout every line. Keep "!" only where someone is really shouting, calling out, alarmed or astonished. End every other sentence with a period, or a question mark if it asks. Change only the punctuation, never the words.
"""


# The clean prompt's instructions, with the rules this story's options add.
def clean_system(options: CleanOptions) -> str:
    return CLEAN_SYSTEM.format(extra_rules=TONE_EXCLAMATIONS_RULE if options.tone_exclamations else "")


# Marks every line a character says or thinks with double quotes, so segment makes it dialogue: quotes that came
# through as "?", <bracketed> thoughts, then 'single-quoted' lines.
def quote_dialogue(text: str) -> str:
    return convert_single_quotes(_BRACKETED_THOUGHT_RE.sub(r'"\1"', repair_question_mark_quotes(text)))


# Curly quotes and apostrophes that came through as "?" when the story was saved without them: a "?" between letters is
# an apostrophe (can?t), and one just before a word opens a line. The line closes at the last "?" after closing
# punctuation (knees?? is a question, then its quote) before the next line opens, so an emphatic "??" or "!?" inside it
# stays. Any other "?" is a question mark. The quotes are only repaired when every line that opens has a close, so a
# paragraph that doesn't fit is left for the model as it was.
def repair_question_mark_quotes(text: str) -> str:
    text = _GARBLED_APOSTROPHE_RE.sub("'", text)
    marks = [i for i, char in enumerate(text) if char == "?"]
    before = lambda i: text[i - 1] if i else " "
    after = lambda i: text[i + 1] if i + 1 < len(text) else " "
    opens = [i for i in marks if (before(i).isspace() or before(i) == "(") and after(i).isalnum()]
    closes = [i for i in marks if before(i) in _LINE_END and (after(i).isspace() or after(i) in _AFTER_LINE)]
    if not opens:
        return text
    repaired = list(text)
    for start, end in zip(opens, [*opens[1:], len(text)]):
        close = max((i for i in closes if start < i < end), default=None)
        if close is None:
            return text
        repaired[start] = repaired[close] = '"'
    return "".join(repaired)


# Turns 'single-quoted' dialogue into "double-quoted" outside existing double quotes, leaving apostrophes alone.
def convert_single_quotes(text: str) -> str:
    parts = _DOUBLE_QUOTED_RE.split(text)
    return "".join(part if i % 2 else _SINGLE_QUOTE_PAIR_RE.sub(r'"\1"', part) for i, part in enumerate(parts))


def clean_prompt(text: str, previous: str) -> str:
    return f"Previous paragraph, context only:\n{previous or '(start of story)'}\n\nCurrent paragraph:\n{text}"


# Lists signs that a rewrite lost or invented content, for the reviewer to check.
def cleanup_problems(original: str, cleaned: list[str]) -> list[str]:
    text = " ".join(p.strip() for p in cleaned).strip()
    if not text:
        return ["no text returned"]

    problems = []
    before_numbers, after_numbers = Counter(_NUMBER_RE.findall(original)), Counter(_NUMBER_RE.findall(text))
    missing = [n for n, count in before_numbers.items() if after_numbers[n] < count]
    if missing:
        problems.append(f"numbers missing: {', '.join(missing)}")

    before, after = len(original.split()), len(text.split())
    if not MIN_LENGTH_RATIO * before <= after <= MAX_LENGTH_RATIO * before:
        problems.append(f"length changed from {before} to {after} words")

    if _SINGLE_QUOTED_DIALOGUE_RE.search(text):
        problems.append("dialogue still in single quotes")
    quoted_before, quoted_after = _quoted_count(original), _quoted_count(text)
    if quoted_after < quoted_before:
        problems.append(f"{LOST_QUOTES}: {quoted_before} quoted before, {quoted_after} after")
    return problems


def _quoted_count(text: str) -> int:
    return sum(1 for span in split_spans(text, 0) if span.kind == "dialogue")


def retry_prompt(text: str, previous: str, problems: list[str]) -> str:
    return f"{clean_prompt(text, previous)}\n\nYour last rewrite had these problems; fix them: {'; '.join(problems)}."
