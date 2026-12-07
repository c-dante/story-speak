import argparse
import html
import io
import json
import re
import sys
import time
import types
from pathlib import Path
from urllib.parse import unquote

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from story_speak.web import api
from story_speak.web import db_views
from story_speak.lab import cli as lab_cli
from story_speak.lab import views as lab_views
from story_speak import pipeline
from story_speak.core import profiler
from story_speak.audio import render
from story_speak.web import server
from story_speak.web import storage
from story_speak.web import views
from story_speak.web import app as webapp
from story_speak.runtime.jobs import Job, Step
from story_speak.lab.audio import join
from test_lab_audio import silence, speech
from story_speak.runtime.story_jobs import PASS_ARGUMENTS, pass_step
from story_speak.text.cleanup import LOST_QUOTES
from story_speak.cast.reviews import CleanReview, NarratorReview, SpanReview
from story_speak.text.segment import split_spans
from story_speak.core.schema import (
    DELIVERIES, ENGINE_TEXT_PLANS, AttributedParagraph, Cast, Chapter, ChapterSuggestion, ChapterSuggestions, ChapterSummary, Chapters,
    Character, Chunk, ChunkPart, ChunkPlan, CleanedParagraph,
    ChatterboxTurbo, Narrator, RenderOptions, RenderRecord, Scene, Segment, SegmentedParagraph, Span, Turn, VoiceChange, AUDIO, HEARD,
    ORIGINAL, STORY_AUDIO,
)
from story_speak.audio.effects import BUILT_IN, effect_named, load_library, save_effect, save_library, step
from test_render import PausesThenFine, RunawayThenFine
from story_speak.core.settings import Settings
from story_speak.core.store import Branch, Story, VoiceLab, story_named
from test_branches import make_story

CAST = Cast.model_validate({"voice_library": "../../voices", "narrator": {"names": [], "voice": None},
                            "characters": [{"name": "Holmes", "aliases": [], "description": "lean", "voice": None}]})


def line(span_id, kind, text, speaker):
    return {"id": span_id, "kind": kind, "source": text, "text": text, "speaker": speaker, "delivery": "neutral",
            "tags": [], "action": "keep", "needs_review": False}


def attributed(paragraph: int, *spans: dict) -> AttributedParagraph:
    return AttributedParagraph.model_validate({"paragraph": paragraph, "spans": list(spans)})


def segmented(*texts: str) -> list[SegmentedParagraph]:
    return [SegmentedParagraph(paragraph=i, text=text, spans=[]) for i, text in enumerate(texts)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    work = tmp_path / "work"
    alpha, beta = Story(work / "alpha"), Story(work / "beta")
    (tmp_path / "voices").mkdir()
    alpha.write_cast(CAST)
    alpha.write_segments(segmented("a", "b"))
    beta.write_segments(segmented("c"))
    alpha.save_attributed(attributed(0,
        line("p0s0", "dialogue", "<script>alert(1)</script> Who is it?", "Holmes"),
        line("p0s1", "narration", "she asked.", "narrator"),
    ))
    alpha.save_attributed(attributed(1, line("p1s0", "dialogue", "Just me.", "narrator")))
    monkeypatch.setattr(server, "load_settings", lambda: Settings(work_root=str(work), voices=str(tmp_path / "voices")))
    return TestClient(webapp.app), work


# Catches Describe queuing the wrong speaker or none, the card not showing its description is on its way (or the
# cards never redrawing once it lands), a branch's read-only cast described, and a describe button on the Run page,
# where there's no speaker to name.
def test_describe_queues_one_speaker_and_the_cards_wait_for_it(client, monkeypatch):
    http, work = client
    queued = []

    def submit(runner, story, passes, options):
        queued.append((passes, options))
        monkeypatch.setattr(webapp.runner, "jobs", [Job(1, "story", story.name, work, [Step("describe", "llama", lambda: None, (options["speaker"],))])])
        return types.SimpleNamespace(label="describe on alpha")

    monkeypatch.setattr(webapp, "submit_passes", submit)

    page = http.post("/story/alpha/cast/Holmes/describe").text

    assert queued == [(["describe"], {"speaker": "Holmes"})]
    assert "describing…" in page and 'id="describing"' in page and "describe on alpha; llama has to be running" in page
    assert page.count("describing…") == 1 and "✦ Describe" in page
    monkeypatch.setattr(webapp.runner, "jobs", [])
    assert 'id="describing"' not in http.get("/story/alpha/cast-list").text
    assert "/run/describe" not in http.get("/story/alpha/run").text


# Catches the other cards' voice pickers going stale when one speaker's voice changes, so a duplicate voice is missed,
# or two speakers whose names slug alike ("Mr. Hale", "Mr Hale", or names with no Latin letters) sharing an id, so
# every card's picker takes the same update.
def test_choosing_a_voice_redraws_who_uses_it_in_every_other_cards_picker(client, tmp_path):
    http, work = client
    for voice in ("gravel", "soft"):
        (tmp_path / "voices" / voice).mkdir()
        (tmp_path / "voices" / voice / "default.wav").write_bytes(b"")
    hales = [Character(name="Mr. Hale", voice="soft"), Character(name="Mr Hale"), Character(name="ホームズ", voice="soft"),
             Character(name="ワトソン")]
    Story(work / "alpha").write_cast(CAST.model_copy(update={"characters": [*CAST.characters, *hales]}))

    page = http.post("/story/alpha/cast/Holmes", data={"voice": "gravel"}).text
    pickers = {name: page.split(f'<select id="voice-{views.dom_id(name)}" hx-swap-oob="innerHTML">')[1].split("</select>")[0]
               for name in ["narrator", "Mr. Hale", "Mr Hale", "ホームズ", "ワトソン"]}
    chosen = {name: re.search(r'<option value="([^"]+)"\s*selected', picker).group(1) for name, picker in pickers.items()}

    assert ">gravel [Holmes]</option>" in pickers["narrator"]
    assert chosen == {"narrator": "built-in", "Mr. Hale": "soft", "Mr Hale": "built-in", "ホームズ": "soft", "ワトソン": "built-in"}
    assert f'id="voice-{views.dom_id("Holmes")}" hx-swap-oob' not in page


# Catches two characters sharing a palette color, a speaker's color shifting when someone joins the cast, a chosen
# color not reaching the other pages, or a color that isn't one saved.
def test_a_speakers_color_is_distinct_stays_put_and_can_be_chosen(client):
    http, work = client
    story = Story(work / "alpha")
    crowd = [Character(name=f"Extra {n}") for n in range(len(views.CAST_PALETTE))]
    assert sorted(views.cast_colors(CAST.model_copy(update={"characters": crowd})).values()) == sorted(views.CAST_PALETTE)

    own = views.cast_colors(CAST)["Holmes"]
    story.write_cast(CAST.model_copy(update={"characters": [*CAST.characters, Character(name="Adler")]}))

    assert f'<h3 style="color: {own}" title="Holmes">Holmes</h3>' in http.get("/story/alpha/cast").text
    chosen = http.post("/story/alpha/cast/Holmes/color", data={"color": "#1E90FF"})
    assert chosen.headers["hx-refresh"] == "true"
    assert story.cast().characters[0].color == "#1e90ff"
    assert 'style="color: #1e90ff"' in http.get("/story/alpha/script").text

    bad = http.post("/story/alpha/cast/Holmes/color", data={"color": "blue"})
    assert "“blue” isn&#x27;t a color" in bad.text and story.cast().characters[0].color == "#1e90ff"


# Catches a rename leaving the speaker's script lines or voice changes under the old name, losing what the card held,
# keeping the new name as its own alias, or taking a name someone else already goes by.
def test_renaming_a_speaker_moves_their_lines_and_voice_changes(client):
    http, work = client
    story = Story(work / "alpha")
    holmes = CAST.characters[0].model_copy(update={"aliases": ["Sherlock", "Mr. H"], "color": "#1e90ff"})
    story.write_cast(CAST.model_copy(update={"characters": [holmes, Character(name="Watson", aliases=["John"])]}))
    story.write_voice_changes([VoiceChange(paragraph=0, span_id="p0s0", speaker="Holmes", effect="aged", strength=0.5)])

    page = http.post("/story/alpha/cast/Holmes/rename", data={"new_name": " Sherlock  "}).text
    taken = http.post("/story/alpha/cast/Sherlock/rename", data={"new_name": "john"}).text

    renamed = story.cast().characters[0]
    assert "Renamed Holmes to Sherlock." in page
    assert (renamed.name, renamed.aliases, renamed.description, renamed.color) == ("Sherlock", ["Mr. H"], "lean", "#1e90ff")
    assert story.attributed()[0].spans[0].speaker == "Sherlock"
    assert [c.speaker for c in story.voice_changes()] == ["Sherlock"]
    assert "Watson already goes by john. Merge Sherlock into Watson instead." in taken
    assert story.cast().characters[0].name == "Sherlock"


# Catches a speaker's clips playing dry when they have a base effect, the effect needing a model to hear, or the clip
# route reaching a file outside the story's voice library.
def test_a_speakers_clips_play_through_their_base_effect_without_a_model(client, tmp_path, monkeypatch):
    http, work = client
    monkeypatch.setattr(webapp.effects_views, "PREVIEW_DIR", tmp_path / "previews")
    clip = tmp_path / "voices" / "gravel" / "default.wav"
    clip.parent.mkdir()
    sf.write(clip, np.sin(np.linspace(0, 400, 24000)) * 0.3, 24000)
    holmes = CAST.characters[0].model_copy(update={"voice": "gravel", "base_effect": "telephone", "base_strength": 1})
    Story(work / "alpha").write_cast(CAST.model_copy(update={"characters": [holmes]}))

    page = http.get("/story/alpha/cast").text
    src = html.unescape(re.search(r'src="(/story/alpha/clips/heard\?[^"]+)"', page).group(1))
    heard = http.get(src)

    assert "through telephone" in page and heard.status_code == 200 and heard.content[:4] == b"RIFF"
    outside = {"clip": str(tmp_path / "elsewhere.wav"), "effect": "telephone", "strength": 1}
    assert http.get("/story/alpha/clips/heard", params=outside).status_code == 422

    narrator = CAST.narrator.model_copy(update={"voice": "gravel", "base_effect": "pitch", "base_strength": -1})
    Story(work / "alpha").write_cast(CAST.model_copy(update={"narrator": narrator}))
    page = http.get("/story/alpha/cast").text
    assert "through pitch -1 · spoken lines" in page and "effect=pitch" in page


# Catches the Cast tab crashing on a story with no cast yet (a fresh import), which it once did over the size effects.
def test_the_cast_tab_opens_before_the_cast_pass_has_run(client):
    http, _ = client

    page = http.get("/story/beta/cast")

    assert page.status_code == 200 and 'href="/effects"' in page.text


def test_switching_story_shows_that_storys_own_status(client):
    http, _ = client

    alpha = http.get("/story/alpha/clean").text
    beta = http.get("/story/beta/clean").text

    assert "2 paragraphs, 0 dialogue" in alpha
    assert "1 paragraphs, 0 dialogue" in beta
    assert http.get("/story/nope/clean").status_code == 404


def test_a_page_past_the_end_shows_the_last_page_instead_of_failing(client):
    http, work = client
    story = Story(work / "alpha")
    for paragraph in range(2, 50):
        story.save_attributed(attributed(paragraph, line(f"p{paragraph}s0", "narration", "x", "narrator")))

    page = http.get("/story/alpha/script?page=99")

    assert page.status_code == 200
    assert 'aria-current="page">2<' in page.text


# Catches a line's controls not sending all three fields (a speaker change once dropped the delivery or un-skipped the
# line), or the saved line coming back without them.
def test_a_line_saves_its_skip_speaker_and_delivery_from_its_own_controls(client):
    http, work = client
    page = http.get("/story/alpha/script").text
    form = page.partition('id="line-edit-p0s1"')[2].partition("</form>")[0]

    saved = http.post("/story/alpha/script/p0s0", data={"speaker": "narrator", "delivery": "amused", "skip": "1"}).text

    assert 'name="skip"' in form and 'name="delivery"' in form and 'name="speaker" value="narrator"' in form
    assert "Saved." in saved and "checked" in saved and "<option selected>amused</option>" in saved
    span = Story(work / "alpha").attributed()[0].spans[0]
    assert (span.speaker, span.delivery, span.action, span.edited) == ("narrator", "amused", "drop", True)


# Catches a model's suggested rewrite or skip being hidden from the Script, or its answer not reaching the line.
def test_a_suggested_narration_edit_shows_on_the_script_until_taken_or_turned_down(client):
    http, work = client
    story = Story(work / "alpha")
    suggest = lambda text: {**line("p1s0", "narration", "He waited by the door for a long time.", "narrator"),
                            "needs_review": True, "suggested": text}
    story.save_attributed(attributed(1, suggest("He waited.")))

    page = http.get("/story/alpha/script").text
    taken = http.post("/story/alpha/script/p1s0/suggestion", data={"take": "1"}).text
    rewritten = story.attributed()[1].spans[0]
    story.save_attributed(attributed(1, suggest("")))
    http.post("/story/alpha/script/p1s0/suggestion")
    kept = story.attributed()[1].spans[0]

    assert "Suggested: “He waited.”" in page and "Suggested:" not in taken
    assert (rewritten.action, rewritten.text, rewritten.needs_review, rewritten.suggested) == ("rewrite", "He waited.", False, None)
    assert (kept.action, kept.text, kept.needs_review, kept.suggested) == ("keep", "He waited by the door for a long time.", False, None)


# Catches a sound tag that can't be added, swapped or removed by hand, or one lost when the line's speaker is saved.
def test_a_line_takes_one_sound_before_and_one_after_from_its_own_controls(client):
    http, work = client
    sound = lambda side, tag: http.post("/story/alpha/script/p0s0/sound", data={"side": side, "tag": tag}).text
    tags = lambda: (lambda span: (span.tags, span.end_tags))(Story(work / "alpha").attributed()[0].spans[0])

    sound("before", "[laugh]")
    chips = sound("after", "[sigh]")
    http.post("/story/alpha/script/p0s0", data={"speaker": "Holmes", "delivery": "amused"})
    added = tags()
    sound("before", "[gasp]")
    sound("after", "")
    changed = tags()
    refused = sound("before", "[yawn]")

    assert 'hx-vals=\'{"side": "before", "tag": ""}\'' in chips and "<option selected>[sigh]</option>" in chips
    assert added == (["[laugh]"], ["[sigh]"]) and changed == (["[gasp]"], [])
    assert "Sound must be one of" in refused


# Catches an import that loses or re-encodes the text, or one that overwrites a story already being worked on.
def test_importing_a_file_copies_it_as_the_original_and_never_replaces_a_story(client):
    http, work = client
    text = "“Hi,” she said.\n\nThe end.\n"

    opened = http.post("/stories", files={"file": ("My Story.txt", ("﻿" + text).encode())}, data={"name": ""}, follow_redirects=False)
    again = http.post("/stories", files={"file": ("x.txt", b"other")}, data={"name": "my story"})

    assert opened.headers["location"] == "/story/my-story/run"
    assert (work / "my-story" / "original.txt").read_text(encoding="utf-8") == text
    assert "already exists" in again.text and '<dialog id="new-story" open' in again.text
    assert (work / "my-story" / "original.txt").read_text(encoding="utf-8") == text


# Catches mojibake surviving an import that asked to fix it, the fix straightening the curly quotes dialogue relies on,
# or the fix running when unchecked.
def test_importing_with_fix_encoding_repairs_mojibake_and_keeps_curly_quotes(client):
    http, work = client
    garbled = "“Now Timmy, tattling isn't nice Ã¢â‚¬Â¦ no one likes a tattle-tale,” she said.\n"

    http.post("/stories", files={"file": ("a.txt", garbled.encode())}, data={"name": "fixed", "fix_encoding": "true"})
    http.post("/stories", files={"file": ("b.txt", garbled.encode())}, data={"name": "kept"})

    fixed = (work / "fixed" / "original.txt").read_text(encoding="utf-8")
    assert fixed == "“Now Timmy, tattling isn't nice … no one likes a tattle-tale,” she said.\n"
    assert (work / "kept" / "original.txt").read_text(encoding="utf-8") == garbled


# Catches a story missing from the landing page, it not saying what each story needs next or how many questions wait, the
# create dialog sitting open on a plain visit, or the header and an empty work folder still pointing at the old page.
def test_the_stories_page_lists_each_story_and_creates_from_a_dialog(client, tmp_path, monkeypatch):
    http, work = client
    story = Story(work / "alpha")
    row = story.attributed()[1]
    row.spans[0].needs_review = True
    story.record_question(SpanReview().question(row, "p1s0", ["narrator", "unknown", "Holmes"], ""), "open")

    page = http.get("/stories").text
    alpha = page.partition('id="story-alpha"')[2].partition("</section>")[0]
    monkeypatch.setattr(server, "load_settings", lambda: Settings(work_root=str(tmp_path / "none"), voices=str(tmp_path / "voices")))
    empty = http.get("/", follow_redirects=False)

    assert 'href="/story/alpha/chapters"' in alpha and "1 open question" in alpha and "next: clean" in alpha
    assert 'id="story-beta"' in page and '<a href="/stories" class="active" aria-current="page">' in page
    assert '<dialog id="new-story">' in page and "showModal()" in page
    assert empty.headers["location"] == "/stories" and http.get("/import").status_code == 404


# Catches stats counting skipped lines, a chapter or character missing from the details, a narrator's spoken lines not
# counting under their name, or audio length being shown for a story with none, or as current when it's out of date.
def test_the_stories_page_shows_each_storys_stats_and_details(client):
    http, work = client
    story = Story(work / "alpha")
    cast = story.cast().model_copy(deep=True)
    cast.narrator.names = ["Watson"]
    story.write_cast(cast)
    story.save_attributed(attributed(0,
        line("p0s0", "dialogue", "Who is it now?", "Holmes"), {**line("p0s1", "narration", "she asked.", "narrator"), "action": "drop"}))
    story.save_cleaned(CleanedParagraph(paragraph=0, original="a", cleaned=["a"]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="b", cleaned=["b"]))
    story.write_chapters(Chapters(chapters=[Chapter(start=0, title="The Door"), Chapter(start=1)]))
    silent = http.get("/stories").text.partition('id="story-alpha"')[2].partition("</section>")[0]
    sf.write(story.path(STORY_AUDIO), np.zeros(44100 * 90), 44100, format="WAV")

    alpha = http.get("/stories").text.partition('id="story-alpha"')[2].partition("</section>")[0]
    beta = http.get("/stories").text.partition('id="story-beta"')[2].partition("</section>")[0]

    assert "<summary>2 chapters, Watson, Holmes</summary>" in alpha and "6 words" in alpha and "2 lines" in alpha
    assert "The Door" in alpha and "Chapter 2" in alpha and "4 words" in alpha
    assert "Holmes <span" in alpha and "Watson <span" in alpha and "1 line<" in alpha
    assert "1:30" in alpha and "audio" not in silent and "audio" not in beta
    assert f"created {views.day(story.created())} · updated {views.day(story.updated())}" in alpha


# Catches pages answering errors with raw JSON, or the API answering with HTML.
def test_errors_are_pages_for_the_browser_and_json_for_the_api(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(webapp.views, "status_chips", lambda story: (_ for _ in ()).throw(RuntimeError("boom")))
    crashing = TestClient(webapp.app, raise_server_exceptions=False)

    missing = http.get("/no/such/page")
    unknown_story = http.get("/story/nope/clean")
    crashed = crashing.get("/story/alpha/clean")
    api_missing = http.get("/api/stories/nope/cast")

    assert missing.status_code == 404 and "no page at /no/such/page." in missing.text
    assert unknown_story.status_code == 404 and "No story “nope”" in unknown_story.text
    assert crashed.status_code == 500 and "RuntimeError: boom" in crashed.text
    assert "text/html" in missing.headers["content-type"]
    assert api_missing.status_code == 404 and "nope" in api_missing.json()["detail"]


# Catches the live event stream dying once a job exists: its steps hold functions and paths that JSON can't carry.
def test_the_event_stream_can_send_a_job_queued_from_the_ui(tmp_path):
    step = pass_step(Story(tmp_path), "attribute", {"story": tmp_path / "original.txt", "only": "3, 12"}, stale_only=True)
    job = Job(1, "story", "bohemia", tmp_path / "logs", [step])

    sent = json.loads(api.event({"jobs": [server.job_state(job)]}).removeprefix("data: "))

    assert (sent["jobs"][0]["scope"], sent["jobs"][0]["subject"], sent["jobs"][0]["steps"]) == ("story", "bohemia", ["attribute"])


# Catches the re-attribute form being swallowed by another route (it once matched the script line editor's URL).
def test_re_attributing_paragraphs_queues_attribute_for_just_those(client, monkeypatch):
    http, _ = client
    queued = []
    monkeypatch.setattr(webapp.runner, "submit", lambda *job: queued.append(job) or Job(1, *job))

    page = http.post("/story/alpha/reattribute", data={"paragraphs": "0, 1"})
    refused = http.post("/story/alpha/reattribute", data={"paragraphs": "7"})

    [(_, _, _, [step])] = queued
    command = step.prepare()
    assert page.status_code == 200 and step.name == "attribute" and command[command.index("--only") + 1] == "0, 1"
    assert "outside 0-1" in refused.text


def test_pronunciations_save_from_the_chunks_tab_and_a_bad_line_is_named(client):
    http, work = client

    saved = http.post("/story/alpha/pronunciations", data={"respellings": "Holmes = Homes\n\n", "sounds_like": "Hosmer ~ Hozmer"})
    refused = http.post("/story/alpha/pronunciations", data={"respellings": "Holmes = Homes", "sounds_like": "Hosmer ~ Hozmer\nTom"})
    added = http.post("/story/alpha/chunks/sounds-like", data={"mismatch": "hosmar → hozmer"})

    assert saved.headers["HX-Trigger"] == "refresh-chunks" and "Saved 1 respellings and 1 sound-alikes" in saved.text
    assert "Line 2" in refused.text and "Tom" in refused.text and "Hosmer ~ Hozmer\nTom</textarea>" in refused.text
    assert 'hx-swap-oob="true"' in added.text and "Hosmer ~ Hozmer ~ hosmar</textarea>" in added.text
    pronunciations = Story(work / "alpha").pronunciations()
    assert (pronunciations.respellings, pronunciations.sounds_like) == ({"Holmes": "Homes"}, [["Hosmer", "Hozmer", "hosmar"]])
    chunks = http.get("/story/alpha/chunks").text
    assert "Holmes = Homes</textarea>" in chunks and "Hosmer ~ Hozmer ~ hosmar</textarea>" in chunks


# Also catches a story folder from before the database not being taken in when the viewer first opens it.
def test_a_story_with_an_unreadable_line_still_opens_and_says_what_was_left_out(client):
    http, work = client
    (work / "gamma").mkdir()
    (work / "gamma" / "segments.jsonl").write_text(SegmentedParagraph(paragraph=0, text="c", spans=[]).model_dump_json() + "\n")
    (work / "gamma" / "segment_edits.jsonl").write_text('{"paragraph": 1, "status": "kept", "spans": []}\n')

    page = http.get("/story/gamma/segments")

    assert page.status_code == 200 and "1 paragraphs, 0 dialogue" in page.text
    assert "couldn't be read" in page.text and "segment_edits.jsonl record 1" in page.text


def test_story_text_is_escaped(client):
    http, _ = client

    page = http.get("/story/alpha/script").text

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page


def test_media_is_served_only_from_the_work_and_voice_folders(client, tmp_path):
    http, work = client
    inside = work / "alpha" / "clip.wav"
    inside.write_bytes(b"RIFF")
    outside = tmp_path / "secret.txt"
    outside.write_text("no")

    assert http.get("/media", params={"p": str(inside)}).status_code == 200
    assert http.get("/media", params={"p": str(outside)}).status_code == 404


# Catches a story or voice symlinked into its folder losing its audio (players ask for the resolved path), or the
# exception reaching a sibling of the link's target that nothing links to.
def test_media_follows_a_symlink_in_the_work_folder_and_nothing_beside_it(client, tmp_path):
    http, work = client
    linked, beside = tmp_path / "open" / "gamma", tmp_path / "open" / "delta"
    linked.mkdir(parents=True)
    beside.mkdir()
    (linked / "clip.wav").write_bytes(b"RIFF")
    (beside / "clip.wav").write_bytes(b"RIFF")
    (work / "gamma").symlink_to(linked)

    assert http.get("/media", params={"p": str(linked / "clip.wav")}).status_code == 200
    assert http.get("/media", params={"p": str(work / "gamma" / "clip.wav")}).status_code == 200
    assert http.get("/media", params={"p": str(beside / "clip.wav")}).status_code == 404
    assert "gamma" in http.get("/story/gamma/clean").text


# Catches Delete closing the wrong question, the delete-all form (no qid) being sent by a single Delete, or Delete all
# shown reaching past the topic you're looking at.
def test_deleting_a_question_closes_only_it_and_delete_all_closes_the_rest_of_its_topic(client):
    http, work = client
    story = Story(work / "alpha")
    for paragraph in (0, 1, 2):
        row = CleanedParagraph(paragraph=paragraph, original="A.", cleaned=["A."], problems=["length changed"])
        story.record_question(CleanReview().question(row), "open")
    narrator = NarratorReview().question(Cast(voice_library="", narrator=Narrator()), [("Watson", 2)], excerpts=3)
    story.record_question(narrator, "open")

    one = http.post("/story/alpha/questions/delete", data={"qid": "clean:1", "topic": "clean"}).text

    assert "Deleted 1 question." in one
    assert [q.id for q in story.open_questions("clean")] == ["clean:0", "clean:2"]
    http.post("/story/alpha/questions/delete", data={"topic": "clean"})
    assert [q.id for q in story.open_questions()] == ["narrator"]
    http.post("/story/alpha/questions/delete", data={})
    assert story.open_questions() == []
    assert {r.status for r in story.questions()} == {"discarded"}


# Catches a cast change leaving script lines with a speaker who's gone, their paragraphs not marked to attribute again,
# their chunks not showing as outdated, or chunk numbers being rendered from a plan the script has moved past.
def test_deleting_a_character_marks_their_paragraphs_to_attribute_again_and_holds_back_rendering(client):
    http, work = client
    story = Story(work / "alpha")
    sources = {row.paragraph: row.fingerprint() for row in story.attributed()}
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=[], sources=sources))

    note = http.post("/story/alpha/cast/Holmes/delete").text

    marked, untouched = story.attributed()
    assert "Their lines in paragraphs 0 go to unknown and are marked to attribute again" in note
    assert "<dialog data-modal>" in note and '"paragraphs": "0"' in note
    assert (marked.spans[0].speaker, marked.spans[0].needs_review, marked.reattribute) == ("unknown", True, True)
    assert not untouched.reattribute and untouched.fingerprint() == sources[1]
    assert story.unchunked() == [0]
    assert "Run chunk first" in http.post("/story/alpha/chunks/rerender", data={"numbers": "1"}).text


