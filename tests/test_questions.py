from story_speak.cast.questions import Asker
from story_speak.core.schema import Option, SpanData, SpanQuestion
from story_speak.core.store import Story


def scripted(*replies):
    remaining = list(replies)
    return lambda timeout: remaining.pop(0) if remaining else None


def span_question(options: list[Option], default: str) -> SpanQuestion:
    return SpanQuestion(
        id="span:p1s0",
        title="Who says this?",
        context="",
        options=options,
        default=default,
        data=SpanData(paragraph=1, span="p1s0", speakers=["narrator", "Holmes"]),
    )


def test_unanswered_question_takes_default_and_stays_open_for_review(tmp_path):
    story = Story(tmp_path)
    question = span_question([Option(key="1", label="narrator"), Option(key="2", label="Holmes")], "1")

    away = Asker(story, timeout=5, read_line=scripted(None), interactive=True)
    assert away.ask(question, lambda answer: answer.choice) == "1"
    assert [q.id for q in story.open_questions()] == ["span:p1s0"]

    reviewer = Asker(story, timeout=None, read_line=scripted("2"), interactive=True)
    assert reviewer.ask(story.open_questions()[0], lambda answer: answer.choice) == "2"
    assert story.open_questions() == []


def test_invalid_choices_and_rejected_answers_are_asked_again(tmp_path):
    question = span_question([Option(key="k", label="keep"), Option(key="e", label="rewrite", input="line")], "k")

    def resolve(answer):
        if not answer.text:
            raise ValueError("The rewrite is empty.")
        return answer.text

    asker = Asker(Story(tmp_path), timeout=5, read_line=scripted("x", "e", "", "e", "She ducked."), interactive=True)

    assert asker.ask(question, resolve) == "She ducked."
