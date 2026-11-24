from story_speak.core.schema import Chunk, ChunkPart, Delivery
from story_speak.web.views import paginate, sample_chunk, word_diff


def chunk(speaker: str, delivery: Delivery, text: str) -> Chunk:
    return Chunk(id="p0s0.0", paragraph=0, speaker=speaker, delivery=delivery, kind="narration" if speaker == "narrator" else "dialogue",
                 parts=[ChunkPart(span_id="p0s0", text=text)], pause_after=0.4)


def test_word_diff_marks_removed_words_on_the_left_and_added_on_the_right():
    left, right = word_diff("since we are 10", "since we were 10")

    assert ("removed", "are") in left and ("added", "were") in right
    assert ("same", "since we") in left and ("same", "10") in right


def test_pages_outside_the_range_land_on_the_nearest_real_page():
    items = list(range(45))

    assert (paginate(items, 99).number, paginate(items, 99).count, len(paginate(items, 99).items)) == (2, 2, 5)
    assert paginate(items, "abc").number == 1
    assert paginate(items, 0).number == 1
    assert paginate([], 3).number == 1


def test_sample_line_prefers_the_requested_delivery_at_a_listenable_length():
    chunks = [
        chunk("Holmes", "neutral", "It came by the last post. Read it aloud, Watson, and tell me what you make of it."),
        chunk("Holmes", "amused", "Ha."),
        chunk("Holmes", "amused", "You see, but you do not observe, and you know it, don't you?"),
        chunk("narrator", "neutral", "I took the note and held it to the lamp."),
    ]

    assert sample_chunk(chunks, "Holmes", "amused", "dialogue") == 2
    assert sample_chunk(chunks, "Holmes", "flirty", "dialogue") == 0
    assert sample_chunk(chunks, "Lestrade", "neutral", "dialogue") is None
    assert sample_chunk(chunks, "narrator", "neutral", "dialogue") is None