# Catches a jump opening the first page instead of the one holding the paragraph, keeping a search that hides it, and
# linking to the wrong Clean paragraph once clean has split one in two (the tabs' numbers drift apart).
def test_a_paragraph_link_opens_the_page_holding_it_on_each_tab(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="a b", cleaned=["a", "b"]))
    for paragraph in range(1, 60):
        story.save_cleaned(CleanedParagraph(paragraph=paragraph, original=f"p{paragraph}", cleaned=[f"p{paragraph}"]))
    story.write_segments([SegmentedParagraph(paragraph=i, text=f"t{i}", spans=split_spans(f"t{i}", i)) for i in range(61)])

    segments = http.get("/story/alpha/segments", params={"at": 50, "q": "t3"}).text
    clean = http.get("/story/alpha/clean", params={"at": 49}).text

    assert 'aria-current="page">2<' in segments and 'card target" id="paragraph-50"' in segments
    assert 'href="/story/alpha/clean?at=49"' in segments.partition('id="paragraph-50"')[2].partition("</section>")[0]
    assert 'aria-current="page">2<' in clean and 'target" id="clean-49"' in clean
    assert 'href="/story/alpha/segments?at=50"' in clean.partition('id="clean-49"')[2].partition("</section>")[0]


# Catches a list tab without its own search, a search result that doesn't lead back to its place in the full list, and
# the Segments search dropping its filter.
def test_each_list_tab_searches_itself_and_a_result_opens_in_place(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="a", cleaned=["a"]))
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=[Chunk(
        id="c0", paragraph=1, speaker="narrator", delivery="neutral", kind="narration",
        parts=[ChunkPart(span_id="p1s0", text="Just me.")], pause_after=0.9)]))

    pages = {tab: http.get(f"/story/alpha/{tab}").text for tab in ("clean", "segments", "script", "chunks")}
    found = http.get("/story/alpha/script", params={"q": "Just"}).text
    chunk = http.get("/story/alpha/chunks", params={"q": "Just"}).text
    filtered = http.get("/story/alpha/segments", params={"show": "effects"}).text

    assert all(f'id="search-{tab}"' in page and 'id="search"' not in page for tab, page in pages.items())
    edit = http.get("/story/alpha/paragraph/0").text

    assert 'href="/story/alpha/script?at=1"' in found and 'href="/story/alpha/chunks?at=1#chunk-1"' in chunk
    assert '<a href="/story/alpha/clean?at=0" title="This paragraph in place on the Clean tab, without the search">Paragraph 0</a>' in edit
    assert '<input type="hidden" name="show" value="effects">' in filtered


# Catches the retry setting not saving for the story, or the Chunks tab showing it on after it was turned off.
def test_turning_retries_off_saves_for_the_story_and_shows_on_the_chunks_tab(client):
    http, work = client

    note = http.post("/story/alpha/render-options", data={}).text
    page = http.get("/story/alpha/chunks").text

    assert "flagged broken" in note and Story(work / "alpha").render_options().retry is False
    assert '<input type="checkbox" name="retry" value="1" >' in page


