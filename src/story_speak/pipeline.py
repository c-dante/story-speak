import argparse
import os
import shutil
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from story_speak.cast.attribution import (
    ATTRIBUTE_SYSTEM,
    CAST_STYLES,
    CONTEXT_PARAGRAPHS,
    DEFAULT_CAST_STYLE,
    PRONOUN,
    apply_labels,
    assign_speaker,
    attribution_rules,
    attribute_prompt,
    attribute_schema,
    build_cast,
    cast_prompt,
    merge_cast,
    narration_only_labels,
    narrator_candidates,
    speaker_lookup,
    speaking_characters,
)
from story_speak.cast.carry_over import carry_script
from story_speak.core.profiler import run_profiled
from story_speak.text.cleanup import (
    CLEAN_SCHEMA,
    clean_prompt,
    clean_system,
    cleanup_problems,
    quote_dialogue,
    retry_prompt,
)
from story_speak.core.util import format_numbers, parse_numbers, progress, timer
from story_speak.cast.questions import Asker
from story_speak.cast.reviews import REVIEWS, CleanReview, NarratorReview, SpanReview, context_for, settle_questions
from story_speak.core.schema import (
    ATTRIBUTED,
    AUDIO,
    CAST,
    CLEANED,
    CLEANED_TEXT,
    ENGINE_TEXT_PLANS,
    NARRATOR,
    FULL_RUN,
    ORIGINAL,
    STORY_AUDIO,
    UNKNOWN,
    AttributedParagraph,
    Cast,
    ChatterboxTurbo,
    Chunk,
    CleanedParagraph,
    CleanOptions,
    EngineSettings,
    Sampling,
    Option,
    Prompt,
    QuestionKind,
    SegmentedParagraph,
)
from story_speak.text.segment import split_paragraphs, split_spans
from story_speak.runtime.services import Service, chatterbox_launcher, is_local, llama_launcher, writer_launcher
from story_speak.core.settings import SETTINGS_PATH, Settings, load_settings
from story_speak.cast.speakers import SPEAKER_CONFIDENCE, LlamaChoiceClassifier, classify, speaker_descriptions, speaker_prompt
from story_speak.core.store import Branch, Story, StoryError, story_at
from story_speak.audio.voices import library_voices, missing_voices, resolve_voice, voice_named_for

CAST_WINDOW_WORDS = 3000
LLM_ATTEMPTS = 2


def client_from(args):
    from story_speak.runtime.llm import ChatClient

    if not args.model:
        raise SystemExit("No model name. Set it in the viewer's Settings or pass --model.")
    settings = load_settings()
    ensure_service(args, Service("llama", args.llm_url, "llama-server"), lambda: llama_launcher(settings))
    return ChatClient(args.llm_url, args.model)


# The writer model, for the passes that write new fiction (beats, write), sampled at the writer temperature
# rather than 0.
def writer_client_from(args):
    from story_speak.runtime.llm import ChatClient

    if not args.writer_model:
        raise SystemExit("No writer model name. Set it in the viewer's Settings or pass --writer-model.")
    settings = load_settings()
    ensure_service(args, Service("writer", args.writer_url, "llama-server"), lambda: writer_launcher(settings))
    return ChatClient(args.writer_url, args.writer_model, temperature=args.writer_temperature)


# Offers to start a local service that isn't answering; with no answer it starts it. Under the server it only checks.
def ensure_service(args, service: Service, launcher):
    if service.is_up():
        return
    if args.services == "external":
        raise SystemExit(f"{service.name} isn't running at {service.url}. The server starts it before each pass; check its Services page.")
    if not is_local(service.url):
        raise SystemExit(f"No {service.name} service at {service.url}. Start it or fix the URL in Settings.")
    question = Prompt(
        id=f"server:{service.name}", kind="server", title=f"{service.name} isn't running at {service.url}.", context="",
        options=[Option(key="s", label=f"start {service.name}"), Option(key="q", label="quit")], default="s",
    )
    if Asker(None, timeout=args.ask_timeout).ask(question, lambda answer: answer.choice) == "q":
        raise SystemExit(f"Stopped. Start {service.name} and rerun.")
    print(f"Starting {service.name} (log: {service.log_path})")
    try:
        service.start(launcher())
    except (ValueError, RuntimeError, OSError) as e:
        raise SystemExit(f"Couldn't start {service.name}: {e}")
    print(f"{service.name} is ready.")


def offer_to_stop_llama(args):
    llama = Service("llama", args.llm_url, "llama-server")
    if args.services == "external" or not (is_local(llama.url) and llama.is_up()):
        return
    question = Prompt(
        id="server:stop", kind="server", title="llama is holding GPU memory that rendering needs.", context="",
        options=[Option(key="k", label="stop llama"), Option(key="l", label="leave it running")], default="k",
    )
    if Asker(None, timeout=args.ask_timeout).ask(question, lambda answer: answer.choice) == "k":
        print(llama.stop())


