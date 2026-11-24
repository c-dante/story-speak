# Narrative Lab

Built in `branches.py` (folders, the story so far, out of date), `narrative.py` (the turn harness: planning, writing,
checks, the script hand-off), `narrative_views.py` and the `/story/{branch}/lab` routes, with `Branch` and
`story_named` in `store.py`.

Write new story from where a chapter ends. A **branch** follows one chapter of a story (or of another branch) instead
of the chapter that comes next. You give it a title, a premise and its characters, then grow it a scene at a time: you
say loosely where the story heads, llama plans the scene as turns, and the writer writes each turn as a paragraph. The
scenes become the branch's script, speakers and all, and go on through the pipeline to audio.

## A branch is a story inside its parent

```
work/bohemia/                       the story
  chapters.json
  branches/
    the-second-stain/               a branch: a story folder of its own
      story.db                      branch.json and scenes.jsonl (the Lab's work), then the pipeline's records
      original.txt                  its text, once its scenes are used as its script
      branches/
        after-the-wedding/          a branch of the branch
```

- **A branch folder is a story folder.** `Story` already works on any folder, so every pass and every tab (Script,
  the paragraph page, Chapters, Chunks, Output) works on a branch unchanged once its script is made.
- **Provenance is the path.** A branch's parent is the folder above `branches/`; its ancestry is the chain of those
  folders up to the story. Nothing has to be looked up to trace a branch back to the chapters it follows.
- **A branch starts as one chapter** and can be split like any story's (its own `chapters.json`), **and branch
  again** from the end of any of them.

### Addressing a branch

Story names are folder names under `work/`, and every route takes one (`/story/{name}/{tab}`). A branch's name is its
path below `work/` with `/branches/` written as `~`: `bohemia~the-second-stain`, `bohemia~the-second-stain~after-the-wedding`.
`~` is never part of a slug, so the mapping goes both ways, and routes, links, jobs and logs keep taking one name.
`open_story` resolves it; the story picker shows each story's branches indented under it.

## Branching from the end of a chapter

A branch always starts after the last paragraph of a chapter, so the story so far is whole chapters and nothing after
the branch point can reach the model.

```json
{
  "title": "The Second Stain",
  "after": {"chapter_start": 0, "chapter_end": 13},
  "premise": "A second letter goes missing, and Holmes must search the house before the Prime Minister returns.",
  "characters": ["Holmes", "Watson"]
}
```

- `after` names the chapter by its start and end (original paragraphs, end exclusive): the chapter's identity in the
  parent's numbering, as chapters already use.
- **The story so far** is every chapter from the story's start to the end of that chapter, along the branch's
  ancestry. Each chapter contributes its summary (beats and cast), so every one needs a current summary. Planning a
  scene queues any missing summaries ahead of itself; the Lab also names them and offers Summarize.
- **On the Chapters tab** a chapter's end shows where the story goes from there: on to the next chapter, and to each
  branch that follows it ("↳ The Second Stain"), with "Branch from here" to start a new one.

### When the parent breaks the branch

The branch is **out of date** when the parent no longer supports it, and the Lab says why:

| Change in the parent | Shown as |
|---|---|
| the chapter it follows was split, merged or moved, so no chapter ends at `chapter_end` | "the chapter it branched after no longer ends at ¶ 12"; you pick the chapter it now follows in Set up |
| a character it uses was renamed, merged or deleted in the story's cast | "Irene is no longer in the cast" |
| its parent branch is out of date | "the branch it follows, “Window”, is out of date" |

Nothing changes by itself. A redone summary in the story so far doesn't make the branch out of date: the scenes
already written are text, and the next plan simply reads the new summary.

## Stages in the Lab

### Set up

Title, the chapter it follows, the premise (what the branch is about; every plan sees it), and its characters, picked
from the story's cast.