# Catches the Output tab's denoise choice and the Chunks tab's retry choice overwriting each other, since both are saved
# in the story's render options.
def test_denoise_and_retry_are_saved_per_story_without_resetting_each_other(client):
    http, work = client

    assert 'name="denoise" value="1" checked' in http.get("/story/alpha/output").text
    http.post("/story/alpha/output-options", data={})
    http.post("/story/alpha/render-options", data={"retry": "1"})

    assert Story(work / "alpha").render_options() == RenderOptions(retry=True, denoise=False)
    assert 'name="denoise" value="1" >' in http.get("/story/alpha/output").text


# Catches a Start over button submitting its Run form without fresh (htmx reads hx-vals and hx-confirm from the element
# that sends the request, so Start chunk over once ran a plain chunk that redid nothing), re-chunking one paragraph not
# reaching the chunk pass, and its chunks not showing as re-chunking while the job waits or runs.
def test_start_over_sends_fresh_and_a_paragraph_can_be_chunked_again(client, monkeypatch):
    http, work = client
    queued = []
    monkeypatch.setattr(webapp.runner, "submit", lambda *job: queued.append(job) or Job(1, *job))

    page = http.get("/story/alpha/chunks").text
    button = re.search(r'<button[^>]*>Start chunk over</button>', page, re.S)
    http.post("/story/alpha/chunks/rechunk", data={"paragraph": "1"})
    refused = http.post("/story/alpha/chunks/rechunk", data={"paragraph": "9"}).text

    assert button and 'type="button"' in button[0] and 'hx-post="/story/alpha/run/chunk"' in button[0] and '"fresh": "1"' in button[0]
    [(_, _, _, [step])] = queued
    command = step.prepare()
    assert step.name == "chunk" and command[command.index("--only") + 1] == "1"
    assert "no script yet" in refused

    story = Story(work / "alpha")
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=[
        Chunk(id=f"c{p}", paragraph=p, speaker="narrator", delivery="neutral", kind="narration",
              parts=[ChunkPart(span_id=f"p{p}s0", text=f"Line {p}.")], pause_after=0.9) for p in (0, 1)]))
    monkeypatch.setattr(webapp.runner, "jobs", [Job(1, *queued[0])])
    rows = http.get("/story/alpha/chunks").text.split('class="chunk')
    marked = [row for row in rows if "re-chunking…" in row]
    assert len(marked) == 1 and 'id="chunk-2"' in marked[0]


# Catches a speaker question that can't be answered from its line on the Script tab, an answer losing the line's delivery
# or closing nothing, a line whose question took its default not counting as to review, the review hop leaving the page
# unable to reach the next flagged paragraph, or the Questions tab offering radios instead of a way to the line.
def test_speaker_questions_are_answered_on_the_script_and_listed_compactly_on_questions(client):
    http, work = client
    story = Story(work / "alpha")
    [first, second] = story.attributed()
    second.spans[0].delivery = "amused"
    story.save_attributed(second)
    speakers = ["narrator", "unknown", "Holmes"]
    for row, span_id in [(first, "p0s0"), (second, "p1s0")]:
        scores = {"narrator": 0.3, "Holmes": 0.7}
        story.record_question(SpanReview().question(row, span_id, speakers, "", scores), "open")

    script = http.get("/story/alpha/script").text
    flagged = script.partition('id="line-p1s0"')[2]
    questions = http.get("/story/alpha/questions").text
    saved = http.post("/story/alpha/script/p1s0/speaker", data={"speaker": "Holmes"})
    span = Story(work / "alpha").attributed()[1].spans[0]

    assert "<b>to review</b> 2" in script
    assert 'href="?at=1"' in script.partition('id="script-0"')[2].partition('id="script-1"')[0]
    assert flagged.index(">Holmes</b> 70%") < flagged.index(">narrator</b> 30%") and 'hx-post="/story/alpha/script/p1s0/speaker"' in flagged
    assert 'href="/story/alpha/script?at=1#line-p1s0"' in questions and 'name="choice"' not in questions
    assert "Holmes · 70%" in questions and 'href="/story/alpha/script?show=review"' in questions
    assert saved.status_code == 200 and (span.speaker, span.delivery, span.needs_review) == ("Holmes", "amused", False)
    assert [q.id for q in story.open_questions()] == ["span:p0s0"]


# Catches a named first-person narrator's spoken lines still showing as "narrator", their narration taking the name, the
# name reaching the saved script instead of only the display, a search for the name missing what they say, or narration
# not staying grey behind the white of what the narrator says aloud.
def test_a_named_narrators_spoken_lines_show_their_name_and_narration_stays_narrator(client):
    http, work = client
    story = Story(work / "alpha")
    cast = story.cast().model_copy(deep=True)
    cast.narrator.names = ["Watson", "Dr. Watson"]
    story.write_cast(cast)
    story.save_attributed(attributed(0, line("p0s0", "narration", "The door opened.", "narrator")))
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=[
        Chunk(id=f"c{p}", paragraph=p, speaker="narrator", delivery="neutral", kind=kind,
              parts=[ChunkPart(span_id=f"p{p}s0", text=f"Line {p}.")], pause_after=0.9)
        for p, kind in [(0, "narration"), (1, "dialogue")]],
        sources={row.paragraph: row.fingerprint() for row in story.attributed()}))

    script = http.get("/story/alpha/script").text
    spoken = script.partition('id="line-p1s0"')[2]
    narrated = script.partition('id="line-p0s0"')[2].partition('id="line-p1s0"')[0]
    chunks = http.get("/story/alpha/chunks").text.split('class="chunk')[1:]
    found = http.get("/story/alpha/script", params={"q": "watson"}).text
    saved = http.post("/story/alpha/script/p1s0", data={"speaker": "narrator", "delivery": "amused"}).text

    assert '<option value="narrator" selected>Watson</option>' in spoken and "speaking ·" not in spoken
    assert '<span class="narrating"' in narrated and ">Watson<" not in narrated.partition('name="delivery"')[0]
    assert ">narrator</b>" in chunks[0] and ">Watson</b>" in chunks[1]
    assert 'style="color: var(--muted)">narrator</b>' in chunks[0] and 'style="color: var(--text)">Watson</b>' in chunks[1]
    assert 'name="speaker" title="Who says this line" style="color: var(--text)"' in spoken
    assert 'id="line-p1s0"' in found and 'id="line-p0s0"' not in found
    assert '<option value="narrator" selected>Watson</option>' in saved
    assert Story(work / "alpha").attributed()[1].spans[0].speaker == "narrator"


# Catches the no-model carry being out of reach from where a clean or segment fix is made, or offered on Segments before
# segment has run, when it would carry the old spans.
def test_the_script_can_be_carried_over_from_each_tab_that_changes_it(client, monkeypatch):
    http, work = client
    carry = 'hx-post="/story/alpha/run/carry"'
    Story(work / "alpha").save_cleaned(CleanedParagraph(paragraph=0, original="a", cleaned=["a"]))
    queued = []
    monkeypatch.setattr(webapp.runner, "submit", lambda *job: queued.append(job) or Job(1, *job))

    pages = [http.get(f"/story/alpha/{page}").text for page in ("segments", "script")]
    http.post("/story/alpha/run/carry")
    monkeypatch.setattr(views, "segments_out_of_date", lambda story: {0})
    waiting = http.get("/story/alpha/segments").text

    assert all(carry in page for page in pages) and carry not in waiting
    [(_, _, _, [step])] = queued
    assert (step.name, step.service) == ("carry", None) and step.prepare()[-2] == "carry"


# Catches the edit page's carry queuing a job, reaching past its paragraph, or leaving the page showing the old script.
def test_a_paragraph_is_carried_over_from_its_card_at_once(client):
    http, work = client
    story = Story(work / "alpha")
    story.write_segments([
        SegmentedParagraph.model_validate({"paragraph": p, "text": text, "spans": [{"id": f"p{p}s0", "kind": kind, "text": text}]})
        for p, kind, text in [(0, "dialogue", "Who is it now?"), (1, "dialogue", "It is just me.")]])
    story.save_cleaned(CleanedParagraph(paragraph=0, original="a", cleaned=["a"]))

    card = http.get("/story/alpha/paragraph/0").text
    done = http.post("/story/alpha/carry", data={"paragraphs": "0"})
    refused = http.post("/story/alpha/carry", data={"paragraphs": "9"})

    assert 'hx-post="/story/alpha/carry"' in card and '"paragraphs": "0"' in card
    assert done.headers["HX-Refresh"] == "true" and story.unattributed() == [1]
    assert "HX-Refresh" not in refused.headers and "9" in refused.text


# Catches a base effect or its strength not saving from the cast card, not showing on the speaker's script lines (or
# the line's ♪ tool not opening on it), an unknown effect or a negative strength for an effect that only runs one way being accepted.
def test_a_base_effect_saves_on_the_cast_card_and_shows_on_the_script(client):
    http, work = client
    card = {"voice": "built-in", "names": "", "description": "lean"}

    form = http.get("/story/alpha/cast").text
    saved = http.post("/story/alpha/cast/Holmes", data={**card, "base_effect": "aged", "base_strength": "0.5"}).text
    script = http.get("/story/alpha/script").text
    unknown = http.post("/story/alpha/cast/Holmes", data={**card, "base_effect": "kazoo", "base_strength": "1"}).text
    backwards = http.post("/story/alpha/cast/Holmes", data={**card, "base_effect": "telephone", "base_strength": "-1"}).text

    assert 'name="base_effect"' in form and '<option value="aged" title="Older and frailer' in saved
    assert re.search(r'type="range" name="base_strength" min="0" max="1" step="0.025" value="0.5"', saved)
    assert re.search(r'<option value="size"[^>]*data-low="-1"\s+data-high="1"', saved)
    holmes_line = script.partition('id="line-p0s0"')[2].partition('id="line-p0s1"')[0]
    assert "♪ aged 0.5" in holmes_line
    tool = holmes_line.partition('id="effect-set-p0s0"')[2]
    assert re.search(r'<option value="aged"[^>]*selected', tool) and re.search(r'name="strength"[^>]*value="0.5"', tool)
    assert "No effect called kazoo" in unknown and "telephone takes a strength from 0 to 1, not -1" in backwards
    holmes = Story(work / "alpha").cast().characters[0]
    assert (holmes.base_effect, holmes.base_strength) == ("aged", 0.5)


# Catches a collapsed cast card losing its name, color, editable voice, line count or base effect chip, a save's note hiding in the
# folded part, or settings left showing when it folds.
def test_a_collapsed_cast_card_keeps_one_editable_row(client):
    http, _ = client
    card = {"voice": "built-in", "names": "", "description": "lean", "base_effect": "aged", "base_strength": "0.5"}

    saved = http.post("/story/alpha/cast/Holmes", data=card).text
    compact = saved.partition('<div class="row compact">')[2].partition("</div>")[0]

    assert 'data-collapse="cast:alpha"' in saved and "toggleCollapsed" in compact
    assert ">Holmes</h3>" in compact and 'type="color"' in compact and '<select name="voice"' in compact
    assert 'class="subtext collapsed-only"' in compact and ">1 line</span>" in compact
    assert "♪ aged 0.5" in compact and "Saved Holmes" in compact
    assert '<div class="row expanded-only">\n      <label>Also called' in saved
    assert 'class="row top expanded-only"' in saved and 'class="expanded-only" hx-preserve' in saved


# Catches the cast sort reading the wrong line counts or appearance order, or the narrator not staying pinned first.
def test_cast_cards_carry_what_the_sort_orders_by(client):
    http, _ = client
    page = http.get("/story/alpha/cast").text
    saved = http.post("/story/alpha/cast/Holmes", data={"voice": "built-in", "names": "", "description": "lean"}).text

    assert 'data-name="narrator" data-cast="0" data-lines="2" data-first="1" data-pinned' in page
    assert 'data-name="Holmes" data-cast="1" data-lines="1" data-first="0">' in page
    assert 'data-name="Holmes" data-cast="1" data-lines="1" data-first="0">' in saved
    assert 'data-sort-for="cast-cards"' in page and 'data-sort-key="cast-sort:alpha"' in page


# Catches a chunk queued for a new take still offering ↻ to queue it again, not showing it's waiting, or its stop
# button stopping some other job.
def test_a_chunk_waiting_on_a_render_shows_it_and_offers_to_stop_that_job(client, monkeypatch):
    http, work = client
    story = Story(work / "alpha")
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=[
        Chunk(id=f"c{p}", paragraph=p, speaker="narrator", delivery="neutral", kind="narration",
              parts=[ChunkPart(span_id=f"p{p}s0", text=f"Line {p}.")], pause_after=0.9) for p in (0, 1)],
        sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    queued = []
    monkeypatch.setattr(webapp.runner, "submit", lambda *job: queued.append(job) or Job(7, *job))

    http.post("/story/alpha/chunks/rerender", data={"numbers": "2"})
    monkeypatch.setattr(webapp.runner, "jobs", [Job(7, *queued[0])])
    rows = {row.partition('"')[0]: row for row in http.get("/story/alpha/chunks").text.split('id="chunk-')[1:]}

    assert "queued…" in rows["2"] and 'hx-post="/jobs/7/stop"' in rows["2"] and 'hx-post="/story/alpha/chunks/rerender"' not in rows["2"]
    assert "queued…" not in rows["1"] and "/jobs/7/stop" not in rows["1"] and 'hx-post="/story/alpha/chunks/rerender"' in rows["1"]


# Catches a render job needing Chatterbox when every chunk already has its audio (it only stitches then), or not
# needing it when a chunk has none.
def test_a_render_job_needs_chatterbox_only_while_chunks_lack_audio(client, monkeypatch):
    _, work = client
    story = Story(work / "alpha")
    lines = [Chunk(id=f"c{i}", paragraph=i, speaker="narrator", delivery="neutral", kind="narration",
                   parts=[ChunkPart(span_id=f"p{i}s0", text=f"He glanced over at window {i}.")], pause_after=0.9) for i in (0, 1)]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    story.write_render_options(RenderOptions(retry=False))
    monkeypatch.setattr(pipeline, "load_settings", lambda: Settings())
    step = pass_step(story, "render", {"continuity": "rolling"}, stale_only=False)
    command = step.prepare()

    before = step.needs_service(command)
    render.StoryRenderer(story, story.render_settings(), retry=False).render(PausesThenFine(), lines, [None, None])

    assert step.service == "chatterbox" and before is True
    assert step.needs_service(command) is False


# Catches the broken filter showing other chunks, an active filter's chip vanishing once nothing matches it (leaving no
# way to clear it), or the broken chunks' render, all at once or one chunk's ↻, going out without retries when the
# story has them off.
def test_broken_chunks_filter_and_render_again_with_retries(client, monkeypatch):
    http, work = client
    story = Story(work / "alpha")
    lines = [Chunk(id=f"c{i}", paragraph=i, speaker="narrator", delivery="neutral", kind="narration",
                   parts=[ChunkPart(span_id=f"p{i}s0", text=f"He glanced over at window {i}.")], pause_after=0.9) for i in (0, 1)]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    story.write_render_options(RenderOptions(retry=False))
    render.StoryRenderer(story, story.render_settings(), retry=False).render(PausesThenFine(), lines, [None, None])
    queued = []
    monkeypatch.setattr(webapp.runner, "submit", lambda *job: queued.append(job) or Job(1, *job))

    broken = http.get("/story/alpha/chunks", params={"state": "broken"}).text
    emptied = http.get("/story/alpha/chunks", params={"state": "outdated"}).text
    http.post("/story/alpha/chunks/rerender-broken")

    assert 'id="chunk-1"' in broken and 'id="chunk-2"' not in broken
    assert 'hx-vals=\'{"numbers": "1", "retry": "1"}\'' in broken
    assert 'class="chip active"' in emptied and "<b>outdated</b> 0" in emptied and "Show every chunk" in emptied
    [(_, _, _, [step])] = queued
    command = step.prepare()
    assert command[command.index("--only") + 1] == "1" and "--retry" in command


