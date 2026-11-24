from story_speak.text.cleanup import cleanup_problems, convert_single_quotes, quote_dialogue
from story_speak.text.segment import split_spans


# Catches a <bracketed> thought staying narration, read by the narrator with its brackets, instead of a line the
# thinker says; and a comparison like "a < b and c > d" being taken for one.
def test_bracketed_thoughts_become_quoted_lines_but_comparisons_stay():
    thought = quote_dialogue("<Is HE the man?  Can it BE?!?> But I kept the thought to myself.")

    assert thought == "\"Is HE the man?  Can it BE?!?\" But I kept the thought to myself."
    assert [s.kind for s in split_spans(thought, 0)] == ["dialogue", "narration"]
    assert quote_dialogue("If a < b and c > d, then 'stop,' he said.") == 'If a < b and c > d, then "stop," he said.'


# Catches curly quotes and apostrophes that came through as "?" staying broken for the model to guess at (it once cut a
# paragraph off at the first one), and real question marks, in narration or inside a line, being taken for quotes: an
# emphatic "??" mid-line once closed the quote early.
def test_quotes_and_apostrophes_garbled_into_question_marks_are_repaired():
    garbled = ("?You see, but you do not observe. You can?t deny that the distinction is clear,? he "
               "remarked. Then he had an idea. ?Watson, can you hold the lamp right there and steady it by "
               "resting your arm on the mantelpiece?? He leaned closer.")

    assert quote_dialogue(garbled) == (
        "\"You see, but you do not observe. You can't deny that the distinction is clear,\" he "
        "remarked. Then he had an idea. \"Watson, can you hold the lamp right there and steady it by "
        "resting your arm on the mantelpiece?\" He leaned closer.")
    assert quote_dialogue("?Why? I told you,? said Holmes. What did he want? I wondered.") == (
        '"Why? I told you," said Holmes. What did he want? I wondered.')
    assert quote_dialogue("?He took two cabs?? That's absurd!?") == "\"He took two cabs?? That's absurd!\""
    assert quote_dialogue("?Two cabs?? Fine,? he said. ?Why!?? I asked.") == (
        '"Two cabs?? Fine," he said. "Why!?" I asked.')
    assert quote_dialogue("What now? Nothing, he said.") == "What now? Nothing, he said."
    assert quote_dialogue("?Wait, he said, and left.") == "?Wait, he said, and left."


def test_single_quoted_dialogue_becomes_double_quoted_but_apostrophes_stay():
    assert convert_single_quotes("I said 'My dear Holmes, this is too much!' He laughed.") == (
        'I said "My dear Holmes, this is too much!" He laughed.'
    )
    assert convert_single_quotes("The clerk wrote '5'11',' and beside it 'or thereabouts.'") == (
        "The clerk wrote \"5'11',\" and beside it \"or thereabouts.\""
    )
    assert convert_single_quotes("The clients' room in the '80s, don't you think?") == (
        "The clients' room in the '80s, don't you think?"
    )
    assert convert_single_quotes("\"He said 'hi,' to me,\" she said.") == "\"He said 'hi,' to me,\" she said."


def test_faithful_rewrite_has_no_problems():
    original = "Holmes have not wrote to me since 3 weeks, so his letter from 3 weeks ago are the newest one!"
    cleaned = ["Holmes hasn't written to me in 3 weeks, so his letter from 3 weeks ago is the newest one!"]

    assert cleanup_problems(original, cleaned) == []


def test_dropped_numbers_and_large_length_changes_are_reported():
    original = "The King offered 1000 pounds for the photograph, and Holmes asked for 300 more in gold and notes."

    assert cleanup_problems(original, ["Holmes named his fee."]) == [
        "numbers missing: 1000, 300",
        "length changed from 18 to 4 words",
    ]
    assert cleanup_problems(original, []) == ["no text returned"]


def test_leftover_single_quotes_and_unquoted_dialogue_are_reported():
    assert cleanup_problems(
        "I cried 'My dear Holmes this is too much!' He replied, \"Is it?\"",
        ["I cried, 'My dear Holmes, this is too much!' He replied, \"Is it?\""],
    ) == ["dialogue still in single quotes"]

    assert cleanup_problems(
        '"I am at the door of Baker Street, I hope you will not be alarmed."',
        ["I am at the door of Baker Street. I hope you will not be alarmed."],
    ) == ["dialogue lost its quotes: 1 quoted before, 0 after"]


def test_number_spelled_out_once_of_two_occurrences_is_reported():
    original = "The cab came at 7, and the King arrived at 7 sharp!"

    assert cleanup_problems(original, ["The cab came at seven, and the King arrived at 7 sharp!"]) == [
        "numbers missing: 7"
    ]