def asker_from(args) -> Asker:
    return Asker(story_at(args.work), timeout=args.ask_timeout)


def report_open_questions(story: Story):
    open_questions = story.open_questions()
    if open_questions:
        print(f"{len(open_questions)} questions took their default. Run `review {story.work}` to answer them.")
    for skipped in story.skipped:
        print(f"Warning: {skipped}")


# Rewrites a paragraph, retrying once with the problems found, and keeps the attempt with fewest problems.
def clean_paragraph(client, original: str, previous: str, options: CleanOptions) -> tuple[list[str], list[str]]:
    text = quote_dialogue(original)
    best = None
    prompt = clean_prompt(text, previous)
    for _ in range(LLM_ATTEMPTS):
        try:
            cleaned = client.complete_json(clean_system(options), prompt, CLEAN_SCHEMA)["paragraphs"]
        except (ValueError, KeyError) as e:
            print(f"  Unusable reply: {e}")
            continue
        cleaned = [p.strip() for p in cleaned if p.strip()]
        problems = cleanup_problems(text, cleaned)
        if best is None or len(problems) < len(best[1]):
            best = (cleaned, problems)
        if not problems:
            break
        prompt = retry_prompt(text, previous, problems)
    return best or ([text], ["model reply unusable, original kept"])


def keep_original(story: Path, copy: Path):
    copy.parent.mkdir(parents=True, exist_ok=True)
    if story.resolve() != copy.resolve() and (not copy.exists() or copy.read_bytes() != story.read_bytes()):
        shutil.copy2(story, copy)


def run_clean(args):
    if not args.story.is_file():
        raise SystemExit(f"Story not found: {args.story}")
    story = story_at(args.work)
    keep_original(args.story, story.path(ORIGINAL))
    asker = asker_from(args)
    if args.fresh:
        story.remove(CLEANED)
        story.discard_questions("clean")

    paragraphs = split_paragraphs(story.original())
    done = {row.paragraph: row for row in story.cleaned()}
    only = parse_numbers(args.only, 0, len(paragraphs) - 1, "paragraph") if args.only else None
    if args.from_cleaned and only is None:
        raise SystemExit("--from-cleaned cleans paragraphs again from their cleaned text; name them with --only.")
    if args.from_cleaned and only is not None and (missing := sorted(only - done.keys())):
        raise SystemExit(f"Paragraphs {format_numbers(set(missing))} aren't cleaned yet. Clean them first.")
    options = story.clean_options()
    client = None
    review = CleanReview()
    changed = False

    for i, text in enumerate(paragraphs):
        unchanged = i in done and done[i].original == text and done[i].exclamations_toned == options.tone_exclamations
        if (only is None and unchanged) or (only is not None and i not in only):
            continue
        client = client or client_from(args)
        previous = " ".join(done[i - 1].cleaned) if i > 0 else ""
        source = "\n\n".join(done[i].cleaned) if args.from_cleaned else text
        progress("Cleaning paragraph", i + 1, len(paragraphs))
        with timer(f"Cleaning paragraph {i + 1}/{len(paragraphs)}"):
            cleaned, problems = clean_paragraph(client, source, previous, options)
        row = CleanedParagraph(paragraph=i, original=text, cleaned=cleaned, problems=problems,
                               exclamations_toned=options.tone_exclamations)
        if problems and args.from_cleaned:
            print(f"  Paragraph {i}: the new version failed its checks ({'; '.join(problems)}); kept the text it started from")
            row = row.model_copy(update={"cleaned": done[i].cleaned, "problems": []})
        elif problems:
            row = row.model_copy(update={"rewrite": cleaned})
            row = asker.ask(review.question(row), lambda answer: review.resolve(row, answer))
        story.save_cleaned(row)
        done[i] = row
        changed = True

    if changed or not story.has(CLEANED_TEXT):
        story.write_cleaned_text()
    print(f"{len(paragraphs)} paragraphs cleaned in {story.name}")
    report_open_questions(story)


def run_segment(args):
    story = story_at(args.work)
    story.require("clean")
    paragraphs = split_paragraphs(story.cleaned_text())
    rows = [SegmentedParagraph(paragraph=i, text=text, spans=split_spans(text, i)) for i, text in enumerate(paragraphs)]
    story.write_segments(rows)
    dialogue = sum(1 for row in rows for span in row.spans if span.kind == "dialogue")
    print(f"{len(rows)} paragraphs, {dialogue} dialogue spans segmented in {story.name}")


def cast_windows(segments: list[SegmentedParagraph]) -> list[list[SegmentedParagraph]]:
    windows, current, words = [], [], 0
    for row in segments:
        current.append(row)
        words += len(row.text.split())
        if words >= CAST_WINDOW_WORDS:
            windows.append(current)
            current, words = [], 0
    if current:
        windows.append(current)
    return windows