# Catches a trial effect or strength needing the line spoken again instead of re-treating the take playing, the player
# not changing, an edit to the effect on the Effects page not reaching the preview, or a take from outside the story
# being played.
def test_a_preview_replays_its_take_through_a_trial_effect_without_speaking_again(client, monkeypatch, effect_library):
    http, work = client
    story = Story(work / "alpha")
    spoken = []

    def fake_speak(tts_url, text, reference, sampling, folder, stem):
        spoken.append(text)
        folder.mkdir(parents=True, exist_ok=True)
        sf.write(folder / f"{stem}_take.wav", speech(2.0), 24000)
        return folder / f"{stem}_take.wav"
    monkeypatch.setattr(views, "speak", fake_speak)
    take = views.preview_clip(story, "http://tts", "Holmes", "neutral", "dialogue", "Hi there.")
    form = {"delivery": "neutral", "kind": "dialogue", "line": "Hi there.", "source": str(take)}
    playing = lambda html: Path(unquote(re.search(r'src="/media\?p=([^&"]+)', html).group(1)))
    seconds = lambda effect, strength: sf.info(playing(http.post("/story/alpha/cast/Holmes/preview/heard",
                                               data={**form, "effect": effect, "strength": strength}).text)).duration

    plain, big = seconds("", 1), seconds("size", 0.5)
    library = load_library()
    slower_size = library.effects[1].model_copy(update={"steps": [step("tempo", percent=-40)]})
    save_library(save_effect(library, slower_size, "size"))
    slower = seconds("size", 0.5)
    outside = http.post("/story/alpha/cast/Holmes/preview/heard", data={**form, "source": "/etc/hostname", "effect": "size"}).text

    assert spoken == ["Hi there."]
    assert big > plain and slower > big
    assert "previews or chunks any more" in outside and "/media?p=" not in outside


# Catches a broken take with no badge to say why, or one you accepted as it is going back to broken on the chunk list
# or when broken chunks are re-checked.
def test_a_broken_take_shows_its_length_and_stays_current_once_accepted(client):
    http, work = client
    story = Story(work / "alpha")
    text = "He glanced over at the window."
    lines = [Chunk(id="c0", paragraph=0, speaker="Holmes", delivery="neutral", kind="dialogue",
                   parts=[ChunkPart(span_id="p0s0", text=text)], pause_after=0.9)]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    flagged = lambda wav, rate, said: (said.replace("window", "widow"), ["window → widow"])
    render.StoryRenderer(story, story.render_settings(), flagged, retry=False).render(RunawayThenFine(), lines, [None])
    state = lambda: views.story_chunk_states(story, lines, views.cast_of(story))[0][0]
    broken, page = state(), http.get("/story/alpha/chunks").text

    accepted = http.post("/story/alpha/chunks/accept", data={"number": "1"})
    http.post("/story/alpha/chunks/recheck")

    assert broken == "broken" and ">too long</span>" in page and "window → widow" in page
    assert "Accepted chunk 1" in accepted.text and state() == "current"
    assert "accept as is" not in http.get("/story/alpha/chunks").text


# Catches a glide start needing an effect, its later lines not offering to end it (or not opening on the strength it
# glides from), a start nothing ends not being flagged, or an end not gliding the lines between and its own line into it.
def test_a_glide_starts_on_one_line_and_is_ended_on_a_later_one(client):
    http, work = client
    story = Story(work / "alpha")
    story.write_cast(CAST.model_copy(update={"characters": [CAST.characters[0].model_copy(update={"base_effect": "size", "base_strength": 0.2})]}))
    for p in (2, 3):
        story.save_attributed(attributed(p, line(f"p{p}s0", "dialogue", "Quite so, Watson.", "Holmes")))
    line_of = lambda page, span: page.partition(f'id="line-{span}"')[2].partition('<div class="line')[0]

    started = http.post("/story/alpha/script/p0s0/effect", data={"speaker": "Holmes", "effect": "kazoo", "glide": "start"})
    open_glide = http.get("/story/alpha/script").text
    ended = http.post("/story/alpha/script/p3s0/effect", data={"speaker": "Holmes", "effect": "size", "strength": "1", "glide": ""})
    closed = http.get("/story/alpha/script").text

    assert started.headers["HX-Refresh"] == "true"
    assert "♪ Holmes → glide starts" in line_of(open_glide, "p0s0") and "glide not ended" in line_of(open_glide, "p0s0")
    waiting = line_of(open_glide, "p2s0")
    assert "♪ gliding from ¶ 0" in waiting and 'id="glide-end-p2s0"' in waiting and "♪ size 0.2<" in waiting
    assert re.search(r'id="glide-end-p2s0".*?<option value="size"[^>]*selected.*?name="strength"[^>]*value="0.2"', waiting, re.S)
    assert ended.headers["HX-Refresh"] == "true" and "glide not ended" not in closed
    assert re.search(r"♪ size 0.2→[\d.]+<", line_of(closed, "p0s0")) and re.search(r"♪ size [\d.]+→[\d.]+<", line_of(closed, "p2s0"))
    assert re.search(r"♪ size 0\.[\d]+→1<", line_of(closed, "p3s0")) and "gliding from" not in line_of(closed, "p3s0")


# Catches a script voice change outdating chunks (a Chatterbox re-render), reaching the wrong speaker's chunks or ones
# before its line, chunk players not playing the treated copy (denoised, and through the effect where the script says),
# a glide not reaching the chunk as one or an unknown glide being kept, or the change missing from the Cast and
# Segments tabs; and removing it or turning denoise off not taking the chunks back.
def test_a_script_voice_change_reaches_the_speakers_later_chunks_and_shows_on_cast_and_segments(client):
    http, work = client
    story = Story(work / "alpha")
    lines = [Chunk(id=f"c{i}", paragraph=int(span[1]), speaker=speaker, delivery="neutral", kind=kind,
                   parts=[ChunkPart(span_id=span, text=f"He glanced over at window {i}.")], pause_after=0.9)
             for i, (span, speaker, kind) in enumerate([("p0s0", "Holmes", "dialogue"), ("p0s1", "narrator", "narration"),
                                                        ("p1s0", "narrator", "dialogue")])]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    render.StoryRenderer(story, story.render_settings(), retry=False).render(PausesThenFine(), lines, [None] * 3)
    states = lambda: [s for s, _ in views.story_chunk_states(story, lines, views.cast_of(story))]
    rendered = states()

    saved = http.post("/story/alpha/script/p0s1/effect", data={"speaker": "narrator", "effect": "telephone", "strength": "0.8", "glide": "line"})
    refused = http.post("/story/alpha/script/p0s1/effect", data={"speaker": "narrator", "effect": "kazoo", "strength": "1"}).text
    no_glide = http.post("/story/alpha/script/p0s1/effect", data={"speaker": "narrator", "effect": "telephone", "glide": "swoop"}).text
    chunk_rows = http.get("/story/alpha/chunks").text.split('class="chunk')[1:]
    cast, script = http.get("/story/alpha/cast").text, http.get("/story/alpha/script").text
    filtered = http.get("/story/alpha/segments", params={"show": "effects"}).text
    http.post("/story/alpha/script/p0s1/effect", data={"speaker": "narrator", "remove": "1"})
    unchanged = http.get("/story/alpha/chunks").text
    http.post("/story/alpha/output-options", data={})
    as_rendered = http.get("/story/alpha/chunks").text

    assert saved.headers["HX-Refresh"] == "true" and states() == rendered and "No effect called kazoo" in refused
    assert [i for i, row in enumerate(chunk_rows) if "♪ telephone 0→0.8" in row] == [2] and "no glide called swoop" in no_glide
    assert all("/audio/heard/" in row for row in chunk_rows)
    assert "¶ 0 · p0s1" in cast and "telephone 0.8 (glide over this line)" in cast
    assert "♪ narrator → telephone 0.8 (glide over this line)" in script
    assert 'href="/story/alpha/script?at=0#line-p0s1"' in cast
    assert 'id="paragraph-0"' in filtered and 'id="paragraph-1"' not in filtered
    assert story.voice_changes() == [] and "♪ telephone" not in unchanged and unchanged.count("/audio/heard/") == 3
    assert "/audio/heard/" not in as_rendered


# Catches a line overlay reaching other lines or narration, wiping the story's voice changes (they share a file) or being
# wiped by them, not showing on its line and chunk, or not going away with ×.
def test_a_line_overlay_reaches_only_its_spoken_line_and_keeps_the_voice_changes(client):
    http, work = client
    story = Story(work / "alpha")
    lines = [Chunk(id=f"c{i}", paragraph=int(span[1]), speaker=speaker, delivery="neutral", kind=kind,
                   parts=[ChunkPart(span_id=span, text=f"He glanced over at window {i}.")], pause_after=0.9)
             for i, (span, speaker, kind) in enumerate([("p0s0", "Holmes", "dialogue"), ("p0s1", "narrator", "narration"),
                                                        ("p1s0", "narrator", "dialogue")])]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    render.StoryRenderer(story, story.render_settings(), retry=False).render(PausesThenFine(), lines, [None] * 3)

    http.post("/story/alpha/script/p0s0/effect", data={"speaker": "narrator", "effect": "pitch", "strength": "0.5"})
    saved = http.post("/story/alpha/script/p1s0/overlay", data={"effect": "telephone", "strength": "0.8"})
    narration = http.post("/story/alpha/script/p0s1/overlay", data={"effect": "telephone", "strength": "1"}).text
    http.post("/story/alpha/script/p0s0/effect", data={"speaker": "Holmes", "effect": "aged", "strength": "1"})
    script = http.get("/story/alpha/script").text
    chunk_rows = http.get("/story/alpha/chunks").text.split('class="chunk')[1:]
    http.post("/story/alpha/script/p1s0/overlay", data={"remove": "1"})

    assert saved.headers["HX-Refresh"] == "true" and "Overlays go on spoken lines" in narration
    assert [o.span_id for o in Story(work / "alpha").line_overlays()] == [] and len(story.voice_changes()) == 2
    assert [i for i, row in enumerate(chunk_rows) if "+ telephone 0.8" in row] == [2] and "♪ pitch 0.5" in chunk_rows[2]
    line = script.partition('id="line-p1s0"')[2]
    assert "+ telephone 0.8 on this line" in line and re.search(r'id="overlay-set-p1s0".*?<option value="telephone"[^>]*selected', line, re.S)
    assert "+ telephone" not in script.partition('id="line-p1s0"')[0]


# Catches the Effects page having nothing to try an effect on before any voice is added, the built-in narration not
# playing through the draft, or a file outside the list being played.
def test_an_effect_can_be_tried_on_the_built_in_narration_with_no_voices(client, monkeypatch, tmp_path):
    from story_speak.web.effects_views import SAMPLE_CLIP

    _, work = client
    http = TestClient(webapp.app)
    monkeypatch.setattr(webapp, "settings", lambda: Settings(work_root=str(work), voices=str(tmp_path / "no-voices")))
    draft = {"original": "telephone", "name": "telephone", "step_transform": "lowpass", "step0_hz": "3400", "strength": "1"}

    page = http.get("/effects?edit=telephone").text
    heard = http.post("/effects/preview", data={**draft, "sample": str(SAMPLE_CLIP)}).text
    outside = http.post("/effects/preview", data={**draft, "sample": "/etc/hostname"}).text

    assert f'<option value="{SAMPLE_CLIP}"' in page and "built-in narration (LibriVox)" in page
    played = Path(unquote(re.search(r'src="/media\?p=([^&"]+)', heard).group(1)))
    assert sf.info(played).duration == pytest.approx(sf.info(SAMPLE_CLIP).duration, abs=0.05)
    assert http.get(re.search(r'src="([^"]+)"', heard).group(1)).status_code == 200
    assert "Pick a sample clip from the list" in outside


# Catches the Effects page losing a draft's steps as you edit it (a step added, moved, retyped or removed), a preview
# not playing the draft as it stands, a saved effect not reaching the library or the Script tab's choices, a rename or
# delete of an effect a story uses going through, and an unused one not deleting.
def test_an_effect_is_built_step_by_step_previewed_and_saved(client, monkeypatch, tmp_path):
    http, work = client
    voices = tmp_path / "library"
    (voices / "warm-narrator").mkdir(parents=True)
    sf.write(voices / "warm-narrator" / "default.wav", speech(1.0), 24000)
    monkeypatch.setattr(webapp, "settings", lambda: Settings(work_root=str(work), voices=str(voices)))
    draft = {"original": "", "name": "walkie-talkie", "description": "A field radio.", "sample": str(voices / "warm-narrator" / "default.wav")}

    page = http.get("/effects").text
    added = http.post("/effects/editor", data={**draft, "action": "add", "add_transform": "highpass"}).text
    second = http.post("/effects/editor", data={**draft, "step_transform": "highpass", "step0_hz": "500", "action": "add",
                                                 "add_transform": "overdrive"}).text
    moved = http.post("/effects/editor", data={**draft, "step_transform": ["highpass", "overdrive"], "step0_hz": "500",
                                                "step1_drive": "0.6", "action": "up:1"}).text
    steps = {"step_transform": ["overdrive", "highpass"], "step0_drive": "0.6", "step1_hz": "500", "max_strength": "2"}
    widened = http.post("/effects/editor", data={**draft, **steps, "signed": "1", "strength": "1.5", "action": "refresh"}).text
    too_far = http.post("/effects/save", data={**draft, **steps, "max_strength": "4"}).text
    preview = http.post("/effects/preview", data={**draft, **steps, "strength": "1.5"}).text
    saved = http.post("/effects/save", data={**draft, **steps})
    kept = effect_named(load_library(), "walkie-talkie")
    story = Story(work / "alpha")
    story.write_voice_changes([VoiceChange(paragraph=0, span_id="p0s0", speaker="Holmes", effect="walkie-talkie", strength=1)])
    renamed = http.post("/effects/save", data={**draft, **steps, "original": "walkie-talkie", "name": "radio"}).text
    in_use = http.post("/effects/delete", data={"effect": "walkie-talkie"}).text
    story.write_voice_changes([])
    deleted = http.post("/effects/delete", data={"effect": "walkie-talkie"})

    assert all(f'href="/effects?edit={e.name}"' in page for e in BUILT_IN)
    assert added.count('name="step_transform"') == 1 and 'name="step0_hz"' in added
    assert second.count('name="step_transform"') == 2 and re.search(r'name="step0_hz"[^>]*value="500"', second)
    assert moved.index('name="step0_drive"') < moved.index('name="step1_hz"')
    assert '<audio controls autoplay src="/media?p=' in preview and "effect-previews" in unquote(preview)
    assert saved.headers["HX-Redirect"] == "/effects?edit=walkie-talkie"
    assert re.search(r'type="range" name="strength" min="-2.0" max="2.0" step="0.025" value="1.5"', widened)
    assert "Max strength goes from 1 (the chain as built) to 3, not 4" in too_far
    assert kept and kept.steps == [step("overdrive", drive=0.6), step("highpass", hz=500)] and kept.max_strength == 2
    assert "can&#39;t be renamed" in renamed and "alpha: 1 voice change" in in_use
    assert deleted.headers["HX-Redirect"] == "/effects" and effect_named(load_library(), "walkie-talkie") is None


