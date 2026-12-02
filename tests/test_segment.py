from story_speak.text.segment import split_paragraphs, split_spans


def spans_of(paragraph):
    return [(s.kind, s.text) for s in split_spans(paragraph, 0)]


def test_interrupted_dialogue_alternates_with_attribution():
    spans = split_spans("“Hi,” she said, “how are you?”", 3)

    assert [(s.kind, s.text) for s in spans] == [
        ("dialogue", "Hi,"),
        ("narration", "she said,"),
        ("dialogue", "how are you?"),
    ]
    assert [s.id for s in spans] == ["p3s0", "p3s1", "p3s2"]


def test_unclosed_quote_runs_to_paragraph_end():
    assert spans_of('He turned. "Wait, I kept walking and the road went on') == [
        ("narration", "He turned."),
        ("dialogue", "Wait, I kept walking and the road went on"),
    ]


def test_punctuation_between_quotes_is_not_a_span():
    assert spans_of('"Run!" "Now!"') == [("dialogue", "Run!"), ("dialogue", "Now!")]


# Catches a scare-quoted term ("the so-called “league” of red-headed men") voiced as a line of dialogue mid-narration.
def test_quoted_term_stays_in_narration():
    assert spans_of('Notes on the so-called "league" of red-headed men. "Stop," she said. Call it "Case C".') == [
        ("narration", 'Notes on the so-called "league" of red-headed men.'),
        ("dialogue", "Stop,"),
        ("narration", 'she said. Call it "Case C".'),
    ]


# Catches a quoted term with American punctuation inside its closing quote read as a line, while a short line after
# a comma, or at the start of a sentence, stays dialogue.
def test_quoted_term_may_end_with_the_sentence_stop():
    assert spans_of('They treated the trip as a "holiday." He said, "Fine." "Stop." She left.') == [
        ("narration", 'They treated the trip as a "holiday." He said,'),
        ("dialogue", "Fine."),
        ("dialogue", "Stop."),
        ("narration", "She left."),
    ]


# Catches a short line broken off with a hyphen read as a quoted term and left in the narration, while a hyphen inside
# a term keeps it one.
def test_a_line_broken_off_with_a_hyphen_is_dialogue():
    assert spans_of('"You mean-" she looked to the doctor expectantly. "Wait--" A "half-life" later.') == [
        ("dialogue", "You mean-"),
        ("narration", "she looked to the doctor expectantly."),
        ("dialogue", "Wait--"),
        ("narration", 'A "half-life" later.'),
    ]


# Catches an inch mark (5'-4") opening a quote that swallows the rest of the paragraph as dialogue.
def test_inch_mark_is_not_a_quote():
    assert spans_of('The man stood 6\'-2", and he wore a mask. "I\'m 6\'2" in my boots," he said.') == [
        ("narration", 'The man stood 6\'-2", and he wore a mask.'),
        ("dialogue", 'I\'m 6\'2" in my boots,'),
        ("narration", "he said."),
    ]


def test_paragraphs_split_on_blank_lines_else_single_newlines():
    assert split_paragraphs("One\nline.\n\nTwo.\n") == ["One line.", "Two."]
    assert split_paragraphs("One.\nTwo.") == ["One.", "Two."]


# Catches a story written one paragraph per line, with a single blank line under its title, becoming one paragraph too
# large for the model's context.
def test_a_lone_blank_line_does_not_make_blank_lines_the_separator():
    lines = [
        '"Who is it at this hour of the night, and what could they possibly want with us?" she asked, setting down her cup.',
        "Holmes rose from his chair by the fire, crossed to the window and drew the curtain aside to look down at the street.",
        '"A client, Watson, and a desperate one, unless I am very much mistaken about the state of that cab," he said quietly.',
        "I opened the door to find a young woman in a grey travelling cloak, her face pale and her hands trembling on the rail.",
    ]

    assert split_paragraphs("The Client\n\n" + "\n".join(lines)) == ["The Client", *lines]


HARD_WRAPPED = """\
     "Wedlock suits you," Holmes remarked when he saw me come into the
room.
"I think, Watson, that you have put on seven and a half pounds since I
saw you."
"Seven!" I answered.
He settled back into his armchair.

     A few minutes later, Holmes rose and stood before the fire, looking
at me in his singular introspective fashion.  By this time, I had begun
to recover and, when I saw his look, I cried, "My dear Holmes!  What is
it?"
But before I could ask again, he had already begun.
"It is simplicity itself!" he said.  "My eyes tell me that on the inside
of your left shoe the leather is scored by six cuts!"
We both sat in silence for several minutes, absorbing this information.
Finally, I said, "And what do you deduce from that?"
"""