def run_cast(args):
    story = story_at(args.work)
    if isinstance(story, Branch):
        raise SystemExit(f"{story.name} uses {story.story.name}'s cast. Edit it on {story.story.name}'s Cast tab.")
    if story.has(CAST) and not args.fresh:
        raise SystemExit(f"{story.name} already has a cast, which may hold your edits. Pass --fresh to rebuild it.")
    if not args.voices.is_dir():
        raise SystemExit(f"Voice library not found: {args.voices}. Fix it in the viewer's Settings or pass --voices.")
    story.require("segment")
    voices = library_voices(args.voices)
    segments = story.segments()
    client = client_from(args)
    asker = asker_from(args)
    story.discard_questions("narrator")

    style = CAST_STYLES[args.cast_style]
    found, narrator_names = [], []
    windows = cast_windows(segments)
    texts = ["\n\n".join(row.text for row in window) for window in windows]
    clean_of = story.paragraph_map()["clean_of"]
    for i, (window, text) in enumerate(zip(windows, texts)):
        progress("Cast window", i + 1, len(windows))
        with timer(f"Cast window {i + 1}/{len(windows)}"):
            result = client.complete_json(style.system, cast_prompt(text, merge_cast(found)), style.schema)
        found += [c | {"paragraph": clean_of[c["paragraph"]]} for c in speaking_characters(result["characters"], window)]
        narrator_names.append(result["narrator_name"])
    library = os.path.relpath(args.voices.resolve(), story.work.resolve())
    cast = build_cast(found, library, style, "\n\n".join(texts))
    story.write_cast(cast)

    candidates = narrator_candidates(narrator_names)
    if candidates:
        narrator_review = NarratorReview()
        narrator_question = narrator_review.question(cast, candidates, len(windows))
        cast = asker.ask(narrator_question, lambda answer: narrator_review.resolve(cast, narrator_question, answer))
        story.write_cast(cast)

    cast.narrator.voice = voice_named_for(NARRATOR, voices)
    for character in cast.characters:
        character.voice = voice_named_for(character.name, voices)
    story.write_cast(cast)

    narrator = f", narrator is {', '.join(cast.narrator.names)}" if cast.narrator.names else ""
    print(f"{len(cast.characters)} characters{narrator} in {story.name}'s cast")
    report_open_questions(story)


def ask_labels(
    client, paragraph: SegmentedParagraph, previous: list[AttributedParagraph], next_text: str, cast: Cast, speakers: list[str]
) -> list[dict]:
    span_ids = [s.id for s in paragraph.spans]
    prompt = attribute_prompt(paragraph, previous, next_text, cast)
    labels = []
    for _ in range(LLM_ATTEMPTS):
        try:
            labels = client.complete_json(ATTRIBUTE_SYSTEM, prompt, attribute_schema(span_ids, speakers))["spans"]
        except (ValueError, KeyError) as e:
            print(f"  Unusable reply for paragraph {paragraph.paragraph}: {e}")
            continue
        if {label["id"] for label in labels} >= set(span_ids):
            break
    return labels


# Picks each dialogue line's speaker by asking the model to choose from the cast; explicit tags like "I said" decide
# outright. Also returns the model's scores for each line it was asked about, by span id.
def classify_speakers(
    classifier,
    row: AttributedParagraph,
    paragraph: SegmentedParagraph,
    previous: list[AttributedParagraph],
    next_text: str,
    cast: Cast,
    lookup: dict[str, str],
    neighbours: tuple[SegmentedParagraph | None, SegmentedParagraph | None] = (None, None),
) -> tuple[AttributedParagraph, dict[str, dict[str, float]]]:
    rules, _, _ = attribution_rules(paragraph, lookup, *neighbours)
    descriptions = speaker_descriptions(cast)
    everyone = [NARRATOR, *(c.name for c in cast.characters)]
    scored = {}
    for span in [s for s in paragraph.spans if s.kind == "dialogue"]:
        rule = rules.get(span.id)
        if rule and rule != PRONOUN:
            row = assign_speaker(row, span.id, rule, 1.0, SPEAKER_CONFIDENCE)
            continue
        options = [s for s in everyone if not (rule == PRONOUN and s == NARRATOR)]
        try:
            scores = classify(
                classifier, options, lambda order: speaker_prompt(previous, paragraph, span.id, next_text, order, descriptions)
            )
        except RuntimeError as e:
            print(f"  {e}; keeping the first pass's speaker for {span.id}")
            continue
        best = max(scores, key=lambda speaker: scores[speaker])
        row = assign_speaker(row, span.id, best, scores[best], SPEAKER_CONFIDENCE)
        scored[span.id] = scores
    return row, scored


