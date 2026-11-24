import types

from story_speak.web import narrative_views
import pytest
from story_speak.narrative.branches import create_branch, set_up
from story_speak.narrative.harness import (
    PLAN_SYSTEM, edit_turn, plan_scene, populate_scene, read_turn, scene_mix, start_scene, story_context, text_out_of_date,
    turn_prompt, use_as_script, writer_prompt,
)
from story_speak.core.schema import Pace, Scene, Turn
from story_speak.core.store import story_named
from test_branches import make_story
from story_speak.web.views import chapter_ranges_of


class Director:
    def __init__(self, replies: list[list[dict]]):
        self.replies = replies
        self.prompts: list[str] = []
        self.schemas: list[dict] = []

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        self.prompts.append(user)
        self.schemas.append(schema)
        return {"turns": self.replies.pop(0)}


class Writer:
    def __init__(self, replies: list[str]):
        self.replies = replies
        self.calls: list[dict] = []

    def complete_text(self, system: str, user: str, max_tokens: int, prefill: str = "", temperature=None, stop=None) -> str:
        self.calls.append({"system": system, "user": user, "prefill": prefill, "stop": stop})
        return self.replies.pop(0)


def make_branch(tmp_path):
    story = make_story(tmp_path / "work")
    branch = create_branch(story, "Window", chapter_ranges_of(story)[1])
    set_up(branch, "Window", "Holmes finds another way into the house.", ["Holmes", "Watson"], None)
    return branch


def turn(speaker: str, kind: str, intent: str, delivery: str = "neutral") -> dict:
    return {"speaker": speaker, "kind": kind, "intent": intent, "delivery": delivery}


def written_scene(scene_id: str, direction: str, *texts: tuple[str, str, str]) -> Scene:
    return Scene(id=scene_id, direction=direction, turns=[
        Turn(id=f"t{n}", speaker=speaker, kind="dialogue" if '"' in text else "narration", intent="-", text=text,
             delivery="angry" if '"' in text else "neutral")
        for n, (speaker, text, _) in enumerate(texts, 1)])


# Catches a plan far from the parent's mix of narration and dialogue kept without asking again, speakers or deliveries
# outside the cast and the script's, the direction or premise missing from the director's prompt, a delivery kept on a
# narration turn, blank turns kept, a next scene started over one that isn't written (its text would have a hole), and
# a rewind that loses the turns already played or reuses their ids.
def test_a_scene_is_planned_from_a_loose_direction_and_a_rewind_keeps_what_was_played(tmp_path):
    branch = make_branch(tmp_path)
    with pytest.raises(ValueError, match="Write a direction"):
        start_scene(branch, "  ")
    scene = start_scene(branch, "Holmes tries  the window")
    narration = [turn("narrator", "narration", f"Fog {n}.") for n in range(6)]
    director = Director([narration, [
        turn("Holmes", "narration", "Holmes kneels at the sill.", "angry"), turn("Watson", "dialogue", "Watson asks what he sees.", "curious"),
        turn("Holmes", "dialogue", "Holmes points out the scratches.", "tender"), turn("narrator", "narration", "The fog."),
        turn("Watson", "dialogue", "  "),
    ]])

    planned = plan_scene(branch, director, scene.id)

    assert [(t.id, t.speaker, t.kind, t.delivery) for t in planned.turns] == [
        ("t1", "Holmes", "narration", "neutral"), ("t2", "Watson", "dialogue", "curious"), ("t3", "Holmes", "dialogue", "tender"),
        ("t4", "narrator", "narration", "neutral")]
    assert "dialogue" in director.prompts[1].rsplit("Your last answer:", 1)[1] and not planned.problems
    first = director.prompts[0]
    assert "<direction>\nHolmes tries the window\n</direction>" in first and "Holmes finds another way into the house." in first
    assert "The door was locked." not in first and "the branch starts here" in first
    items = director.schemas[0]["properties"]["turns"]["items"]["properties"]
    assert items["speaker"]["enum"] == ["narrator", "Holmes", "Watson"] and "angry" in items["delivery"]["enum"]
    with pytest.raises(ValueError, match="Scene 1 isn't written yet"):
        start_scene(branch, "Watson gives up")

    played = planned.turns[0].model_copy(update={"text": "Holmes knelt in the fog."})
    branch.save_scene(planned.model_copy(update={"turns": [played, *planned.turns[1:]]}))
    director.replies.append([turn("Watson", "dialogue", "Watson says it's hopeless.", "angry"), turn("Holmes", "dialogue", "Holmes insists."),
                             turn("narrator", "narration", "Silence.")])

    replanned = plan_scene(branch, director, scene.id, start="t2", direction="Watson won't wait")

    assert [(t.id, t.text) for t in replanned.turns] == [("t1", "Holmes knelt in the fog."), ("t5", ""), ("t6", ""), ("t7", "")]
    assert "Holmes knelt in the fog." in director.prompts[-1] and "<direction>\nWatson won't wait" in director.prompts[-1]
    assert branch.scenes()[0].direction == "Watson won't wait"