# Catches Revert showing on an effect as saved (or hiding once a redraw changed it), and the strength slider or a
# step's setting not re-hearing the playing preview, or the preview not marked as the clip it plays so the player can
# carry on where it was; and a glide preview playing a fixed strength, a redraw dropping its glide, or a glide past the
# effect's range playing.
def test_the_effect_editor_offers_revert_and_rehears_a_playing_preview(client, monkeypatch, tmp_path):
    from story_speak.web.effects_views import SAMPLE_CLIP

    _, work = client
    http = TestClient(webapp.app)
    monkeypatch.setattr(webapp, "settings", lambda: Settings(work_root=str(work), voices=str(tmp_path / "no-voices")))
    telephone = effect_named(load_library(), "telephone")
    form = {"original": "telephone", "name": "telephone", "description": telephone.description, "action": "refresh",
            "step_transform": [s.transform for s in telephone.steps],
            **{f"step{n}_{key}": str(value) for n, s in enumerate(telephone.steps) for key, value in s.params.items()}}
    revert = r'<button type="button" class="revert"\s+(hidden)?\s*onclick'

    opened = http.get("/effects?edit=telephone").text
    unchanged = http.post("/effects/editor", data=form).text
    changed = http.post("/effects/editor", data={**form, "action": "remove:0"}).text
    heard = http.post("/effects/preview", data={**form, "sample": str(SAMPLE_CLIP), "strength": "0.5"}).text
    gliding = {**form, "sample": str(SAMPLE_CLIP), "strength": "0", "glide": "1", "strength_end": "1"}
    glided = http.post("/effects/preview", data=gliding).text
    unticked = http.post("/effects/preview", data={**gliding, "glide": ""}).text
    too_far = http.post("/effects/preview", data={**gliding, "strength_end": "2"}).text
    redrawn = http.post("/effects/editor", data=gliding).text

    assert re.search(revert, opened).group(1) and re.search(revert, unchanged).group(1)
    assert not re.search(revert, changed).group(1)
    assert re.search(r'type="range" name="strength"[^>]*hx-post="/effects/preview"[^>]*hx-trigger="input changed', opened)
    assert re.search(r'name="step0_\w+"[^>]*hx-post="/effects/preview"', opened)
    assert f'data-keep="{SAMPLE_CLIP}"' in heard
    played = lambda page: Path(unquote(re.search(r'src="/media\?p=([^&"]+)', page).group(1)))
    assert played(glided) != played(unticked) and played(glided).exists()
    assert "telephone takes a strength from 0 to 1, not 2" in too_far
    assert re.search(r'name="glide" value="1"\s+checked', redrawn) and re.search(r'name="strength_end"[^>]*value="1"', redrawn)


# Catches a hand edit on the Clean tab not reaching cleaned.txt (which segment reads), leaving the paragraph flagged, or
# leaving its clean question open to overwrite the edit later.
def test_editing_a_cleaned_paragraph_reaches_segment_and_answers_its_question(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="'Hi,' she said.", cleaned=["Hi, she said."], problems=[f"{LOST_QUOTES}: 1 → 0"]))
    story.record_question(CleanReview().question(story.cleaned()[0]), "open")

    form = http.get("/story/alpha/clean/0", params={"edit": "1"}).text
    card = http.post("/story/alpha/clean/0", data={"choice": "e", "text": '"Hi," she said.\n\n"Bye."'}).text

    assert 'id="clean-edit-0"' in form and "Hi, she said.</textarea>" in form
    assert "Run segment" in card and "badge warn" not in card
    assert story.cleaned_text() == '"Hi," she said.\n\n"Bye."\n'
    assert story.open_questions("clean") == []


# Catches a flagged card comparing the original with itself instead of showing the rewrite its flags are about.
def test_a_flagged_card_shows_the_rewrite_and_accept_applies_it(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="He waited 6 hours.", cleaned=["He waited 6 hours."],
                                        rewrite=["He waited for hours."], problems=["numbers missing: 6"]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="Then the bell rang.", cleaned=["Then the bell rang."]))

    tab = http.get("/story/alpha/clean").text
    flagged = http.get("/story/alpha/clean", params={"show": "flagged"}).text
    accepted = http.post("/story/alpha/clean/0", data={"choice": "a"}).text

    assert "<ins>for</ins>" in tab and "the script uses the original until you accept it" in tab
    assert 'class="neighbour"' not in tab and re.search(r'class="neighbour"[^>]*>Then the bell rang\.', flagged)
    assert story.cleaned()[0].cleaned == ["He waited for hours."] and "badge warn" not in accepted


# Catches Clean again cleaning the whole story or the edit not being saved before it's cleaned again, and a card that
# doesn't show it's being cleaned (or keeps offering to clean it again meanwhile).
def test_a_paragraph_cleans_again_from_its_card_from_the_story_or_from_your_edit(client, monkeypatch):
    http, work = client
    story = Story(work / "alpha")
    story.write_original("teh cat sat.\n\nteh dog ran.\n")
    story.save_cleaned(CleanedParagraph(paragraph=1, original="teh dog ran.", cleaned=["The dog ran."]))
    submitted = []

    def submit(*job):
        submitted.append(Job(len(submitted) + 1, *job))
        webapp.runner.jobs.append(submitted[-1])
        return submitted[-1]
    monkeypatch.setattr(webapp.runner, "submit", submit)

    again = http.post("/story/alpha/clean/1/again").text
    edited = http.post("/story/alpha/clean/1/again", data={"text": "The dog ran, fast."}).text
    commands = [job.steps[0].prepare() for job in submitted]

    assert "cleaning…" in again and ">Clean again</button>" not in again and "the story&#39;s text" in again
    assert "your edit" in edited and [r.cleaned for r in story.cleaned() if r.paragraph == 1] == [["The dog ran, fast."]]
    assert [c[c.index("--only"):] for c in commands] == [["--only", "1"], ["--only", "1", "--from-cleaned"]]
    assert [job.steps[0].targets for job in submitted] == [("1",), ("1",)]


# Catches a hand edit to a segment not sending its paragraph back to attribute, a skipped span still reaching the
# script, quotes typed into a span not splitting it, and an edit outliving a segment run that gave the paragraph new text.
def test_editing_a_segment_span_sends_just_its_paragraph_back_to_attribute(client):
    http, work = client
    story = Story(work / "alpha")
    texts = ['"Who is it?" she asked.', "Just me.", "She told him she was leaving."]
    story.write_segments([SegmentedParagraph(paragraph=i, text=t, spans=split_spans(t, i)) for i, t in enumerate(texts)])
    story.save_attributed(attributed(0, line("p0s0", "dialogue", "Who is it?", "Holmes"), line("p0s1", "narration", "she asked.", "narrator")))
    story.save_attributed(attributed(1, line("p1s0", "narration", "Just me.", "narrator")))
    story.save_attributed(attributed(2, line("p2s0", "narration", texts[2], "narrator")))

    card = http.post("/story/alpha/paragraphs/1/spans/p1s0", data={"text": "“Just me.”", "kind": "dialogue"}).text
    http.post("/story/alpha/paragraphs/0/spans/p0s1", data={"kind": "narration", "skip": "1"})

    script = {row.paragraph: row for row in story.script_segments()}
    assert "to attribute again" in card and ">edited</span>" in card
    assert [(s.kind, s.text) for s in script[1].spans] == [("dialogue", "Just me.")]
    assert [s.id for s in script[0].spans] == ["p0s0"]
    assert story.unattributed() == [0, 1]
    http.post("/story/alpha/paragraphs/2/spans/p2s0", data={"text": "She told him, “I'm leaving.”", "kind": "narration"})
    split = next(row for row in story.script_segments() if row.paragraph == 2)
    assert [(s.id, s.kind, s.text) for s in split.spans] == [("p2s0a", "narration", "She told him,"), ("p2s0b", "dialogue", "I'm leaving.")]
    story.write_segments([SegmentedParagraph(paragraph=1, text="Only me.", spans=split_spans("Only me.", 1))])
    assert 1 not in story.segment_edits()


# Catches the paragraph card's fixes for bad segmentation not reaching the script: Not speech on a stale quoted term,
# Speech on narration the quotes missed, and Re-split putting the paragraph back as the current segmenter splits it.
def test_fixing_bad_segmentation_from_the_paragraph_card(client):
    http, work = client
    story = Story(work / "alpha")
    text = 'A trip as a "mini-vacation." After that, shows.'
    stale = [Span(id="p0s0", kind="narration", text="A trip as a"), Span(id="p0s1", kind="dialogue", text="mini-vacation."),
             Span(id="p0s2", kind="narration", text="After that, shows.")]
    story.write_segments([SegmentedParagraph(paragraph=0, text=text, spans=stale)])

    card = http.post("/story/alpha/paragraphs/0/spans/p0s1/not-speech").text
    joined = story.script_segments()[0].spans
    spoken = http.post("/story/alpha/paragraphs/0/spans/p0s0/speech").text
    made_speech = story.script_segments()[0].spans
    http.post("/story/alpha/paragraphs/0/spans/p0s0", data={"text": '"A trip" as a', "kind": "narration"})
    resplit = http.post("/story/alpha/paragraphs/0/resplit").text

    assert "Joined into the narration" in card and ">Re-split</button>" in card and "/spans/p0s0/speech" in card
    assert [(s.kind, s.text) for s in joined] == [("narration", 'A trip as a "mini-vacation." After that, shows.')]
    assert "Made a dialogue line" in spoken and "/spans/p0s0/not-speech" in spoken
    assert [(s.kind, s.text) for s in made_speech] == [("dialogue", 'A trip as a "mini-vacation." After that, shows.')]
    assert "Split again" in resplit
    assert [(s.kind, s.text) for s in story.script_segments()[0].spans] == [("narration", text)]


# Catches a delivery change in the preview throwing away the line you typed.
def test_changing_the_preview_delivery_keeps_the_typed_line(client):
    http, _ = client

    preview = http.get("/story/alpha/cast/Holmes/sample", params={"delivery": "amused", "line": "Hello  there, my friend."}).text

    assert '<textarea name="line" rows="2">Hello there, my friend.</textarea>' in preview
    assert '<option selected>amused</option>' in preview


# Catches Sample from script coming back empty with no word on why, before the chunk pass has run, or the preview's
# effect picker getting its htmx attributes escaped, so trying an effect posts nowhere.
def test_sampling_before_chunking_says_chunks_are_needed(client):
    http, _ = client

    preview = http.get("/story/alpha/cast/Holmes/sample", params={"pick": "random"}).text

    assert "needs chunks; run the chunk pass first" in preview
    assert 'hx-post="/story/alpha/cast/Holmes/preview/heard" hx-trigger="change"' in preview and "&#34;" not in preview


# Containers with hx-get and no hx-trigger: htmx then fetches on any click inside them, swapping away whatever you were
# doing (the lab's waveform editor once reloaded on every click).
def reloads_on_click(page: str) -> list[str]:
    containers = re.findall(r"<(?:div|section)\b[^>]*>", page)
    return [tag[:80] for tag in containers if "hx-get" in tag and "hx-trigger" not in tag]


# Catches a kept clip losing its way back to the recording (source, time range, analysis region), or keeping writing the
# wrong file into the voice folder.
# Forms without an id, ids used more than once, and ids "#id" can't select: the page keeps unsent values per form id, so
# a missing or shared id lets one row's value spill into others (every segment row's delivery once followed the one you
# picked), and htmx finds hx-preserve elements by "#id", so a name with a dot or apostrophe in one broke every swap after
# it (the Cast tab's buttons died after a delete until a reload).
def id_problems(page: str) -> tuple[list[str], list[str], list[str]]:
    missing = [tag[:80] for tag in re.findall(r"<form\b[^>]*>", page) if not re.search(r'\sid="', tag)]
    ids = re.findall(r'\sid="([^"]+)"', page)
    unselectable = sorted({i for i in ids if not re.fullmatch(r"[A-Za-z][\w-]*", i)})
    return missing, sorted({i for i in ids if ids.count(i) > 1}), unselectable


# Catches a script or stylesheet linked without its version, which lets browsers keep running a cached copy after an
# edit (a delivery change once did nothing until a hard refresh).
def test_static_files_are_linked_with_their_version(client):
    http, _ = client
    for url in ("/story/alpha/script", "/voices"):
        page = http.get(url).text
        assert re.findall(r'"/static/[^"?]+"', page) == []
        assert re.search(r'/static/app\.js\?v=\d+', page)


# Catches a failed job whose banner can't open its log in place, a log dialog that shows the wrong job's log, one that can't
# be copied, or one that autoscrolls, which pulled it down every time the banner refreshed while you selected text.
def test_a_failed_jobs_log_opens_from_the_banner(client, monkeypatch, tmp_path):
    http, _ = client
    log = tmp_path / "match.log"
    log.write_text("Fingerprinting...\nModuleNotFoundError: No module named 'resampy'\n")
    failed = Job(7, "voice", "baritone", tmp_path, [], status="failed", current="match", log=log,
                 message="match exited with 1.", finished=time.time())
    monkeypatch.setattr(webapp.runner, "jobs", [failed])

    assert "htmx.ajax('GET', '/jobs/7/log'" in http.get("/banner").text
    dialog = http.get("/jobs/7/log").text
    assert "<dialog data-modal" in dialog and "No module named &#39;resampy&#39;" in dialog
    assert 'onclick="copyLog(this)"' in dialog and "data-follow" not in dialog
    assert 'querySelectorAll("pre.log[data-follow]")' in (Path(webapp.__file__).parent / "static" / "app.js").read_text()
    assert http.get("/jobs/8/log").status_code == 404


# Catches a dismissed banner coming back on the next poll (it re-renders every 2 s from the server).
def test_a_finished_jobs_banner_stays_dismissed(client, monkeypatch, tmp_path):
    http, _ = client
    failed = Job(7, "voice", "baritone", tmp_path, [], status="failed", current="match", finished=time.time())
    monkeypatch.setattr(webapp.runner, "jobs", [failed])

    assert "/jobs/7/dismiss" in http.get("/banner").text
    http.post("/jobs/7/dismiss")
    assert "baritone" not in http.get("/banner").text