def run_attribute(args):
    story = story_at(args.work)
    story.require("segment")
    segments = story.script_segments()
    cast = story.cast()
    asker = asker_from(args)
    if args.fresh:
        story.remove(ATTRIBUTED)
        story.discard_questions("span")

    lookup = speaker_lookup(cast)
    speakers = [NARRATOR, UNKNOWN, *(c.name for c in cast.characters)]
    done = {row.paragraph: row for row in story.attributed()}
    numbers = [row.paragraph for row in segments]
    try:
        todo = parse_numbers(args.only, min(numbers), max(numbers), "paragraph") if args.only else set(story.unattributed())
    except ValueError as e:
        raise SystemExit(str(e))
    review = SpanReview()
    client = None

    for position, paragraph in enumerate(segments):
        progress("Paragraph", position + 1, len(segments))
        if paragraph.paragraph not in todo:
            continue
        window = segments[max(0, position - CONTEXT_PARAGRAPHS) : position]
        previous = [done[p.paragraph] for p in window if p.paragraph in done]
        has_dialogue = any(s.kind == "dialogue" for s in paragraph.spans)
        following = segments[position + 1] if position + 1 < len(segments) else None
        next_text = following.text if following else ""
        neighbours = (segments[position - 1] if position else None, following)
        if not has_dialogue:
            labels = narration_only_labels(paragraph)
        else:
            client = client or client_from(args)
            with timer(f"Paragraph {position + 1}/{len(segments)}"):
                labels = ask_labels(client, paragraph, previous, next_text, cast, speakers)

        row = apply_labels(paragraph, labels, lookup, *neighbours)
        scored = {}
        if has_dialogue:
            classifier = LlamaChoiceClassifier(args.llm_url, args.model)
            row, scored = classify_speakers(classifier, row, paragraph, previous, next_text, cast, lookup, neighbours)
        for span in [s for s in row.spans if s.needs_review and s.suggested is None]:
            span_question = review.question(row, span.id, speakers, context_for(previous), scored.get(span.id, {}))
            row = asker.ask(span_question, lambda answer: review.resolve(row, span_question, answer))
        story.save_attributed(row)
        done[paragraph.paragraph] = row

    print(f"{len(done)} paragraphs attributed in {story.name}")
    report_open_questions(story)


# Moves the script onto changed segments without a model, keeping your review of every line that still matches.
def run_carry(args):
    story = story_at(args.work)
    print(carry_script(story))
    report_open_questions(story)


# Chunks the paragraphs whose script changed since the last run and keeps the rest; --fresh chunks every paragraph,
# and --only chunks the paragraphs named again along with any whose script changed.
def run_chunk(args):
    from story_speak.text.text_prep import SentenceNormalizer, paragraphs_to_chunk, rechunk

    story = story_at(args.work)
    story.require("attribute")
    plan = ENGINE_TEXT_PLANS[story.render_settings().engine]
    if args.max_chars:
        plan = plan.model_copy(update={"max_chars": args.max_chars})
    previous = None if args.fresh else story.previous_chunk_plan()
    paragraphs = story.attributed()
    numbers = [row.paragraph for row in paragraphs]
    try:
        named = parse_numbers(args.only, min(numbers), max(numbers), "paragraph") if args.only else set()
    except ValueError as e:
        raise SystemExit(str(e))
    redo = sorted(set(paragraphs_to_chunk(previous, paragraphs, plan)) | named)
    with timer(f"Normalizing and chunking {len(redo)} of {len(paragraphs)} paragraphs"):
        chunk_plan = rechunk(previous, paragraphs, redo, SentenceNormalizer, plan,
                             lambda n, total: progress("Chunking paragraph", n, total))
    story.write_chunk_plan(chunk_plan)
    print(f"Re-chunked paragraphs {format_numbers(set(redo)) or '(none)'}; {len(chunk_plan.chunks)} chunks in {story.name}")
    report_open_questions(story)


# Has llama read the cleaned text in windows and propose where chapters start, with titles, into chapter_suggestions.json;
# chapters.json only changes when you accept them on the Chapters tab.
def run_find_chapters(args):
    from story_speak.text.chapter_finder import find_chapters, speakers_by_paragraph

    story = story_at(args.work)
    story.require("clean")
    rows = story.cleaned()
    cast = story.cast() if story.has(CAST) else None
    speakers = speakers_by_paragraph(story.attributed(), story.paragraph_map()["clean_of"])
    suggestions = find_chapters(client_from(args), rows, cast, speakers, lambda n, total: progress("Reading window", n, total))
    story.write_chapter_suggestions(suggestions)
    for s in suggestions.suggestions:
        print(f"  ¶ {s.start}: {s.title} ({s.reason})")
    print(f"{len(suggestions.suggestions)} chapters suggested for {story.name}. Accept them on the Chapters tab.")


# Writes each chapter's beats from its script with llama; the chapters named, or every one without a current summary.
def run_summarize(args):
    from story_speak.cast.summarize import summarize_chapters

    story = story_at(args.work)
    story.require("attribute")
    count = len(story.chapters().chapters)
    numbers = parse_numbers(args.only, 1, count, "chapter") if args.only else None
    try:
        report = summarize_chapters(story, client_from(args), numbers, lambda n, total: progress("Summarizing chapter", n, total))
    except ValueError as e:
        raise SystemExit(str(e))
    for line in report or ["Every chapter's summary is current."]:
        print(line)