# Catches the writer running on past its paragraph, being shown the scene's direction (where it jumps to), a turn
# missing the turns before it in the transcript (cue, then the paragraph it got) or a scene the scene before it, the
# request differing from Copy prompt (which you test by hand, and which writes far better than chat roles did), the
# parent story's own closing paragraphs sent as if the branch had already begun, a reply seeded with a finished
# paragraph (where an RP model stops), a character's turn missing who they are, a dialogue turn with nobody speaking
# kept without a retry, and a hand edit of two paragraphs or a made-up kind saved.
def test_a_scene_is_written_a_paragraph_per_turn_carrying_on_from_the_last(tmp_path):
    branch = make_branch(tmp_path)
    branch.save_scene(written_scene("s1", "Holmes arrives", ("Holmes", "Holmes shook the fog from his coat.", "")))
    branch.save_scene(Scene(id="s2", direction="Holmes finds the window unlatched", turns=[
        Turn(id="t1", speaker="Holmes", kind="narration", intent="Holmes kneels at the door."),
        Turn(id="t2", speaker="Watson", kind="dialogue", intent="Watson asks who is there.", delivery="curious"),
    ]))
    writer = Writer(["Holmes knelt, the lamp held low to the boards.\n\nHe knocked twice.",
                     "Watson said nothing at all.", '"Who is it?" Watson called through the wood.'])

    scene = populate_scene(branch, writer, "s2")

    assert [t.text for t in scene.turns] == ["Holmes knelt, the lamp held low to the boards.", '"Who is it?" Watson called through the wood.']
    assert [call["stop"] for call in writer.calls] == [["\n\n"], None, None]
    first, second = writer.calls[0]["user"], writer.calls[1]["user"]
    assert first.startswith("System:\nYou narrate") and "Holmes arrives." in first and all(call["system"] == "" for call in writer.calls)
    assert "\n\nAssistant:\nHolmes shook the fog from his coat.\n\nUser:\n" in first and first.endswith("\n\nAssistant:\n")
    assert "Holmes kneels at the door.\n\nAssistant:\nHolmes knelt, the lamp held low to the boards.\n\nUser:\n" in second
    assert second.rindex("Watson's turn, dialogue, curious") > second.rindex("Holmes knelt, the lamp held low")
    assert first == writer_prompt(branch, "s2", "t1")
    assert all(call["prefill"] == "" for call in writer.calls) and all("The door was locked." not in call["user"] for call in writer.calls)
    assert "Watson asks who is there." in first and all("window" not in call["user"] for call in writer.calls)
    assert "<in_character>\nThis paragraph belongs to Watson" in second and not scene.turns[1].problems
    assert "Your last answer:" in writer.calls[2]["user"].rsplit("Assistant:", 1)[0]

    added = edit_turn(scene, "add", "t1", "Watson", "dialogue", "Watson  mutters about the hour", delivery="angry")
    assert [(t.id, t.intent, t.delivery) for t in added.turns][1] == ("t3", "Watson mutters about the hour", "angry")
    with pytest.raises(ValueError, match="one paragraph"):
        edit_turn(scene, "save", "t1", "Holmes", "narration", "x", "One.\n\nTwo.")
    with pytest.raises(ValueError):
        edit_turn(scene, "save", "t1", "Holmes", "shouting", "x", "One.")
    with pytest.raises(ValueError, match="Unknown turn action"):
        edit_turn(scene, "up", "t2")


