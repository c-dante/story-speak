from story_speak.tools.emotion_bank import channel_styles, parse_vad, solo_spans


# Catches a kept stretch that still has the other actor talking over it (their voice bleeds into this channel).
def test_solo_spans_cut_out_the_other_actors_turns_with_a_margin():
    own = [(0.0, 10.0), (20.0, 30.0)]
    other = [(4.0, 5.0), (29.5, 40.0)]

    assert solo_spans(own, other, margin=0.25) == [(0.0, 3.75), (5.25, 10.0), (20.0, 29.25)]


# Catches channels mixed up, so one actor's style is filed under the other.
def test_a_paired_style_folder_gives_each_channel_its_own_style():
    assert channel_styles("sad-sympathetic") == ("sad", "sympathetic")
    assert channel_styles("angry") == ("angry", "angry")


def test_vad_lines_parse_into_spans_per_file_and_channel():
    text = "#comment\nex04-ex02_angry_001/channel1\t(0.0, 2.5) (3.1, 9.75)\nex01_default_longform_00001\t(1.0, 2.0)\n"

    assert parse_vad(text) == {("ex04-ex02_angry_001", 1): [(0.0, 2.5), (3.1, 9.75)]}