# Has llama write one speaker's cast description from the story's summaries, their lines and the paragraphs they're in.
def run_describe(args):
    from story_speak.cast.summarize import describe_speaker

    story = story_at(args.work)
    if isinstance(story, Branch):
        raise SystemExit(f"{story.name} uses {story.story.name}'s cast. Describe {args.speaker} on {story.story.name}'s Cast tab.")
    progress("Describing", 1, 1)
    try:
        cast = describe_speaker(story, client_from(args), args.speaker)
    except ValueError as e:
        raise SystemExit(str(e))
    story.write_cast(cast)
    entry = cast.narrator if args.speaker == NARRATOR else next(c for c in cast.characters if c.name == args.speaker)
    print(f"{args.speaker}: {entry.description}")


def branch_at(work: Path) -> Branch:
    story = story_at(work)
    if not isinstance(story, Branch):
        raise SystemExit(f"{work} isn't a branch. Start one with Branch from here on its story's Chapters tab.")
    return story


def _ids(text: str | None) -> set[str] | None:
    return {part.strip() for part in text.split(",") if part.strip()} if text else None


def _print_scene(scene):
    print(f"{scene.id}: {scene.direction}")
    for turn in scene.turns:
        print(f"  {turn.id} {turn.speaker} ({turn.kind}{', ' + turn.delivery if turn.kind == 'dialogue' else ''}): {turn.intent}")
        if turn.text:
            print(f"      {turn.text}")
        for problem in turn.problems:
            print(f"      ! {problem}")
    for problem in scene.problems:
        print(f"  ! {problem}")


# Plans a scene's turns: the next scene from --direction, or --scene again (from a turn with --from).
def run_plan(args):
    from story_speak.narrative.harness import plan_scene, start_scene

    branch = branch_at(args.work)
    progress("Planning turns", 1, 1)
    try:
        scene_id = args.scene or start_scene(branch, args.direction).id
        scene = plan_scene(branch, client_from(args), scene_id, args.start, args.direction if args.scene else None)
    except ValueError as e:
        raise SystemExit(str(e))
    _print_scene(scene)


# Writes a scene's turns that have no text, or the --only ones again.
def run_populate(args):
    from story_speak.narrative.harness import populate_scene

    branch = branch_at(args.work)
    scenes = branch.scenes()
    if not args.scene and not scenes:
        raise SystemExit("No scenes yet. Start one with `plan --direction`.")
    try:
        scene = populate_scene(branch, writer_client_from(args), args.scene or scenes[-1].id, _ids(args.only),
                               lambda n, total: progress("Writing turn", n, total), args.extend)
    except ValueError as e:
        raise SystemExit(str(e))
    _print_scene(scene)


@dataclass
class RenderPlan:
    story: Story
    settings: EngineSettings
    chunks: list[Chunk]
    resolved: list
    only: set[int] | None
    retry: bool

    @property
    def clips(self) -> list[Path | None]:
        return [r.clip for r in self.resolved]

    # The chunks this run generates; none means every chunk has its audio, so it only stitches and needs no model.
    def to_generate(self) -> list[int]:
        from story_speak.audio.render import StoryRenderer

        return StoryRenderer(self.story, self.settings, None, self.retry).to_generate(self.chunks, self.clips, self.only)


# What a render run with these arguments works on, refusing a story whose chunks or voices aren't ready.
def render_plan(args) -> RenderPlan:
    from story_speak.audio.render import parse_chunk_numbers

    story = story_at(args.work)
    plan = story.chunk_plan()
    unchunked = story.unchunked()
    if unchunked:
        raise SystemExit(f"The script changed in paragraphs {format_numbers(set(unchunked))} since chunking, so the chunks "
                         "would say old lines or use a speaker who has left the cast. Run chunk first.")
    sampling = Sampling(temperature=args.temperature, top_p=args.top_p, top_k=args.top_k, repetition_penalty=args.repetition_penalty)
    settings = ChatterboxTurbo(continuity=args.continuity, seed=args.seed, sampling=sampling)
    limit = ENGINE_TEXT_PLANS[settings.engine].max_chars
    if plan.text_plan.max_chars > limit:
        raise SystemExit(f"Chunks go up to {plan.text_plan.max_chars} characters but {settings.engine} takes {limit}. Rerun chunk.")
    chunks = plan.chunks[: args.limit]
    try:
        only = parse_chunk_numbers(args.only, len(chunks)) if args.only else None
    except ValueError as e:
        raise SystemExit(str(e))
    cast = story.cast()
    missing = missing_voices(cast, story.work)
    if missing:
        raise SystemExit(f"Voices in {story.name}'s cast have no clip: {'; '.join(missing)}. Add the wav or pick another voice.")
    resolved = [resolve_voice(cast, story.work, c.speaker, c.delivery, c.kind) for c in chunks]
    return RenderPlan(story, settings, chunks, resolved, only, args.retry or story.render_options().retry)