# Catches the writer's meta label ("**Next paragraph:**") kept as story text or leaving only a stub once generation
# stops, a one-sentence paragraph for a full turn kept without asking again, and Continue starting a new paragraph (or
# losing the text it carries on) instead of extending the one there.
def test_a_turn_is_kept_clean_of_labels_and_can_be_continued(tmp_path):
    branch = make_branch(tmp_path)
    long = "Rain beat against the windows of Baker Street while Holmes searched every shelf for the letter he had misplaced."
    branch.save_scene(Scene(id="s1", direction="Holmes waits", turns=[
        Turn(id="t1", speaker="narrator", kind="narration", intent="Baker Street at night."),
        Turn(id="t2", speaker="narrator", kind="narration", intent="Holmes settles.", text="Holmes sat down"),
    ]))
    writer = Writer(["**Next paragraph:**\nCold.", f"**Next paragraph:** {long}"])

    scene = populate_scene(branch, writer, "s1", only={"t1"})

    assert scene.turns[0].text == long and not scene.turns[0].problems
    assert "words; the turn asks for about" in writer.calls[1]["user"].rsplit("Your last answer:", 1)[1]

    writer = Writer([" in his armchair, his fingertips pressed together.\n\nHe slept."])
    scene = populate_scene(branch, writer, "s1", only={"t2"}, extend=True)

    assert writer.calls[0]["prefill"] == "Holmes sat down" and f"Assistant:\n{long}\n\nUser:\n" in writer.calls[0]["user"]
    assert "already begun" in writer.calls[0]["user"]
    assert scene.turns[1].text == "Holmes sat down in his armchair, his fingertips pressed together."
    with pytest.raises(ValueError, match="no text to continue"):
        branch.save_scene(scene.model_copy(update={"turns": [scene.turns[0].model_copy(update={"text": ""}), scene.turns[1]]}))
        populate_scene(branch, writer, "s1", only={"t1"}, extend=True)


# Catches a dialogue turn cut off at the action paragraph RP models put before the line (the line was never kept), a
# third paragraph or a narration turn's second paragraph swallowed into the turn, and markdown emphasis left in the
# text for the script and TTS to read.
def test_a_dialogue_turn_keeps_its_line_after_an_action_paragraph():
    holmes = Turn(id="t1", speaker="Holmes", kind="dialogue", intent="Holmes teases him.")
    reply = 'Holmes leaned back in his chair and looked at me with *great* amusement.\n\n"Look at you," he said.\n\nI sighed.'

    text, problems = read_turn(reply, holmes, [])

    assert text == 'Holmes leaned back in his chair and looked at me with great amusement. "Look at you," he said.' and not problems
    assert read_turn("He grinned.\n\nHe waited.\n\n\"Well?\"", holmes, [])[1] == ["no dialogue in quotes; a dialogue turn has the speaker talking"]
    narration = holmes.model_copy(update={"kind": "narration"})
    assert read_turn("He grinned.\n\nHe waited.", narration, [])[0] == "He grinned."


# Catches narration slipping into third person about a first-person narrator, by name or as "the narrator" (the cast's
# name for them leaks in from the planner's intents), going unflagged, and another character's dialogue turn flagged
# for using the name: in their line, in its speech tag, or through nested quotes that break the pairing.
def test_the_narrator_is_I_in_narration_even_with_a_name():
    turn = Turn(id="t1", speaker="narrator", kind="narration", intent="I step forward.")
    said = turn.model_copy(update={"speaker": "Holmes", "kind": "dialogue"})
    problem = "calls the narrator “Watson”; the narrator tells the story as “I”"

    assert problem in read_turn("Watson stepped forward, peering at the lock.", turn, [], narrator_names=["Watson", "the doctor"])[1]
    assert any("“the narrator”" in p for p in read_turn("The narrator looked up.", turn, [], narrator_names=["Watson"])[1])
    assert read_turn('"Watson, come here," Holmes said, and I went.', said, [], narrator_names=["Watson"])[1] == []
    assert read_turn('"You heard me say \'Watson\' twice," Holmes told Watson, grinning.', said, [], narrator_names=["Watson"])[1] == []
    assert read_turn("I stepped forward, peering at the lock.", turn, [], narrator_names=["Watson"])[1] == []
    assert 'never by name or as "the narrator"' in PLAN_SYSTEM


