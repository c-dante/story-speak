from story_speak.cast.attribution import assign_speaker
from story_speak.core.schema import AttributedParagraph, SegmentedParagraph
from story_speak.cast.speakers import classify, speaker_prompt


class FirstChoiceBias:
    """Prefers whatever is listed first, and Holmes a little over everyone else."""

    def __init__(self):
        self.prompts = []

    def probabilities(self, system, prompt, letters):
        self.prompts.append(prompt)
        listed = [line.split(". ", 1)[1] for line in prompt.splitlines() if line[:2] in {f"{l}." for l in letters}]
        raw = [0.6 if i == 0 else 0.4 for i in range(len(letters))]
        raw = [p + (0.1 if name.startswith("Holmes") else 0.0) for p, name in zip(raw, listed)]
        return [p / sum(raw) for p in raw]


def span(span_id: str, kind: str, text: str, speaker: str = "narrator") -> dict:
    return {"id": span_id, "kind": kind, "source": text, "text": text, "speaker": speaker, "delivery": "neutral",
            "action": "keep", "needs_review": False}


def test_asking_in_both_orders_cancels_position_bias():
    classifier = FirstChoiceBias()

    scores = classify(classifier, ["narrator", "Holmes"], lambda order: "\n".join(f"{l}. {o}" for l, o in zip("AB", order)))

    assert max(scores, key=lambda speaker: scores[speaker]) == "Holmes"
    assert abs(sum(scores.values()) - 1) < 1e-9
    assert len(classifier.prompts) == 2


def test_a_single_choice_needs_no_model_call():
    classifier = FirstChoiceBias()

    assert classify(classifier, ["Holmes"], lambda order: "") == {"Holmes": 1.0}
    assert classifier.prompts == []


def test_prompt_marks_the_line_and_labels_earlier_speakers():
    previous = [AttributedParagraph.model_validate({"paragraph": 5, "spans": [span("p5s0", "dialogue", "How many steps are there?")]})]
    paragraph = SegmentedParagraph.model_validate({"paragraph": 6, "text": "", "spans": [
        {"id": "p6s0", "kind": "narration", "text": "He smiled and said,"},
        {"id": "p6s1", "kind": "dialogue", "text": "Seventeen, because I have both seen and observed."},
    ]})

    prompt = speaker_prompt(previous, paragraph, "p6s1", "", ["Holmes", "narrator"], {"Holmes": "a consulting detective"})

    assert "[narrator, neutral] How many steps are there?" in prompt
    assert 'He smiled and said, >>"Seventeen, because I have both seen and observed."<<' in prompt
    assert "A. Holmes: a consulting detective\nB. narrator" in prompt


def test_low_confidence_speakers_are_flagged_for_review():
    row = AttributedParagraph.model_validate({"paragraph": 6, "spans": [span("p6s1", "dialogue", "Hi.")]})

    sure = assign_speaker(row, "p6s1", "Holmes", 0.92, threshold=0.75).spans[0]
    unsure = assign_speaker(row, "p6s1", "Holmes", 0.55, threshold=0.75).spans[0]

    assert (sure.speaker, sure.speaker_confidence, sure.needs_review) == ("Holmes", 0.92, False)
    assert unsure.needs_review is True
    assert row.spans[0].speaker == "narrator"