# Whether the render pass run with this command line (after the script) generates any chunk, and so needs Chatterbox.
# A command that doesn't parse as a render says yes, as every render did before; a run that would refuse to start says
# no, so its own error shows instead of one about Chatterbox.
def render_needs_chatterbox(command: list[str]) -> bool:
    try:
        args = build_parser(load_settings()).parse_args(command)
    except SystemExit:
        return True
    if args.pass_name != "render":
        return True
    try:
        return bool(render_plan(args).to_generate())
    except (SystemExit, StoryError):
        return False


def run_render(args):
    from story_speak.audio.asr import WhisperChecker
    from story_speak.audio.render import StoryRenderer, TtsClient, assemble, heard

    plan = render_plan(args)
    story, chunks, clips, only = plan.story, plan.chunks, plan.clips, plan.only
    report_voice_fallbacks(plan.resolved)
    report_open_questions(story)
    pending = plan.to_generate()
    if pending:
        offer_to_stop_llama(args)
        chatterbox = Service("chatterbox", args.tts_url)
        ensure_service(args, chatterbox, lambda: chatterbox_launcher(load_settings(), args.tts_url))
        if not plan.retry:
            print("Retries are off for this story (Chunks tab): a take with a problem is kept and flagged broken.")
    else:
        print("Every chunk has its audio, so nothing to generate; stitching without Chatterbox.")
    check = WhisperChecker() if pending and not args.no_word_check else None
    renderer = StoryRenderer(story, plan.settings, check, plan.retry)
    try:
        paths = renderer.render(TtsClient(args.tts_url), chunks, clips, only)
    except RuntimeError as e:
        raise SystemExit(str(e))
    if args.limit is None:
        for stale in set(story.path(AUDIO).glob("*.wav")) - set(paths):
            stale.unlink()
            story.remove_render_record(stale)

    unrendered = [i + 1 for i, path in enumerate(paths) if not path.exists()]
    if unrendered:
        print(f"Not reassembling {STORY_AUDIO}: {len(unrendered)} chunks have no audio yet. Render the rest to finish it.")
        return
    denoise = story.render_options().denoise if args.denoise is None else args.denoise
    assemble(chunks, heard(story, chunks, paths, denoise), story.path(STORY_AUDIO))
    print(f"Wrote {story.path(STORY_AUDIO)}")


def report_voice_fallbacks(resolved: list):
    substitutions = Counter(
        (r.speaker, r.delivery, r.used)
        for r in resolved
        if r.used != r.delivery and not (r.delivery == "neutral" and r.used == "default")
    )
    if not substitutions:
        return
    print("Voice fallbacks (record these clips to replace them):")
    for (speaker, delivery, used), count in sorted(substitutions.items()):
        print(f"  {speaker}: {delivery} -> {used} ({count} chunks)")


def run_review(args):
    story = story_at(args.work)
    questions = story.open_questions(args.kind)
    if not questions:
        print("No open questions.")
        return
    if not sys.stdin.isatty():
        raise SystemExit("review needs an interactive terminal.")

    asker = Asker(story, timeout=None)
    for asked in questions:
        settle_questions(story)
        question = next((q for q in story.open_questions() if q.id == asked.id), None)
        if question is None:
            print(f"\n── {asked.id} ── settled by an earlier answer, skipping")
            continue
        review = REVIEWS[question.kind]
        asker.ask(question, lambda answer: review.apply_to_files(story, question, answer))
    rerun = sorted({REVIEWS[q.kind].rerun_from for q in questions})
    print(f"Answered {len(questions)} questions. Rerun from: {', '.join(rerun)}")


# Pauses between passes so you can read the output or answer open questions; continues after the timeout.
def checkpoint(args, asker: Asker, message: str, kinds: list[QuestionKind]) -> bool:
    open_questions = [q for kind in kinds for q in story_at(args.work).open_questions(kind)]
    options = [Option(key="c", label="continue"), Option(key="s", label="stop here")]
    if open_questions:
        options.insert(1, Option(key="r", label=f"answer the {len(open_questions)} open questions first"))
    question = Prompt(id="checkpoint", kind="checkpoint", title=message, context="", options=options, default="c")
    choice = asker.ask(question, lambda answer: answer.choice)
    for kind in kinds if choice == "r" else []:
        run_review(argparse.Namespace(work=args.work, kind=kind))
    return choice != "s"


