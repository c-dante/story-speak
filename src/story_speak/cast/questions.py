import os
import select
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from story_speak.core.schema import Answer, Option, Question, QuestionStatus, ReviewQuestion
from story_speak.core.store import Story

T = TypeVar("T")


def stdin_line(timeout: float | None) -> str | None:
    if timeout is not None and not select.select([sys.stdin], [], [], timeout)[0]:
        return None
    line = sys.stdin.readline()
    return line.rstrip("\n") if line else None


def edit_in_editor(initial: str) -> str:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(initial)
    try:
        subprocess.run([editor, f.name], check=True)
        return Path(f.name).read_text(encoding="utf-8")
    finally:
        os.unlink(f.name)


# Asks in the terminal, taking the default after `timeout` seconds; review questions are recorded in the story, left open when defaulted.
class Asker:
    def __init__(
        self,
        story: Story | None,
        timeout: float | None,
        read_line: Callable[[float | None], str | None] = stdin_line,
        edit: Callable[[str], str] = edit_in_editor,
        interactive: bool | None = None,
    ):
        self.story = story
        self.timeout = timeout
        self.read_line = read_line
        self.edit = edit
        self.interactive = sys.stdin.isatty() if interactive is None else interactive

    def ask(self, question: Question, resolve: Callable[[Answer], T]) -> T:
        if not self.interactive or self.timeout == 0:
            return self._take_default(question, resolve)

        self._show(question)
        wait = self.timeout
        while True:
            reply = self.read_line(wait)
            if reply is None:
                print("  no answer, using the default; `review` will ask again")
                return self._take_default(question, resolve)
            wait = None
            option = next((o for o in question.options if o.key == (reply.strip().lower() or question.default)), None)
            if option is None:
                print(f"  choose one of: {', '.join(o.key for o in question.options)}")
                continue
            answer = Answer(choice=option.key, text=self._input(option, question))
            try:
                result = resolve(answer)
            except ValueError as e:
                print(f"  {e}")
                continue
            self._record(question, "answered", answer)
            return result

    def _take_default(self, question: Question, resolve: Callable[[Answer], T]) -> T:
        answer = Answer(choice=question.default)
        result = resolve(answer)
        self._record(question, "open", answer)
        return result

    def _record(self, question: Question, status: QuestionStatus, answer: Answer):
        if self.story and isinstance(question, ReviewQuestion):
            self.story.record_question(question, status, answer)

    def _input(self, option: Option, question: Question) -> str | None:
        if option.input == "line":
            print("  > ", end="", flush=True)
            return self.read_line(None) or ""
        if option.input == "editor":
            return self.edit(question.editable)
        return None

    def _show(self, question: Question):
        print(f"\n── {question.id} ── {question.title}")
        if question.context:
            print(question.context)
        for option in question.options:
            marker = " (default)" if option.key == question.default else ""
            print(f"  [{option.key}] {option.label}{marker}")
        wait = f" in {self.timeout:g}s" if self.timeout else ""
        print(f"Choice (Enter for default{wait}): ", end="", flush=True)