# Catches a form shipped without an id, or a repeated row reusing one, on any page with forms.
def test_every_form_has_an_id_and_no_id_repeats_on_a_page(client, monkeypatch):
    http, _, _ = new_voice(client, monkeypatch)
    http.post("/story/alpha/characters", data={"character": "Mrs. O'Brien"})
    for start in (0.0, 3.0):
        http.post("/voices/studio-interview/sources/s1/segments", data={"start": start, "end": start + 2.5})
    pages = [f"/story/alpha/{tab}" for tab in views.TABS]
    pages += ["/voices", "/voices/studio-interview", "/settings", "/stories"]

    problems = {url: id_problems(http.get(url).text) for url in pages}

    assert {url: found for url, found in problems.items() if found != ([], [], [])} == {}
    assert http.get("/voices/studio-interview").text.count('id="segment-add-') >= 3


# Catches a branch started from the Chapters tab that its ~ name doesn't reach, a Lab whose forms lack ids or that
# refetches itself on a click, a scene's direction or ↺ from a turn not reaching the plan job, a turn edit accepted while
# that scene's job is queued (the job would overwrite it), a second scene started over an unwritten one, a branch's tabs
# that fail or offer cast edits that belong to the story, the picker or the story's Cast tab leaving the branch out, and
# the scenes not becoming the branch's script.
def test_a_branch_starts_from_a_chapter_and_is_worked_in_the_lab(client, monkeypatch):
    http, work = client
    story = make_story(work)
    name = "bohemia~the-second-stain"
    queued = []
    monkeypatch.setattr(webapp, "submit_passes", lambda runner, story, passes, options: queued.append((passes, options))
                        or types.SimpleNamespace(label=f"{'+'.join(passes)} on {story.name}"))

    started = http.post("/story/bohemia/branches", data={"start": 2, "title": "The Second Stain"})
    http.post(f"/story/{name}/lab/setup", data={"title": "The Second Stain", "premise": "A night in the study.",
                                                "characters": ["Holmes"], "follows": "0"})
    first = http.post(f"/story/{name}/lab/scenes", data={"direction": "Holmes settles in the study", "write": "1"})
    branch = story_named(work, name)
    assert isinstance(branch, Branch)

    assert started.headers["HX-Redirect"] == f"/story/{name}/lab"
    assert f'href="/story/{name}/lab">↳ The Second Stain' in http.get("/story/bohemia/chapters").text
    assert queued == [(["plan", "populate"], {"scene": "s1"})] and "Queued plan+populate" in first.text
    assert "written yet. Write it, or delete it" in http.post(f"/story/{name}/lab/scenes", data={"direction": "Morning"}).text
    branch.save_scene(Scene(id="s1", direction="Holmes settles in the study", turns=[
        Turn(id="t1", speaker="narrator", kind="narration", intent="The study is cold.", text="The study was cold."),
        Turn(id="t2", speaker="Holmes", kind="dialogue", intent="Holmes says goodnight.", delivery="tender")]))
    lab = http.get(f"/story/{name}/lab").text
    assert id_problems(lab) == ([], [], []) and reloads_on_click(lab) == []
    assert "Holmes settles in the study" in lab and "The study was cold." in lab and "A night in the study." in lab
    assert "Out of date" not in lab and "copyPrompt(" in lab

    http.post(f"/story/{name}/lab/scenes/s1/turns", data={"turn": "t2", "speaker": "Holmes", "kind": "dialogue",
                                                         "intent": "Holmes says goodnight to no one.", "delivery": "tender",
                                                         "text": '"Night," Holmes said.'})
    http.post(f"/story/{name}/lab/scenes/s1/plan", data={"start": "t2", "direction": "Holmes can't sleep"})
    http.post(f"/story/{name}/lab/scenes/s1/write", data={"turn": "t2"})
    http.post(f"/story/{name}/lab/scenes/s1/write", data={"turn": "t2", "extend": "1"})
    assert branch.scenes()[0].turns[1].text == '"Night," Holmes said.' and branch.scenes()[0].direction == "Holmes can't sleep"
    assert queued[1:] == [(["plan"], {"scene": "s1", "start": "t2"}), (["populate"], {"scene": "s1", "only": "t2"}),
                          (["populate"], {"scene": "s1", "only": "t2", "extend": True})]
    assert PASS_ARGUMENTS["populate"](work, queued[-1][1])[3:] == ["--scene", "s1", "--only", "t2", "--extend"]
    prompt = http.post(f"/story/{name}/lab/scenes/s1/prompt/t2")
    assert prompt.text.startswith("System:\nYou narrate") and "\n\nAssistant:\nThe study was cold.\n\nUser:\n" in prompt.text
    assert prompt.text.endswith("\n\nAssistant:\n")
    assert http.post(f"/story/{name}/lab/scenes/s1/prompt/t9").status_code == 400

    monkeypatch.setattr(webapp.runner, "jobs", [Job(9, "story", name, work, [Step("plan", "llama", lambda: None, ("s1",))])])
    refused = http.post(f"/story/{name}/lab/scenes/s1/turns", data={"turn": "t1", "intent": "x", "text": "Mine."})
    assert "Scene 1 is queued to plan" in refused.text and branch.scenes()[0].turns[0].text == "The study was cold."
    assert "readonly" in http.get(f"/story/{name}/lab").text
    monkeypatch.setattr(webapp.runner, "jobs", [])
    assert http.get("/story/bohemia/lab").status_code == 404

    assert "from 2 paragraphs" in http.post(f"/story/{name}/lab/use").text
    assert branch.path(ORIGINAL).read_text() == 'The study was cold.\n\n"Night," Holmes said.\n'
    assert all(http.get(f"/story/{name}/{tab}").status_code == 200 for tab in views.TABS)
    cast = http.get(f"/story/{name}/cast").text
    assert 'href="/story/bohemia/cast"' in cast and 'id="add-character"' not in cast
    assert f'<option value="{name}" >↳ The Second Stain</option>' in http.get("/story/bohemia/script").text
    assert "The Second Stain</a> ×1" in http.get("/story/bohemia/cast").text

    story.write_chapters(Chapters(chapters=[Chapter(start=0), Chapter(start=1), Chapter(start=3)]))
    stale = http.get(f"/story/{name}/lab").text
    assert "The chapter it branched after no longer ends at ¶ 1." in stale and "needs a current summary of" in stale
    assert id_problems(stale) == ([], [], [])


# Creates a voice from a 23 s recording through the web routes, running its decode and analyse steps in place of the queue.
def new_voice(client, monkeypatch):
    http, work = client
    monkeypatch.setattr(webapp, "submit_prepare", lambda runner, lab, source: [
        step(argparse.Namespace(voice=lab.root, source=source)) for step in (lab_cli.run_decode, lab_cli.run_analyse)])
    calm = [speech(3.0), silence(0.6)] * 3
    recording = io.BytesIO()
    sf.write(recording, np.concatenate([silence(1.0), *calm, silence(1.5), *calm]), 44100, format="WAV")
    created = http.post("/voices", files={"file": ("Studio Interview.wav", recording.getvalue())}, follow_redirects=False)
    return http, work.parent / "voices", created