# Runs every pass for one story in order, skipping passes whose output is already up to date.
def run_story(args):
    story = story_at(args.work)
    keep_original(args.story, story.path(ORIGINAL))
    asker = Asker(None, timeout=args.ask_timeout)

    def step(run, **overrides):
        common = {
            "work": story.work, "llm_url": args.llm_url, "model": args.model, "ask_timeout": args.ask_timeout,
            "cast_style": DEFAULT_CAST_STYLE,
            "tts_url": args.tts_url, "fresh": False, "voices": args.voices, "max_chars": args.max_chars, "continuity": args.continuity,
            "seed": args.seed, "limit": args.limit, "only": None, "from_cleaned": False, "kind": None, "services": args.services,
            "temperature": args.temperature, "top_p": args.top_p, "top_k": args.top_k,
            "repetition_penalty": args.repetition_penalty, "no_word_check": args.no_word_check,
        }
        run(argparse.Namespace(**{**common, **overrides}))

    checkpoints: dict[str, tuple[str, list[QuestionKind]]] = {
        "clean": ("Check the cleaned text on the Clean tab. Continue to segment?", ["clean"]),
        "cast": ("Check the cast on the Cast tab. Continue?", ["narrator"]),
        "attribute": ("Attribution done. Continue to chunk?", ["span"]),
    }
    for step_pass in FULL_RUN:
        name = step_pass.name
        action = story.next_action(name)
        if action == "skip":
            print(f"{name}: up to date")
        elif action == "keep":
            print(f"{name} is out of date but isn't rebuilt automatically. Rerun `{name} {story.work} --fresh` if it needs to change.")
        else:
            step(PASS_RUNNERS[name], story=args.story)
        if args.until == name:
            return
        if name in checkpoints and not checkpoint(args, asker, *checkpoints[name]):
            return


PASS_RUNNERS = {
    "clean": run_clean, "segment": run_segment, "cast": run_cast, "attribute": run_attribute,
    "chunk": run_chunk, "render": run_render,
}


def add_server_arguments(parser: argparse.ArgumentParser, settings: Settings):
    parser.add_argument("--llm-url", default=settings.llm_url)
    parser.add_argument("--model", default=settings.llm_model, help="model name the llama server answers to")
    add_services_argument(parser)


def add_render_arguments(parser: argparse.ArgumentParser, settings: Settings):
    parser.add_argument("--continuity", choices=["rolling", "fixed"], default="rolling")
    parser.add_argument("--seed", type=int, default=settings.render_seed)
    parser.add_argument("--limit", type=int, help="render only the first N chunks")
    parser.add_argument("--temperature", type=float, default=settings.render_temperature, help="lower: fewer slips, flatter delivery")
    parser.add_argument("--top-p", type=float, default=settings.render_top_p)
    parser.add_argument("--top-k", type=int, default=settings.render_top_k)
    parser.add_argument("--repetition-penalty", type=float, default=settings.render_repetition_penalty)
    parser.add_argument("--no-word-check", action="store_true", help="don't hear each take back with Whisper to catch wrong words")
    parser.add_argument("--denoise", action=argparse.BooleanOptionalAction,
                        help="take the vocoder's static off story.mp3 (default: the story's choice on the Output tab)")


def add_writer_arguments(parser: argparse.ArgumentParser, settings: Settings):
    parser.add_argument("--writer-url", default=settings.writer_url)
    parser.add_argument("--writer-model", default=settings.writer_model, help="model name the writer server answers to")
    parser.add_argument("--writer-temperature", type=float, default=settings.writer_temperature,
                        help="higher: livelier, less predictable prose")


def add_services_argument(parser: argparse.ArgumentParser):
    parser.add_argument(
        "--services", choices=["manage", "external"], default="manage",
        help="manage: start and stop model services as needed; external: something else does, so only check they're up",
    )