# Catches a scene sized as one summary beat (a turn or so of each kind, since summaries take small steps) instead of a
# scene's worth, the parent's mix of narration and dialogue lost, and a scene with none of one kind.
def test_a_scene_is_a_handful_of_turns_mixed_as_the_parent_mixes_them():
    pace = lambda narration, dialogue: Pace(narration_per_beat=narration, dialogue_per_beat=dialogue, narration_words=60, dialogue_words=15)

    assert scene_mix(pace(1, 1)) == (3, 2)
    assert scene_mix(pace(0.4, 1.6)) == (1, 4)
    assert scene_mix(pace(3, 0)) == (4, 1) and scene_mix(pace(0, 0)) == (3, 2)


# Catches a first-person narrator's turns written with no idea who "I" is (every character's turn says who they are
# and how they talk), and the Lab's Set up and turn speakers leaving the narrator out or unnamed.
def test_a_first_person_narrators_turns_are_played_in_character(tmp_path):
    branch = make_branch(tmp_path)
    story = branch.story
    story.write_cast(story.cast().model_copy(update={"narrator": story.cast().narrator.model_copy(update={"names": ["John", "Dr. Watson", "the doctor"], "description": "an army doctor back from Afghanistan"})}))
    branch = story_named(tmp_path / "work", branch.name)
    story.save_attributed(story.attributed()[0].model_copy(update={"spans": [
        story.attributed()[0].spans[0].model_copy(update={"kind": "dialogue", "text": "I'm home!"})]}))
    turns = [Turn(id="t1", speaker="narrator", kind="dialogue", intent="I call out.", delivery="excited")]

    prompt = turn_prompt(story_context(branch), turns, 0)

    assert ('<in_character>\nThis paragraph is the narrator\'s own: John, Dr. Watson, the doctor, telling the story as "I": '
            "an army doctor back from Afghanistan") in prompt
    assert '"I\'m home!"' in prompt.split("<in_character>")[1]
    context = narrative_views.lab_context(types.SimpleNamespace(jobs=[]), branch)
    assert context["speaker_labels"]["narrator"] == "narrator (John)"


# Catches the scenes' speakers and deliveries lost on the way into the script (attribute would guess them again), a
# quote in a narration turn going unflagged, clean, segment or attribute left with work to do, and a scene edited after
# the hand-off not showing the script as older.
def test_the_scenes_become_the_branchs_script_with_their_speakers(tmp_path):
    branch = make_branch(tmp_path)
    branch.save_scene(written_scene("s1", "Arrive", ("Holmes", "Holmes knocked.", ""), ("Watson", '"Go away," Watson said.', "")))
    branch.save_scene(written_scene("s2", "Inside", ("narrator", 'I heard someone shout "Help me, please!" from outside.', "")))
    branch.save_scene(branch.scenes()[1].model_copy(update={"turns": [
        branch.scenes()[1].turns[0].model_copy(update={"kind": "narration", "delivery": "neutral"})]}))

    assert use_as_script(branch) == 3

    script = {s.text: (s.speaker, s.delivery, s.needs_review) for row in branch.attributed() for s in row.spans}
    assert script["Go away,"] == ("Watson", "angry", False) and script["Watson said."] == ("narrator", "neutral", False)
    assert script["Help me, please!"] == ("narrator", "neutral", True)
    assert [branch.status(p) for p in ("clean", "segment", "attribute", "chunk")] == ["current", "current", "current", "not run"]
    assert not text_out_of_date(branch)
    branch.save_scene(written_scene("s1", "Arrive", ("Holmes", "Holmes pounded.", ""), ("Watson", '"Go away," Watson said.', "")))
    assert text_out_of_date(branch)