# Catches an edit to a suggested segment not sticking (or not marked adjusted), its old measurements or transcript
# passing as current after the range changed, Refresh not re-measuring, a created one reusing an id, a sliver being
# saved, or overlapping segments going unflagged.
def test_editing_a_segment_marks_it_stale_until_refreshed(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    found = lab.segments("s1")
    first, created_id = found[0], f"s1r{len(found) + 1}"
    lab.update_segment(first.model_copy(update={"transcript": "Hello there."}))

    adjusted = http.post(url, data={"segment": first.id, "start": first.start + 1.0, "end": first.end}).json()
    refreshed = http.post(f"{url}/{first.id}/refresh").json()
    created = http.post(url, data={"start": 0.0, "end": 7.0}).json()
    clutter = http.post(url, data={"start": 3.0, "end": 6.0}).json()
    sliver = http.post(url, data={"start": 5.0, "end": 5.5})
    http.post(f"{url}/{clutter['id']}/delete")

    assert (adjusted["start"], adjusted["origin"], adjusted["adjusted"]) == (round(first.start + 1.0, 2), "suggested", True)
    assert (adjusted["stale"], adjusted["transcript_stale"], adjusted["cues"]["seconds"]) == (True, True, first.cues.seconds)
    assert refreshed["stale"] is False and refreshed["cues"]["seconds"] < first.cues.seconds and refreshed["transcript_stale"]
    assert (created["id"], created["origin"], created["stale"], created["cues"]) == (created_id, "created", True, None)
    assert sliver.status_code == 400 and "at least 1 s" in sliver.json()["error"]
    assert [s.id for s in lab.segments("s1")] == [s.id for s in found] + [created_id]
    assert f"overlaps {created_id}" in http.get(url).text


# Catches a review state that doesn't stick or regresses (a rejected segment turned back to listened), a rejected one
# still addable, a segment in a delivery dropping out of the list or locked against edits, or one taken out of its
# delivery not coming back for review; the waveform colours segments by these states.
def test_a_segment_goes_from_unheard_to_listened_rejected_or_a_delivery_and_back(client, monkeypatch):
    http, _, _ = new_voice(client, monkeypatch)
    url = "/voices/studio-interview/sources/s1/segments"
    segment = http.post(url, data={"start": 0.0, "end": 4.0}).json()["id"]
    states = lambda: {s["id"]: s["state"] for s in http.get(f"{url}.json").json()}
    listed_under = lambda: "reviewed" if f'data-segment="{segment}"' in http.get(url).text.partition('id="segments-reviewed"')[2] else "review"
    add = lambda: http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": "tender"})

    http.post(f"{url}/{segment}/listened")
    assert (states()[segment], listed_under()) == ("listened", "review")
    http.post(f"{url}/{segment}/reject", data={"rejected": "true"})
    http.post(f"{url}/{segment}/listened")
    assert (states()[segment], listed_under()) == ("rejected", "reviewed") and "is rejected; restore it" in add().text
    http.post(f"{url}/{segment}/reject", data={"rejected": "false"})
    added = add()
    moved = http.post(url, data={"segment": segment, "start": 0.5, "end": 3.0})

    assert f"Added {segment} to tender" in added.text and moved.status_code == 200
    assert (states()[segment], listed_under()) == ("delivery", "reviewed") and "showDelivery('tender')" in http.get(url).text
    http.post(f"/voices/studio-interview/segments/{segment}", data={"card": "tender", "action": "remove"})
    assert (states()[segment], listed_under()) == ("unreviewed", "review")


# Catches a segment shared between deliveries (a baseline beside each delivery's affect) where enabling or ordering it in
# one delivery leaks into the other, unticking another delivery not taking it out, a move dropping its other deliveries, removal from one delivery sending it back for
# review while it's still in another, or a segment saved before sharing no longer reading back.
def test_a_segment_can_be_in_several_deliveries_each_with_its_own_place(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    base, tender, angry = (http.post(url, data={"start": start, "end": start + 3.0}).json()["id"] for start in (0.0, 4.0, 8.0))
    row = lambda segment, card, **fields: http.post(f"/voices/studio-interview/segments/{segment}", data={
        "card": card, "name": "", "delivery": card, "enabled": "true", **fields})
    http.post(f"/voices/studio-interview/segments/{tender}/add", data={"delivery": "tender"})
    http.post(f"/voices/studio-interview/segments/{base}/add", data={"delivery": "tender"})
    row(base, "tender", others=["", "amused"])
    http.post(f"/voices/studio-interview/segments/{angry}/add", data={"delivery": "amused"})

    row(base, "tender", action="up")
    row(base, "amused", enabled="", others=["", "tender", "excited"])
    row(base, "amused", enabled="", others=["", "tender"])
    row(base, "amused", enabled="", delivery="angry")
    assert [s.id for s in lab_views.bundle_parts(lab, "tender")] == [base, tender]
    assert [(m.delivery, m.enabled) for m in lab.segment(base).deliveries] == [("tender", True), ("angry", False)]
    assert lab_views.bundle_parts(lab, "angry") == [] and [s.id for s in lab_views.bundle_parts(lab, "amused")] == [angry]
    page = http.get("/voices/studio-interview/deliveries").text
    assert f'id="delivery-segment-form-tender-{base}"' in page and f'id="delivery-segment-form-angry-{base}"' in page

    row(base, "tender", action="remove")
    states = {s["id"]: s["state"] for s in http.get(f"{url}.json").json()}
    assert states[base] == "delivery"
    row(base, "angry", action="remove")
    assert {s["id"]: s["state"] for s in http.get(f"{url}.json").json()}[base] == "unreviewed"

    old = Segment.model_validate({"id": "s1r9", "source": "s1", "start": 0, "end": 3, "delivery": "tender", "enabled": False, "order": 4})
    assert [(m.delivery, m.enabled, m.order) for m in old.deliveries] == [("tender", False, 4)]


# Catches a delivery clip joined from the wrong segments, ranges or order, saved while too short for Turbo, not traced
# back to what it was joined from once saved, showing up to date when it isn't (segments or EQ changed), keeping an old
# clip's transcript after a re-save, saving without the chosen EQ, hand-set EQ bands not sticking (or out-of-range ones
# being taken), the bands showing for a preset or hiding for custom, or notes not persisting (or wiping the EQ).
def test_a_delivery_clip_is_joined_from_its_enabled_segments_in_order(client, monkeypatch, tmp_path):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    a, b, c = (http.post(url, data={"start": start, "end": start + 4.0}).json()["id"] for start in (0.0, 4.5, 9.0))
    for segment in (a, b, c):
        http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": "tender"})
    change = lambda segment, **fields: http.post(f"/voices/studio-interview/segments/{segment}", data={
        "card": "tender", "name": "", "delivery": "tender", "enabled": "true", **fields})

    change(b, enabled="")
    http.post(url, data={"segment": c, "start": 12.0, "end": 13.0})
    change(c, action="up")
    short = http.post("/voices/studio-interview/deliveries/tender/save")
    chip = lambda: re.search(r'<button[^>]*class="([^"]*)"[^>]*data-lab-filter="delivery:tender".*?</button>',
                             http.get("/voices/studio-interview/sources/s1/chips").text, re.S)
    assert "empty" in chip().group(1) and "5.2 s" in chip().group(0)
    change(b)
    saved = http.post("/voices/studio-interview/deliveries/tender/save")
    assert "empty" not in chip().group(1) and "9.5 s" in chip().group(0)

    assert [s.id for s in lab_views.bundle_parts(lab, "tender")] == [a, c, b]
    assert "needs at least 6 s" in short.text
    assert "Saved tender.wav from 3 segments" in saved.text
    audio = lab.audio("s1")
    join([(audio, 0.0, 4.0), (audio, 12.0, 13.0), (audio, 4.5, 8.5)], tmp_path / "expected.wav")
    assert sf.read(voices / "studio-interview" / "tender.wav")[0] == pytest.approx(sf.read(tmp_path / "expected.wav")[0], abs=1e-4)
    assert lab.delivery_clips()["tender"].parts == [a, c, b]
    assert {s["id"]: s["state"] for s in http.get(f"{url}.json").json() if s["id"] in (a, b, c)} == dict.fromkeys((a, b, c), "kept")
    assert "up to date" in http.get("/voices/studio-interview/deliveries").text
    assert "be brave tonight" in http.get("/voices/studio-interview/deliveries").text
    monkeypatch.setitem(sys.modules, "story_speak.audio.asr", types.SimpleNamespace(WhisperChecker=lambda: types.SimpleNamespace(
        hear=lambda wav, rate: f"{len(wav) / rate:.0f} seconds heard")))
    lab_cli.run_transcribe_clip(argparse.Namespace(voice=lab.root, delivery="tender"))
    heard = f"{sf.info(voices / 'studio-interview' / 'tender.wav').duration:.0f} seconds heard"
    assert lab.delivery_clips()["tender"].transcript == heard
    assert heard in http.get("/voices/studio-interview/deliveries").text
    change(b, enabled="")
    assert "changed since saved" in http.get("/voices/studio-interview/deliveries").text
    change(b)
    http.post("/voices/studio-interview/deliveries/tender/eq", data={"preset": "warm"})
    unsaved = http.get("/voices/studio-interview/deliveries").text
    draft = http.get(re.search(r'src="(/voices/studio-interview/deliveries/tender/draft\.wav\?v=\w+-warm)"', unsaved).group(1))
    assert "changed since saved" in unsaved and draft.status_code == 200 and draft.content[:4] == b"RIFF"
    http.post("/voices/studio-interview/deliveries/tender/save")
    assert (lab.delivery_clips()["tender"].transcript, lab.delivery_clips()["tender"].eq) == ("", "warm")
    saved = http.get("/voices/studio-interview/deliveries").text
    assert "up to date" in saved and "draft.wav" not in saved
    warm = lab.delivery_eq("tender").model_dump()
    http.post("/voices/studio-interview/deliveries/tender/eq", data={**warm, "low_db": 3.5})
    out_of_range = http.post("/voices/studio-interview/deliveries/tender/eq", data={**warm, "high_db": 40}).text
    assert lab.delivery_eq("tender").low_db == 3.5 and lab.delivery_eq("tender").tag.startswith("custom-")
    assert "out of range" in out_of_range and "changed since saved" in out_of_range
    http.post("/voices/studio-interview/deliveries/tender/save")
    assert lab.delivery_clips()["tender"].eq_settings.low_db == 3.5
    bands_shown = lambda: 'id="delivery-eq-bands-tender"' in http.get("/voices/studio-interview/deliveries").text
    assert bands_shown()
    http.post("/voices/studio-interview/deliveries/tender/eq", data={"preset": "clear"})
    assert not bands_shown() and lab.delivery_eq("tender").tag == "clear"
    http.post("/voices/studio-interview/deliveries/tender/eq", data={"preset": "custom"})
    assert bands_shown() and lab.delivery_eq("tender").tag == "clear"
    notes = http.post("/voices/studio-interview/deliveries/tender/notes", data={"notes": "  Try the 4:12 laugh.  "})
    page = http.get("/voices/studio-interview/deliveries").text
    assert notes.status_code == 204 and "Try the 4:12 laugh.</textarea>" in page and lab.delivery_eq("tender").tag == "clear"
    assert "hx-confirm" not in page
    http.post("/voices/studio-interview/deliveries/tender/save")
    quieter = http.post("/voices/studio-interview/deliveries/tender/hiss", data={"hiss_db": "-75"}).text
    too_loud = http.post("/voices/studio-interview/deliveries/tender/hiss", data={"hiss_db": "-20"}).text
    assert "changed since saved" in quieter and re.search(r'name="hiss_db"[^>]*value="-75"', quieter)
    assert "from -90 to -40" in too_loud and lab.delivery_settings("tender").hiss_db == -75
    http.post("/voices/studio-interview/deliveries/tender/hiss", data={"hiss_db": ""})
    assert lab.delivery_settings("tender").hiss_db is None


# Catches a Transcribe in flight losing its "transcribing…" state on the next refresh (it once lived only in the button's
# own response), or Transcribe all queuing segments that already have a current transcript or a job of their own.
def test_queued_transcribes_show_from_the_job_queue_and_transcribe_all_skips_done_and_queued(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    a, b, c = (http.post(url, data={"start": start, "end": start + 2.0}).json()["id"] for start in (0.0, 3.0, 6.0))
    for segment in (a, b, c):
        http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": "tender"})
    lab.update_segment(lab.segment(c).model_copy(update={"transcript": "Done already."}))
    queued = []
    monkeypatch.setattr(webapp, "submit_transcribe", lambda runner, lab, ids: queued.append(ids) or types.SimpleNamespace(label="transcribe"))
    monkeypatch.setattr(webapp, "in_progress", lambda runner, lab: {("transcribe", a)})

    page = http.get("/voices/studio-interview/deliveries").text
    http.post("/voices/studio-interview/transcribe-deliveries")

    assert page.count("transcribing…") == 1 and f'segments/{a}/transcribe"' not in page and f'segments/{b}/transcribe"' in page
    assert queued == [[b]]


# Catches Speak all queuing a delivery too short to be a reference or one that already has a preview of its current
# prompt, a spoken take not counting as that delivery's current preview, or a changed prompt not needing speaking again.
def test_speak_all_queues_only_deliveries_without_a_current_preview(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    long = [http.post(url, data={"start": start, "end": start + 4.0}).json()["id"] for start in (0.0, 4.5, 9.0)]
    short = http.post(url, data={"start": 10.5, "end": 12.5}).json()["id"]
    for delivery, segments in (("tender", long), ("flirty", long), ("amused", [short])):
        for segment in segments:
            http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": delivery})

    class FakeTurbo:
        def __init__(self, url):
            pass

        def synthesize(self, text, voice, continue_from, seed, sampling):
            return speech(1.0), 24000
    monkeypatch.setattr(render, "TtsClient", FakeTurbo)
    lab_cli.run_speak(argparse.Namespace(voice=lab.root, deliveries=["flirty"]))
    queued = []
    monkeypatch.setattr(webapp, "submit_speak", lambda runner, lab, deliveries: queued.append(deliveries))
    monkeypatch.setattr(webapp, "in_progress", lambda runner, lab: set())

    http.post("/voices/studio-interview/speak-deliveries")
    http.post("/voices/studio-interview/deliveries/flirty/eq", data={"preset": "warm"})
    http.post("/voices/studio-interview/speak-deliveries")

    assert queued == [["tender"], ["tender", "flirty"]]


# Catches a voice's rating or description not sticking, not showing beside it where a cast's voices are picked or in the
# Voices list, a rating outside 1 to 10 being taken, saving them dropping its disabled deliveries, or neutral (the
# default everything falls back to) being disabled.
def test_a_voices_rating_and_description_show_where_it_is_picked(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    sf.write(voices / "studio-interview" / "default.wav", speech(1.0), 24000)

    http.post("/voices/studio-interview/deliveries/angry/disabled", data={"disabled": "true"})
    neutral = http.post("/voices/studio-interview/deliveries/neutral/disabled", data={"disabled": "true"})
    http.post("/voices/studio-interview/profile", data={"rating": "8", "description": "Warm,  steady narrator"})
    refused = http.post("/voices/studio-interview/profile", data={"rating": "11", "description": "Too good"})

    profile = VoiceLab(voices / "studio-interview").profile()
    assert "from 1 to 10" in refused.text and (profile.rating, profile.disabled) == (8, ["angry"])
    assert "falls back to; it can" in neutral.text
    assert "studio-interview · 8/10 · Warm, steady narrator" in http.get("/story/alpha/cast").text
    assert "8/10" in http.get("/voices").text and 'value="Warm, steady narrator"' in http.get("/voices/studio-interview").text


# Catches a preview not being kept, tagged with the wrong prompt once the delivery's segments or EQ change, or Delete
# leaving its audio behind (or deleting a file that isn't one of that delivery's previews).
def test_previews_are_kept_and_tagged_with_the_prompt_they_were_made_with(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    for start in (0.0, 4.5):
        segment = http.post(url, data={"start": start, "end": start + 4.0}).json()["id"]
        http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": "tender"})

    def fake_speak(tts_url, text, reference, sampling, folder, stem):
        folder.mkdir(parents=True, exist_ok=True)
        spoken = folder / f"{stem}_{len(list(folder.iterdir()))}.wav"
        sf.write(spoken, speech(1.0), 24000)
        return spoken
    monkeypatch.setattr(render, "speak", fake_speak)

    lab_views.preview_delivery(lab, "tender", "First take.", "http://tts")
    http.post("/voices/studio-interview/deliveries/tender/save")
    http.post("/voices/studio-interview/deliveries/tender/eq", data={"preset": "warm"})
    lab_views.preview_delivery(lab, "tender", "Second take.", "http://tts")
    rows = lab_views.preview_rows(lab, "tender")

    assert [(r["p"].line, r["current"], r["saved"]) for r in rows] == [("Second take.", True, False), ("First take.", False, True)]
    assert rows[0]["p"].prompt.endswith("-warm") and "older prompt" not in http.get("/voices/studio-interview/deliveries").text
    first = rows[1]["p"].file
    http.post(f"/voices/studio-interview/deliveries/tender/previews/{first}/delete")
    refused = http.post("/voices/studio-interview/deliveries/tender/previews/segments.jsonl/delete")
    escaping = http.post("/voices/studio-interview/deliveries/tender/previews/..%2Fsegments.jsonl/delete")
    assert [r["p"].line for r in lab_views.preview_rows(lab, "tender")] == ["Second take."]
    assert not (lab.path("lab/previews") / first).exists() and "No preview" in refused.text and escaping.status_code == 404


# Catches a trim × EQ comparison speaking its takes with different seeds (so they differ by more than the reference), two
# cells sharing a reference, a re-run speaking again what's already spoken, Use not setting trim and EQ together, or
# "every delivery" missing one.
def test_a_trim_and_eq_comparison_speaks_each_reference_once_with_one_seed(client, monkeypatch):
    http, voices, _ = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    url = "/voices/studio-interview/sources/s1/segments"
    for start in (0.0, 4.5, 9.0):
        segment = http.post(url, data={"start": start, "end": start + 4.0}).json()["id"]
        http.post(f"/voices/studio-interview/segments/{segment}/add", data={"delivery": "tender"})
    spoken = []

    class FakeTurbo:
        def __init__(self, url):
            pass

        def synthesize(self, text, voice, continue_from, seed, sampling):
            spoken.append((voice, seed))
            return speech(1.0), 24000
    monkeypatch.setattr(render, "TtsClient", FakeTurbo)

    grid = lab_views.compare_delivery(lab, "tender", "Hello there.", "http://tts")
    lab_views.compare_delivery(lab, "tender", "Hello  there.", "http://tts")
    cells = [cell for row in grid["rows"] for cell in row["cells"]]
    assert len(spoken) == 6 and len({voice for voice, _ in spoken}) == 6 and {seed for _, seed in spoken} == {lab_views.COMPARE_SEED}
    assert all(cell["take"] for cell in cells) and [cell["chosen"] for cell in cells] == [True] + [False] * 5
    replied = http.post("/voices/studio-interview/deliveries/tender/compare", data={"line": "Hello there."}).text
    assert 'id="delivery-compare-tender"' in replied and replied.count("<audio") == 6

    http.post("/voices/studio-interview/deliveries/tender/compare/use", data={"trim": "true", "eq": "warm"})
    settings = lab.delivery_settings("tender")
    assert (settings.trim, settings.eq.tag) == (True, "warm")
    assert http.get("/voices/studio-interview/deliveries").text.count('class="chosen"') == 1
    http.post("/voices/studio-interview/deliveries/tender/compare/everywhere")
    assert {(lab.delivery_settings(d).trim, lab.delivery_settings(d).eq.tag) for d in DELIVERIES} == {(True, "warm")}


# Catches the lab page breaking before its recording is decoded, a stopped job leaving no way to retry, or a library
# voice with no recording being refused one.
def test_a_voice_page_shows_its_recording_waiting_or_stopped_and_a_library_voice_can_take_a_recording(client, monkeypatch):
    http, work = client
    voices = work.parent / "voices"
    (voices / "ann").mkdir()
    sf.write(voices / "ann" / "default.wav", speech(1.0), 24000)
    monkeypatch.setattr(webapp, "submit_prepare", lambda runner, lab, source: None)

    empty = http.get("/voices/ann").text
    created = http.post("/voices", data={"name": "ann"}, files={"file": ("take.wav", b"RIFF")}, follow_redirects=False)
    stopped = http.get("/voices/ann").text

    assert "has no recording in the lab" in empty
    assert created.status_code == 303 and "not decoded" in stopped and "/sources/s1/prepare" in stopped
    assert "Segments show here once take.wav is analysed" in stopped


def test_a_new_voice_goes_from_one_recording_to_a_saved_default_clip_with_its_provenance(client, monkeypatch, tmp_path):
    http, voices, created = new_voice(client, monkeypatch)
    lab = VoiceLab(voices / "studio-interview")
    [first, *_] = lab.segments("s1")
    page = http.get(created.headers["location"]).text
    added = http.post(f"/voices/studio-interview/segments/{first.id}/add", data={"delivery": "neutral"})
    http.post(f"/voices/studio-interview/segments/{first.id}", data={"card": "neutral", "name": "calm intro", "delivery": "neutral", "enabled": "true"})
    http.post("/voices/studio-interview/sources/s1/segments", data={"segment": first.id, "start": first.start + 0.2, "end": first.end})
    saved = http.post("/voices/studio-interview/deliveries/neutral/save")

    assert created.status_code == 303 and "no default.wav yet" in page and 'id="waveform"' in page
    assert reloads_on_click(page) == []
    assert f"Added {first.id} to neutral" in added.text
    assert "Saved default.wav from 1 segments" in saved.text
    join([(lab.audio("s1"), round(first.start + 0.2, 2), first.end)], tmp_path / "expected.wav")
    assert sf.read(voices / "studio-interview" / "default.wav")[0] == pytest.approx(sf.read(tmp_path / "expected.wav")[0], abs=1e-4)
    kept = lab.segment(first.id)
    assert (kept.label, kept.source, lab.delivery_clips()["neutral"].parts) == ("calm intro", "s1", [first.id])
    assert f"source=s1&at={kept.start}&until={kept.end}&segment={first.id}" in saved.text
    assert "already a voice called studio-interview" in http.post("/voices", files={"file": ("Studio Interview.wav", b"x")}).text


# Catches the chapter filter picking paragraphs by original number on a tab numbered by segment (wrong once clean
# splits a paragraph) or a chapter's Script link going to an original number, and Suggest writing chapters for a story
# with no breaks.
def test_suggested_chapters_filter_the_script_by_their_segment_paragraphs(client):
    http, work = client
    story = Story(work / "alpha")
    (work / "alpha" / "original.txt").write_text("Who is it? she asked.\n\n***\n\nJust me.", encoding="utf-8")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="Who is it? she asked.", cleaned=["Who is it?", "she asked."]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="***", cleaned=[]))
    story.save_cleaned(CleanedParagraph(paragraph=2, original="Just me.", cleaned=["Just me."]))
    story.save_attributed(attributed(2, line("p2s0", "dialogue", "Just me.", "narrator")))

    suggested = http.post("/story/alpha/chapters", data={"action": "suggest"})
    second = http.get("/story/alpha/script?chapter=2").text
    first = http.get("/story/alpha/script?chapter=1").text

    assert "Found 2 chapters." in suggested.text and [c.start for c in story.chapters().chapters] == [0, 2]
    assert 'id="script-2"' in second and 'id="script-1"' not in second
    assert 'id="script-0"' in first and 'id="script-1"' in first and 'id="script-2"' not in first
    assert http.get("/story/alpha/script?chapter=3").status_code == 404
    before = http.get("/story/alpha/chapters").text
    assert 'id="split-0"' in before and """{"action": "split", "start": "1"}""" in before
    assert 'href="/story/alpha/paragraph/1"' in before and 'href="/story/alpha/script?at=2#script-2"' in before
    split = http.post("/story/alpha/chapters", data={"action": "split", "start": "1"})
    assert [c.start for c in story.chapters().chapters] == [0, 1, 2] and "Saved." in split.text
    (work / "alpha" / "original.txt").write_text("No breaks here.", encoding="utf-8")
    assert "Found no break marks" in http.post("/story/alpha/chapters", data={"action": "suggest"}).text


# Catches the paragraph page showing the wrong segment paragraphs for an original one clean split in two, and showing
# segments or script by stale numbers after a clean edit, before segment has run again.
def test_the_paragraph_page_shows_every_layer_of_one_original_paragraph(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="Who is it? she asked.", cleaned=["Who is it?", "she asked."]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="Just me.", cleaned=["Just me."]))
    story.write_cleaned_text()
    story.write_segments([SegmentedParagraph(paragraph=i, text=t, spans=split_spans(t, i)) for i, t in enumerate(["Who is it?", "she asked.", "Just me."])])
    story.save_attributed(attributed(2, line("p2s0", "narration", "Just me.", "narrator")))

    first = http.get("/story/alpha/paragraph/0").text
    saved = http.post("/story/alpha/clean/1", data={"choice": "e", "text": "Just me, Holmes."})
    second = http.get("/story/alpha/paragraph/1").text

    assert all(f'id="{layer}-{n}"' in first for layer in ("paragraph", "script") for n in (0, 1))
    assert 'id="script-2"' not in first and "Next ▶" in first
    assert id_problems(first) == ([], [], []) and reloads_on_click(first) == []
    assert saved.headers["HX-Trigger-After-Settle"] == "story-edited"
    assert "segment out of date" in second and 'id="script-2"' not in second
    assert http.get("/story/alpha/paragraph/7").status_code == 404


# Catches Add replacing the story's other chapters, Use not starting at paragraph 0, and Dismiss leaving the suggestions.
def test_suggested_chapters_are_added_one_at_a_time_used_together_or_dismissed(client):
    http, work = client
    story = Story(work / "alpha")
    (work / "alpha" / "original.txt").write_text("One.\n\nTwo.\n\nThree.\n\nFour.", encoding="utf-8")
    for n, text in enumerate(["One.", "Two.", "Three.", "Four."]):
        story.save_cleaned(CleanedParagraph(paragraph=n, original=text, cleaned=[text]))
    story.write_chapters(Chapters(chapters=[Chapter(start=0), Chapter(start=1, title="Mine")]))
    story.write_chapter_suggestions(ChapterSuggestions(suggestions=[
        ChapterSuggestion(start=0, title="Arrival", reason="opening"), ChapterSuggestion(start=3, title="Home", reason="evening")]))

    page = http.get("/story/alpha/chapters").text
    http.post("/story/alpha/chapters/suggested", data={"action": "add", "start": "3"})
    added = [(c.start, c.title) for c in story.chapters().chapters]
    http.post("/story/alpha/chapters/suggested", data={"action": "use"})
    used = [(c.start, c.title) for c in story.chapters().chapters]
    dismissed = http.post("/story/alpha/chapters/suggested", data={"action": "dismiss"})

    assert "Arrival" in page and "Find chapters with llama" in page and id_problems(page) == ([], [], [])
    assert added == [(0, ""), (1, "Mine"), (3, "Home")]
    assert used == [(0, "Arrival"), (3, "Home")]
    assert "Dismissed" in dismissed.text and story.chapter_suggestions() is None


# Catches the summary form's fields not reaching the edit, and a re-summarize that drops your edits without asking.
def test_a_chapter_summary_is_corrected_from_the_chapters_tab(client):
    http, work = client
    story = Story(work / "alpha")
    (work / "alpha" / "original.txt").write_text("One.\n\nTwo.", encoding="utf-8")
    for n, text in enumerate(["One.", "Two."]):
        story.save_cleaned(CleanedParagraph(paragraph=n, original=text, cleaned=[text]))
    summary = ChapterSummary(cast=["Holmes"], beats=["Holmes meets his brother."], blurb="Holmes at home.", made_from="x")
    story.write_chapters(Chapters(chapters=[Chapter(start=0, summary=summary)]))

    page = http.post("/story/alpha/chapters", data={"action": "summary", "start": "0", "blurb": "Holmes at home.",
                                                    "beats": "Holmes meets a stranger.\nThey talk."}).text

    assert story.chapters().chapters[0].summary.beats == ["Holmes meets a stranger.", "They talk."]
    assert "Your edits to its summary are replaced" in page and ">edited</span>" in page and id_problems(page) == ([], [], [])


# Catches a clean question answered on the Questions tab leaving its flags on the paragraph, Accept marking segment out
# of date when the text didn't change, the flagged filter showing unflagged paragraphs, and the clean chip not linking
# to the flagged ones.
def test_flagged_paragraphs_are_filtered_and_settled_from_the_clean_tab(client):
    http, work = client
    story = Story(work / "alpha")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="'Hi,' she said.", cleaned=["Hi, she said."], problems=["dialogue lost its quotes"]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="Fine.", cleaned=["Fine."]))
    story.save_cleaned(CleanedParagraph(paragraph=2, original="Odd.", cleaned=["Odd!"], problems=["length changed"]))
    story.write_cleaned_text()
    story.write_segments(segmented("Hi, she said.", "Fine.", "Odd!"))
    story.record_question(CleanReview().question(story.cleaned()[0]), "open")

    flagged = http.get("/story/alpha/clean?show=flagged").text
    accepted = http.post("/story/alpha/clean/2", data={"choice": "a"}).text
    after_accept = story.status("segment")
    http.post("/story/alpha/questions", data={"qid": "clean:0", "choice": "o"})

    assert 'id="clean-0"' in flagged and 'id="clean-2"' in flagged and 'id="clean-1"' not in flagged
    assert 'href="/story/alpha/clean?show=flagged"' in flagged
    assert "Accepted" in accepted and story.cleaned()[2].cleaned == ["Odd!"] and after_accept == "current"
    assert [r.problems for r in story.cleaned()] == [[], [], []]
    assert story.cleaned()[0].cleaned == ['"Hi," she said.'] and story.status("segment") == "stale"


# Catches the Segments tab not saying which paragraphs a clean edit left out of date, a chapter chip opening its tab
# unfiltered, and an edited cast showing as out of date (with a Run cast that only refuses) after segment runs again.
def test_out_of_date_segments_chapter_chip_filters_and_a_kept_cast(client):
    http, work = client
    story = Story(work / "alpha")
    (work / "alpha" / "original.txt").write_text("Who is it?\n\nJust me.", encoding="utf-8")
    story.save_cleaned(CleanedParagraph(paragraph=0, original="Who is it?", cleaned=["Who is it?"], problems=["length changed"]))
    story.save_cleaned(CleanedParagraph(paragraph=1, original="Just me.", cleaned=["Just me."]))
    story.write_cleaned_text()
    story.write_segments(segmented("Who is it?", "Just me."))
    http.post("/story/alpha/clean/1", data={"choice": "e", "text": "Just me, Holmes."})

    segments = http.get("/story/alpha/segments?show=stale").text
    chapters = http.get("/story/alpha/chapters").text
    cast = http.get("/story/alpha/cast").text

    assert "segment out of date" in segments and 'id="paragraph-1"' in segments and 'id="paragraph-0"' not in segments
    assert 'href="/story/alpha/clean?show=flagged&amp;chapter=1"' in chapters
    assert story.status("cast") == "current" and "Run cast</button>" not in cast and "Start cast over" in cast


# Catches the database page missing a story, a collection's rows or a query's result, a query that writes getting
# through, or orphaned records (a take whose wav was deleted) that can't be cleared from it.
def test_the_database_page_browses_queries_read_only_and_clears_orphaned_records(client):
    http, work = client
    story = Story(work / "alpha")
    record = RenderRecord(chunk_id="c0", position=0, speaker="Holmes", delivery="neutral", text="Yes.", voice=None,
                          engine=ChatterboxTurbo(), take=1, attempts=[], kept=0, rendered_at="")
    story.write_render_record(story.path("audio/0001_gone.wav"), record)

    listed = http.get("/debug/db").text
    page = http.get("/debug/db/story/alpha", params={"collection": "attributed.jsonl"}).text
    speakers = http.get("/debug/db/story/alpha", params={"sql": db_views.EXAMPLE_QUERIES["Script lines per speaker"]}).text
    refused = http.get("/debug/db/story/alpha", params={"sql": "DELETE FROM records"}).text
    cleared = http.post("/debug/db/story/alpha/orphans")

    assert 'href="/debug/db/story/alpha"' in listed and 'href="/debug/db/story/beta"' in listed
    assert "audio/0001_gone.wav" in page and "<b>0</b>" in page and "<b>1</b>" in page
    assert "<td>Holmes</td><td>1</td>" in speakers and "<td>narrator</td><td>2</td>" in speakers
    assert "readonly" in refused and len(story.attributed()) == 2
    assert [r.status_code for r in cleared.history] == [303] and "No orphaned records" in cleared.text
    assert story.render_record(story.path("audio/0001_gone.wav")) is None
    assert http.get("/debug/db/nope/alpha").status_code == 404


# Catches a page served while profiling is on leaving no report, the Profiling page sampling itself, the list missing a
# report's route and time, a toggle answered with a page (reloading it re-sent the form), or a report name that reaches
# outside the reports folder.
def test_a_page_served_while_profiling_is_on_is_listed_and_opens_as_its_own_report(client, monkeypatch, tmp_path):
    http, _ = client
    monkeypatch.setattr(server.profiler, "directory", tmp_path)
    monkeypatch.setattr(profiler, "SLOW_REQUEST_SECONDS", 0)

    on = http.post("/profiling/toggle")
    http.get("/story/alpha/script")
    off = http.post("/profiling/toggle")
    page = http.get("/profiling", params={"order": "slowest"}).text
    [report] = server.profiler.reports()

    assert [r.status_code for r in on.history] == [303] and str(on.url).endswith("/profiling") and ">on</span>" in on.text
    assert ">off</span>" in off.text
    assert report.label == "GET-story-name-tab" and f">{report.label}</a>" in page and f">{report.ms}</td>" in page
    assert "pyinstrument" in http.get(f"/profiling/{report.path.name}").text
    assert http.get("/profiling/..%2Fsecret.txt").status_code == 404


# Catches the context dropdown saving to the wrong service's setting, accepting a size off the list (a typo'd form
# value starting llama-server with no room), offering it on a service with no context (chatterbox), and a running
# service not saying the change waits for a restart.
def test_a_services_context_is_picked_from_a_dropdown(client, monkeypatch):
    http, _ = client
    saved = []
    monkeypatch.setattr(webapp, "save_settings", saved.append)
    monkeypatch.setattr(webapp, "service_view", lambda name: {
        "name": name, "status": "running", "url": "http://localhost", "log_path": "x.log", "log": "", "holders": [],
        "starting_for": None, "pid": None, "started_here": False, **webapp.context_choice(name)})

    page = http.post("/services/writer/context", data={"context": "16384"})

    assert [s.writer_context for s in saved] == [16384] and saved[0].llm_context == Settings().llm_context
    assert "restart writer" in page.text
    assert http.post("/services/llama/context", data={"context": "12345"}).status_code == 400
    assert http.post("/services/chatterbox/context", data={"context": "16384"}).status_code == 404
    assert 'name="context"' not in http.get("/services/chatterbox").text


# Catches a stopped service showing an icon under the Services chip, a running or starting one missing, or the chip
# never asking for them.
def test_the_services_chip_shows_an_icon_for_each_service_that_is_up(client, monkeypatch):
    http, _ = client
    states = {"llama": "running", "writer": "stopped", "chatterbox": "starting"}
    monkeypatch.setattr(webapp.services, "service", lambda name: types.SimpleNamespace(status=lambda: states[name]))

    icons = http.get("/nav/services").text

    assert 'class="service running" role="img" aria-label="llama running"' in icons
    assert 'class="service starting" role="img" aria-label="TTS (chatterbox) starting"' in icons
    assert "writer" not in icons
    assert 'hx-get="/nav/services"' in http.get("/stories").text


# Catches clearing unused takes removing a take a chunk still plays or leaving the old take's render record behind,
# clearing while a job on the story could be writing those files, or a breakdown that misses files so its sizes don't
# add up to the folder.
def test_storage_clears_unused_takes_and_heard_audio_and_keeps_the_takes_chunks_play(client, monkeypatch):
    http, work = client
    story = Story(work / "alpha")
    lines = [Chunk(id=f"c{i}", paragraph=i, speaker="narrator", delivery="neutral", kind="narration",
                   parts=[ChunkPart(span_id=f"p{i}s0", text=f"He glanced over at window {i}.")], pause_after=0.9)
             for i in range(2)]
    story.write_chunk_plan(ChunkPlan(text_plan=ENGINE_TEXT_PLANS["chatterbox-turbo"], chunks=lines,
                                     sources={row.paragraph: row.fingerprint() for row in story.attributed()}))
    render.StoryRenderer(story, story.render_settings(), retry=False).render(PausesThenFine(), lines, [None] * 2)
    in_use = sorted(story.path(AUDIO).glob("*.wav"))
    old = story.path(AUDIO) / "0001_narrator_old.wav"
    old.write_bytes(b"x" * 1000)
    story.write_render_record(old, story.render_record(in_use[0]))
    story.path(HEARD).mkdir()
    cached = story.path(HEARD) / "0001_narrator_abc.wav"
    cached.write_bytes(b"y" * 500)
    (story.path("stray.bin")).write_bytes(b"z" * 7)

    page = http.get("/story/alpha/storage").text
    usage = {u.key: u for u in storage.usage(story)}
    folder_bytes = sum(p.stat().st_size for p in story.root.rglob("*") if p.is_file())
    monkeypatch.setattr(webapp.runner, "jobs", [Job(1, "story", "alpha", work, [Step("render", "chatterbox", lambda: None, ())])])
    refused = http.post("/story/alpha/storage/heard/clear").text
    kept_while_busy = cached.exists()
    monkeypatch.setattr(webapp.runner, "jobs", [])
    http.post("/story/alpha/storage/unused-takes/clear")
    cleared = http.post("/story/alpha/storage/heard/clear").text

    assert sum(u.bytes for u in usage.values()) == folder_bytes
    assert (usage["takes"].count, usage["unused-takes"].count, usage["heard"].bytes, usage["other"].count) == (2, 1, 500, 1)
    assert "Unused takes" in page and 'aria-current="page"' in page
    assert "job on alpha" in refused and kept_while_busy
    assert sorted(story.path(AUDIO).glob("*.wav")) == in_use and story.render_record(old) is None
    assert not cached.exists() and "Cleared" in cleared
    assert http.post("/story/alpha/storage/takes/clear").status_code == 400
