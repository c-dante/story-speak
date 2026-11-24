import pytest

from story_speak.core.schema import NARRATOR
from story_speak.cast.summarize import describe_speaker
from test_branches import make_story


class Describer:
    def __init__(self, appearance: str, affect: str):
        self.reply = {"appearance": appearance, "affect": affect}
        self.prompts: list[str] = []
        self.schemas: list[dict] = []

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        self.prompts.append(user)
        self.schemas.append(schema)
        return self.reply


# Catches a description written without the speaker's own lines or the paragraphs they're in (a narrator's being their
# narration, since "I" never names them); one that isn't just appearance then affect (story content belongs in the
# summaries); a description saved to the wrong cast entry; a speaker outside the cast described anyway; and the model's
# whitespace and stray full stops kept.
def test_a_speakers_description_is_their_appearance_then_their_affect(tmp_path):
    story = make_story(tmp_path / "work")
    model = Describer("  lean,  hawk-like nose. ", "restless\nand quick to boredom")

    cast = describe_speaker(story, model, "Holmes")

    prompt = model.prompts[0]
    assert "<lines>\n- Locked,\n- Locked from the inside.\n</lines>" in prompt and "Describe Holmes" in prompt
    assert "Holmes knocked at the door." in prompt.split("<passages>")[1]
    assert list(model.schemas[0]["properties"]) == ["appearance", "affect"]
    assert [c.description for c in cast.characters if c.name == "Holmes"] == ["Lean, hawk-like nose. Restless and quick to boredom."]
    assert story.cast().characters[0].description == ""

    narrated = describe_speaker(story, Describer("bearded", "steady"), NARRATOR)
    assert narrated.narrator.description == "Bearded. Steady."
    with pytest.raises(ValueError, match="Moriarty isn't in bohemia's cast"):
        describe_speaker(story, model, "Moriarty")