**One cast per story, owned by the story.** A branch adds no characters of its own. Its `cast.json` is always the
story's (the top of its ancestry), rebuilt whenever that changes, so voices, descriptions and sampling stay the same
everywhere. A character only a branch needs is added to the story's cast from the Cast tab, like any character; it
simply has no lines in the main story. A branch's Cast tab is read-only and links to the story's. The story's Cast tab
shows where each character's lines are: the main story, and each branch by title. A character who changes over time
is a new cast member ("Holmes (young)", "Holmes (retired)").

### Scenes

`scenes.jsonl`: the branch's scenes in order, each a direction and its turns. The scenes, in order, are the branch's
story.

**One step at a time, toward a loose direction.** The writer model is a roleplay model: good at playing one moment,
bad at writing toward an end point. Given where a scene had to end, it did whatever it liked. So nothing asks it to
plan: the harness (llama) plans, and the writer only ever expands one small step.

- **Direction:** you write where the story heads next, as loosely as you like ("Holmes looks for another way in, maybe
  the window"). It's a heading, not a target: the scene needn't get there, and the next direction carries on from
  wherever it stopped. A new scene starts only once the last one is written, so every scene continues from text.
- **Plan (llama):** the scene as turns, each one paragraph: whose moment it is (the narrator or a character), narration
  or dialogue, how a dialogue turn sounds (a delivery, which the script keeps), and one sentence of what happens. The
  prompt carries the story so far (chapter beats), the premise, the characters, the end of the text so far and the
  direction. About five turns (`SCENE_TURNS`), split between narration and dialogue as the parent splits its
  paragraphs (`scene_mix`, from `measure_pace`), at least one of each. The parent's pace is per summary beat, and
  summaries take small steps, so it sets the mix, not the size: sized as one beat, a scene came out as one turn of
  each. A plan far off the mix, or with a speaker outside the cast, is asked for again, naming the problem.
- **Write (writer):** each turn as one paragraph, in order, from an RP transcript sent as a single user message: a
  `System:` part (the writer's part and the standing material: story so far as chapter beats, premise, characters,
  how they talk), the branch's earlier turns (the last 16) as `User:` cue and `Assistant:` paragraph pairs ("Holmes's
  turn, dialogue, tender: Holmes says goodnight"), this turn's cue with who it belongs to and the next turn's intent
  held back ("not yet"), and a closing `Assistant:` for the reply. Never the direction or anything further ahead.
  Copy prompt gives exactly this text, so what you try by hand is what runs. Sent as real chat roles, the writer's
  template (Mistral Nemo, Tekken) moved the material after the whole history and closed every earlier paragraph as a
  finished reply, and it wrote far worse than the same text pasted in by hand. The first scene has no history: the
  parent's own paragraphs aren't sent, as a new RP starts from its setup alone; the writer's part says the narrator is
  "I", in the past tense, since nothing shows it. A narration turn stops at its first blank line and keeps
  its first paragraph, so a writer that runs on can't take the next turn's place. Stopping at any line break cut the
  reply down to the label the writer sometimes puts first ("**Next paragraph:**") and a sentence. A dialogue turn
  doesn't stop there: the writer tends to put what the speaker does in one paragraph and their line in the next, and
  stopping at the break kept the action and lost the line. It keeps up to the first paragraph with a quote, joined
  into one. Markdown emphasis (`*great*`) is unwrapped. A character's turn, and the narrator's, gets `<in_character>`:
  who they are and lines they say in the story.
- **Dialogue intents are lines:** the planner writes a dialogue turn's intent as the gist of what the speaker says
  ("Holmes teases him that the clue was in plain sight"). Given an action instead ("Holmes gestures at the clue"),
  the writer played the action and nobody spoke.
- **Steer:** edit any turn (who, kind, delivery, intent, or its paragraph by hand; turns save themselves on change),
  add a turn of your own, delete one, rewrite one turn, **Continue** one (the writer is prefilled with the paragraph
  so far, without a paragraph break, and carries it on), or **↺ from here**: keep the turns before one and plan the
  rest again from the scene's direction, changed first to redirect it. Turns aren't reordered: each is written from
  the ones before it. Ids are never reused, so a replanned turn is never mistaken for the one it replaced. A scene
  with a job queued or running is read-only until it lands.
- **Checks:** flagged on the turn, never fixed silently: no `Name:` labels, quotes closed, a dialogue turn has quoted
  speech, a narration turn has none (talk comes in its own turn), no stub under a third of the turn's length, no
  repeat of the text just before, and no narration calling the first-person narrator by name or "the narrator" (what
  characters call them in their lines is fine). The planner writes the narrator as "I" in intents too, since the
  writer follows an intent's wording. A turn with a problem is asked for once more; the attempt with fewest problems is
  kept. The one thing dropped rather than flagged is a heading or bold label before the paragraph, which only ever
  echoes the task.
- **Copy prompt** on a turn copies exactly what writing it sends the writer, prefill included.

### Into the pipeline

"Use as the branch's script" makes the scenes the branch's text and its script together: `original.txt` and the
cleaned text (already clean), the segments, and the attributed script, each quoted span spoken by its turn's speaker
with the turn's delivery, everything else the narrator's. A quote in a narration turn goes to the narrator, marked
for review. Clean, segment and attribute have nothing left to do, so the pipeline carries on from chunk, and the
branch's Script tab is where lines are reviewed. The branch is one chapter, titled as the branch; split it on its
Chapters tab like any story. Changing a scene afterwards marks the script older than the scenes.

## Jobs and passes

`plan` (llama) and `populate` (writer) are passes run as jobs on the branch, not part of a full run. Each names its
scene as its target, so the Lab shows what each scene is waiting for ("queued to plan", "writing turn 2 of 5…").
Plan & write queues both in one job. Turns alternate between the two models, so both servers stay up while the Lab
works: with a 24 GB card that means the writer at 16k context (or a q8_0 KV cache) and chatterbox stopped.

From the command line: `plan <branch> --direction "…"` starts the next scene; `plan <branch> --scene s2 [--from t4]
[--direction "…"]` plans one again; `populate <branch> [--scene s2] [--only t3,t5]` writes it.

## Audio

A branch renders like any story: its own chunks into its own `story.mp3`. Stitching the story so far with a branch,
to hear it as one story, is deferred.

## Tried and replaced

The Lab first planned a whole chapter up front as beats and had the writer turn each beat into paragraphs. What it
taught, and what carried over:

- **The writer can't write toward an end point.** Each beat's prompt carried every upcoming beat and "stop where the
  next beat begins"; the writer ran past it or ignored it. Planning moved to llama, and the writer now sees one turn.
- **The writer plans badly.** Beats came from the writer as JSON; llama plans now.
- **A seeded reply, then quitting.** The beats Lab seeded the writer's reply with the story's last paragraphs, which
  fixed it opening on the beat's note. Carried over to turns, every reply then ended on a finished paragraph and a
  break, which in the writer's chat format is where a reply ends: it often stopped at once or after a stub. Replaced
  by a fresh reply per turn; Continue still prefills, with the unfinished paragraph.
- **Chat roles, then a transcript.** The turns were sent as alternating chat messages; the same content pasted as one
  plain transcript wrote much better, so that's what's sent.
- **A whole-branch guidance note goes stale.** Written at the start, it kept pulling the writing back to it as the
  story moved on. The direction is per scene instead.
- **Revising inside the full prompt handed the old text back**, and numbered edits were more than the writer could
  follow. Steering is now by replanning turns, not rewriting passages.
- **A style guide made no difference** once the writer was its own model. Style now comes from the branch's own turns
  in the history, and from the parent's dialogue lines in `<how_they_talk>`.
- **The base instruct model wrote clinical, summary-like prose**, which is why prose has its own writer model at its
  own temperature (default 0.8; every other pass runs at 0).
- **Fingerprints, outdated badges and Done locks** tracked whether beats still matched what they were made from.
  For one person steering a scene at a time they were mostly noise and got in the way of experimenting; what's left
  is out of date (the parent broke the branch) and the script being older than the scenes.