def build_parser(settings: Settings) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Turn a story into a multi-voice Chatterbox Turbo narration, one pass at a time. "
        f"Defaults come from {SETTINGS_PATH}, which the viewer's Settings tab edits."
    )
    passes = parser.add_subparsers(dest="pass_name", required=True)

    for name, run, help_text in [
        ("clean", run_clean, "copy-edit the story and standardize dialogue quotes into cleaned.txt; resumes"),
        ("cast", run_cast, "list characters into cast.json, asking who the narrator is"),
        ("attribute", run_attribute, "label speaker, delivery and tags per span; resumes"),
    ]:
        llm_pass = passes.add_parser(name, help=help_text)
        if name == "clean":
            llm_pass.add_argument("story", type=Path)
        llm_pass.add_argument("work", type=Path)
        if name == "clean":
            llm_pass.add_argument("--only", help="clean just these paragraphs again, e.g. '3, 9-12', even if they're done")
            llm_pass.add_argument("--from-cleaned", action="store_true",
                                  help="with --only, clean their current cleaned text (your edits) instead of the story's")
        if name == "cast":
            llm_pass.add_argument("--voices", type=Path, default=Path(settings.voices), help="voice library directory")
            llm_pass.add_argument("--cast-style", choices=list(CAST_STYLES), default=DEFAULT_CAST_STYLE,
                                  help="strict: cap aliases during generation and drop long, one-off or affectionate ones")
        if name == "attribute":
            llm_pass.add_argument("--only", help="redo just these paragraphs, e.g. '3, 9-12'; otherwise only unfinished ones")
        add_server_arguments(llm_pass, settings)
        llm_pass.add_argument("--fresh", action="store_true", help="discard this pass's previous output")
        llm_pass.add_argument(
            "--ask-timeout", type=float, default=120, help="seconds to wait for an answer before using the default; 0 never asks"
        )
        llm_pass.set_defaults(run=run)

    segment = passes.add_parser("segment", help="split cleaned.txt into narration and dialogue spans")
    segment.add_argument("work", type=Path)
    segment.set_defaults(run=run_segment)

    carry = passes.add_parser("carry", help="move the script onto changed segments without a model, keeping your review")
    carry.add_argument("work", type=Path)
    carry.set_defaults(run=run_carry)

    chunk = passes.add_parser("chunk", help="normalize text and pack it into TTS chunks")
    chunk.add_argument("work", type=Path)
    chunk.add_argument("--max-chars", type=int, help="chunk size limit; defaults to the TTS engine's")
    chunk.add_argument("--fresh", action="store_true", help="chunk every paragraph, not just those whose script changed")
    chunk.add_argument("--only", help="chunk just these paragraphs again, e.g. '3, 9-12', keeping every other chunk")
    chunk.set_defaults(run=run_chunk)

    find = passes.add_parser("chapters", help="have llama propose chapters with titles, to accept on the Chapters tab; not part of `run`")
    find.add_argument("work", type=Path)
    add_server_arguments(find, settings)
    find.set_defaults(run=run_find_chapters)

    summarize = passes.add_parser("summarize", help="write each chapter's story beats from its script; not part of `run`")
    summarize.add_argument("work", type=Path)
    summarize.add_argument("--only", help="summarize just these chapters, counted from 1, e.g. '2, 4-5'; otherwise every chapter without a current summary")
    add_server_arguments(summarize, settings)
    summarize.set_defaults(run=run_summarize)

    describe = passes.add_parser("describe", help="have llama write one speaker's cast description from the story; not part of `run`")
    describe.add_argument("work", type=Path)
    describe.add_argument("--speaker", required=True, help="the cast name to describe, or 'narrator'")
    add_server_arguments(describe, settings)
    describe.set_defaults(run=run_describe)

    plan = passes.add_parser("plan", help="have llama plan a scene as turns, a paragraph each; Narrative Lab only")
    plan.add_argument("work", type=Path)
    plan.add_argument("--scene", help="the scene to plan again (an id, e.g. s3); without it, --direction starts the next scene")
    plan.add_argument("--from", dest="start", help="keep the turns before this one (an id, e.g. t4) and plan the rest again")
    plan.add_argument("--direction", default="", help="where the story heads next, loosely, e.g. 'she lies about the letter'")
    add_server_arguments(plan, settings)
    plan.set_defaults(run=run_plan)

    populate = passes.add_parser("populate", help="have the writer write a planned scene, one paragraph per turn; Narrative Lab only")
    populate.add_argument("work", type=Path)
    populate.add_argument("--scene", help="the scene to write (an id, e.g. s3); the last scene without it")
    populate.add_argument("--only", help="write just these turns again (ids, e.g. 't2, t5'); otherwise every turn without text")
    populate.add_argument("--extend", action="store_true", help="carry the --only turns' paragraphs on instead of writing them again")
    add_writer_arguments(populate, settings)
    add_services_argument(populate)
    populate.set_defaults(run=run_populate)

    render = passes.add_parser("render", help="synthesize chunks and assemble story.mp3")
    render.add_argument("work", type=Path)
    add_render_arguments(render, settings)
    render.add_argument("--only", help="re-render just these chunks as fresh takes, e.g. '4, 9-11'")
    render.add_argument("--retry", action="store_true", help="retry takes with a problem even when the story has retries off")
    render.add_argument("--llm-url", default=settings.llm_url)
    render.add_argument("--tts-url", default=settings.tts_url)
    render.add_argument("--ask-timeout", type=float, default=120)
    add_services_argument(render)
    render.set_defaults(run=run_render)

    review = passes.add_parser("review", help="answer questions that took their default")
    review.add_argument("work", type=Path)
    review.add_argument("--kind", choices=sorted(REVIEWS), help="only this kind of question")
    review.set_defaults(run=run_review)

    story = passes.add_parser("run", help="walk one story through every pass, pausing to review between them")
    story.add_argument("story", type=Path)
    story.add_argument("work", type=Path)
    story.add_argument("--until", choices=[p.name for p in FULL_RUN[:-1]], help="stop after this pass")
    add_server_arguments(story, settings)
    story.add_argument("--tts-url", default=settings.tts_url)
    story.add_argument("--voices", type=Path, default=Path(settings.voices))
    story.add_argument("--ask-timeout", type=float, default=120)
    story.add_argument("--max-chars", type=int, help="chunk size limit; defaults to the TTS engine's")
    add_render_arguments(story, settings)
    story.set_defaults(run=run_story)

    return parser


def main():
    args = build_parser(load_settings()).parse_args()
    try:
        args.run(args)
    except StoryError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    run_profiled(main)