# Catches a hard-wrapped text whose paragraphs are separated by single line breaks being merged into one paragraph per
# blank-line block, which gives one span of narration to several speakers' lines.
def test_hard_wrapped_text_ends_a_paragraph_where_the_next_word_would_have_fit():
    assert split_paragraphs(HARD_WRAPPED) == [
        '"Wedlock suits you," Holmes remarked when he saw me come into the room.',
        '"I think, Watson, that you have put on seven and a half pounds since I saw you."',
        '"Seven!" I answered.',
        "He settled back into his armchair.",
        "A few minutes later, Holmes rose and stood before the fire, looking at me in his singular introspective "
        'fashion. By this time, I had begun to recover and, when I saw his look, I cried, "My dear Holmes! What is it?"',
        "But before I could ask again, he had already begun.",
        '"It is simplicity itself!" he said. "My eyes tell me that on the inside of your left shoe the leather is scored by six cuts!"',
        'We both sat in silence for several minutes, absorbing this information. Finally, I said, "And what do you deduce from that?"',
    ]


REFLOWED = (
    '     "What\'s the matter?"\n'
    "     Holmes was practically tearing the letter out of my hands, so\n"
    'I said, "Here, I\'ll let you read it for yourself!" and gave up the\n'
    "envelope.\n"
    '     "Ha!  Guess what!?!"  He was bubbling over with enthusiasm.  \n'
    '"The King is coming!  He actually wrote the letter\n'
    'himself and it says he will call tonight!"  There was a\n'
    "moment's silence.  Her face first registered surprise, then\n"
    "disappointment, and then, after several more moments, she quietly \n"
    'handed the tray back to me.  "The doctor wants his tea,"\n'
    "she said.\n"
)


# Catches a hand-reflowed line that stops short mid-sentence, or one whose trailing sentence gap shows it was wrapped,
# being taken for the end of a paragraph, which strands half a sentence and breaks its quotes.
def test_a_short_line_only_ends_a_paragraph_at_the_end_of_a_sentence():
    assert split_paragraphs(REFLOWED) == [
        '"What\'s the matter?"',
        'Holmes was practically tearing the letter out of my hands, so I said, "Here, I\'ll let you read it for yourself!" and gave up the envelope.',
        '"Ha! Guess what!?!" He was bubbling over with enthusiasm. "The King is coming! He actually wrote the letter '
        'himself and it says he will call tonight!" There was a moment\'s silence. Her face first registered surprise, then '
        'disappointment, and then, after several more moments, she quietly handed the tray back to me. "The doctor wants his tea," she said.',
    ]


# Catches a title with no full stop being joined to the text below it now that short lines need to end a sentence, or a
# line cut off by a dash being run into the next.
def test_a_title_or_a_broken_off_line_still_ends_its_paragraph():
    wrapped = "He looked up at the sky and saw that it had started to rain on\nthe road and on the fields, and he thought of going back up to\nthe house.\n"
    titled = f"CHAPTER ONE\n{wrapped}The Long Road\n{wrapped}" + '"But I--"\n' + wrapped

    assert split_paragraphs(titled)[:2] == ["CHAPTER ONE", " ".join(wrapped.split())]
    assert split_paragraphs(titled)[2] == "The Long Road"
    assert split_paragraphs(titled)[4] == '"But I--"'


LETTER_SET_OFF = (
    "     It was almost dark when I returned.  I felt as if someone, a\n"
    "cabman--or, perhaps, a whole regiment--had trodden on me.  I was\n"
    "still wearing my wet overcoat.  I felt my way into the sitting-room,\n"
    "lit the lamp by the window, changed into a dressing-gown and\n"
    "slippers and went over to the fire.  There was a note on the mantel\n"
    "from my friend: \n"
    "      \n"
    '          "Watson, \n'
    "               You were out, so I did not wait for you. \n"
    "          Gone to Kensington.  Should be back before\n"
    "          ten. \n"
    '                                        S. H." \n'
    "      \n"
    "     My watch said it was after seven.  I should be hungry, but\n"
    "I wasn't; tired, but not hungry.  Nevertheless, I took a couple\n"
    "of biscuits and munched on them as I went over to look at the\n"
    "street, quiet and empty under a rising moon.  I envied its\n"
    "serenity... \n"
)


# Catches a set-off letter, all of it indented, splitting at every line, which strands its opening and closing quotes
# in separate paragraphs so no span of it is read as one quote.
def test_a_set_off_passage_with_every_line_indented_stays_one_paragraph():
    assert split_paragraphs(LETTER_SET_OFF) == [
        "It was almost dark when I returned. I felt as if someone, a cabman--or, perhaps, a whole regiment--had trodden "
        "on me. I was still wearing my wet overcoat. I felt my way into the sitting-room, lit the lamp by the window, "
        "changed into a dressing-gown and slippers and went over to the fire. There was a note on the mantel from my friend:",
        '"Watson, You were out, so I did not wait for you. Gone to Kensington. Should be back before ten. S. H."',
        "My watch said it was after seven. I should be hungry, but I wasn't; tired, but not hungry. Nevertheless, I "
        "took a couple of biscuits and munched on them as I went over to look at the street, quiet and empty under a "
        "rising moon. I envied its serenity...",
    ]


# Catches one-paragraph-per-line text being taken for hard-wrapped and its long lines joined.
def test_text_with_a_paragraph_per_line_keeps_every_line():
    lines = [f"Line {n} says something long enough to look like it might have been wrapped by a tool." for n in range(12)]
    assert split_paragraphs("\n".join(lines)) == lines
