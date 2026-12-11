# Harness

A personal orchestration layer around [Claude Code](https://claude.com/claude-code). It
scaffolds an agentic structure into any project (an orchestrator and role subagents, a task
graph, verification gates, adversarial review, memory as an Obsidian vault), then lets that
orchestrator work with you step by step, or alone inside a time window you choose.

<p align="center"><img src="docs/img/schemaHarness.png" alt="Prompt engineering, context engineering and harness engineering as nested layers around the model" width="820"></p>

I wrote it for my own projects, and Harness has largely built itself under my supervision.
It is shared as is, in case it is useful to someone else.

> **Status: early beta (0.1.0b1), honestly closer to an alpha.** It works for me, every day,
> on Linux. Expect rough edges, breaking changes and commands that will be renamed. Design
> (intent): [`docs/design.md`](docs/design.md); what is implemented and how:
> [`docs/technical.md`](docs/technical.md).

## Read this first: use at your own risk

Harness starts AI agents that read, write and run code on your machine, sometimes while
nobody is watching. **You are responsible for what it does on your machine and in your
projects.** The software is provided "as is", without warranty of any kind (see
[`LICENSE`](LICENSE)); the author is not liable for lost work, damaged files, leaked data,
spent compute or subscription quota, or any other harm.

Most of this code was written by agents that Harness supervised, reviewed by other agents and
by me. That is not an audit: **it almost certainly contains bugs and security
vulnerabilities**, including in the parts meant to contain the agents. Be careful:

- Keep the projects you give it under git, with a backup elsewhere.
- Do not run it on a machine or account that holds secrets you cannot afford to leak.
- The sandbox (below) is opt-in, Linux only, and leaves the network open: a session can send
  out anything it is allowed to read.
- Start with short time windows and read what was done before giving it longer ones.

## What is a harness, and why it matters

An agent is a model inside a harness. The model only predicts the next token; the harness is
all the code around it: the loop that keeps calling it, what it is shown, its tools, its
memory, its limits, and how its work is checked. With the model held fixed, changing the
harness alone moves a Terminal-Bench 2.0 score from 58% to 82%.

The field moved in three steps, each one wrapping the previous (figure at the top).

Prompt engineering writes good instructions. Context engineering assembles what goes into the
window at each call. Harness engineering decides everything else: where the state lives, when
a session ends, who checks the work, and what must never be left to the model's good will.

It matters most on long tasks, where agents fail in ways a better prompt does not fix
(numbers from recent preprints, reviewed in
[The State of the Harness](https://vendenix.github.io/portfolio/blog/2026/the-state-of-the-harness/)):

| Failure on long tasks | What Harness does about it |
|---|---|
| **Context inertia.** As a session grows, edits shrink and reasoning thins out; the agent circles in one "idea basin". | Each task goes to a subagent with a fresh, targeted brief; long sessions are cut on a token budget and continue from a handoff file. |
| **Premature abandonment.** The agent declares a plateau and stops trying, while still spending most of its budget. | Resets are scheduled by budget, not by "it seems stuck": plateau detectors fire too late. |
| **The conversation as a database.** Decisions and results live only in the chat, with no index and no delete. | State lives in plain files under git: the task graph, memory notes, reviews, the handoff. A session can be dropped at any time. |
| **Memory rot.** Unmaintained notes and skills contradict each other; a corrected fact keeps coming back; a full LLM rewrite can wipe a memory. | One short, typed, linked note per item, checked by a linter; notes are added or replaced one by one, never rewritten wholesale. |
| **Self-assessment.** "Done" from the agent that did the work means little. | A task is done when its validation passes on the current code and, if required, a separate reviewer accepts it; a judge checks the objective. |
| **Parallel writers.** Several agents writing fragment the decisions. | Many readers (reviewers, workers, judge), one writer: only the orchestrator changes the graph and commits, one commit per task. |
| **What the model cannot see.** Models misjudge their own context length, budget and quota. | Budget, quota, cost caps and stopping are enforced in code, outside the model. |

The rule behind it: what the model can observe from its context can be delegated to it; what
only the system can observe stays in code.

## Two ways to use it

The same project structure supports two styles. Both are shown below on a real run, with
screenshots of my terminal.

<table>
<tr>
<th width="18%"></th>
<th width="41%">A. Through Claude (recommended)</th>
<th width="41%">B. With commands, in a time window</th>
</tr>
<tr>
<td><b>Idea</b></td>
<td>You stay in Claude Code and give an objective; the orchestrator runs Harness for you:
plan, subagents, gates, reviews, commits.</td>
<td>You never open Claude Code. You fix the objective and the tasks with <code>harness</code>
commands, then let fresh sessions work alone until a deadline.</td>
</tr>
<tr>
<td><b>You type</b></td>
<td><code>harness init</code>, <code>claude</code>, <code>/objective &lt;goal&gt;</code>, then
answer the questions it asks</td>
<td><code>harness objective new / revise / approve</code>,
<code>harness run --until 15:00 --tmux</code>, <code>harness task answer</code></td>
</tr>
<tr>
<td><b>Questions</b></td>
<td>Asked live, as a menu, when the decision is yours</td>
<td>The task is blocked, the rest goes on; you answer when you come back</td>
</tr>
<tr>
<td><b>Good for</b></td>
<td>Research and exploratory work, where you want to steer between steps</td>
<td>Well-specified work, overnight or during a meeting, with a fixed quota budget</td>
</tr>
<tr>
<td><b>Demo</b></td>
<td>LeNet-5 and VGG-16 on Imagenette, explained with LRP</td>
<td>A mini search engine (BM25) over Project Gutenberg books</td>
</tr>
<tr>
<td><b>What you see</b></td>
<td><img src="docs/img/demo/a14.png" alt="/clear in Claude Code"><br>
<img src="docs/img/demo/a15.png" alt="/objective with the prompt from the handoff"><br>
<sub>You drive with two commands: <code>/clear</code> for a fresh context, then <code>/objective</code> (the handoff gives the prompt, you can add a request).</sub><br>
<img src="docs/img/demo/a9.png" alt="Claude Code: an implementer and a reviewer working in the background"><br>
<sub>Then the agents work in your session; you can talk to the orchestrator at any time.</sub></td>
<td><img src="docs/img/demo/b16.png" alt="harness run in tmux: live log, task board, changed files"><br>
<sub>The <code>harness run --tmux</code> view: live log, task board, changed files.</sub></td>
</tr>
<tr>
<td></td>
<td align="center">⬇️</td>
<td align="center">⬇️</td>
</tr>
<tr>
<td><b>Result</b></td>
<td><img src="docs/img/demo/a19.png" alt="LRP heatmaps of LeNet-5 and VGG-16 in the notebook"><br>
<sub>LRP heatmaps of LeNet-5 and VGG-16, in the notebook the agents wrote.</sub></td>
<td><img src="docs/img/demo/b20.png" alt="The search CLI: top 10 books for 'white whale' with snippets"><br>
<sub>The search CLI: BM25 top 10 with highlighted snippets.</sub></td>
</tr>
</table>

### A. Through Claude (recommended)

**Demo: LeNet-5 on an ImageNet subset, explained with LRP.** A small CNN is trained on
[Imagenette](https://github.com/fastai/imagenette), compared to a majority-class baseline and
a pretrained VGG-16, and both are explained with layer-wise relevance propagation
([zennit](https://github.com/chr-peters/zennit)). One GPU, about an hour of agent time.

**1. Create the project and the Harness structure.** Start from an empty git repository
(here a fresh clone), then `harness init`. It creates the rules, the agents, the task graph
and the memory, and never overwrites a file.

![git clone of an empty repository](docs/img/demo/a0.png)
![cd into the project](docs/img/demo/a1.png)
![harness init: the files it creates](docs/img/demo/a2.png)

**2. Open Claude Code.** Claude Code asks once whether you trust the folder: the project's
`.claude/settings.json` pre-approves a few read-only commands and declares the hooks that
stop long sessions.

![claude: trust the folder](docs/img/demo/a3.png)

**3. Give the objective.** Type `/objective` followed by what you want, as precisely as you
can (success criteria, constraints, budget):

```text
/objective Train a LeNet-5-style CNN (adapted to 64x64 RGB) on Imagenette 320px, with a
fixed seed and a held-out split; report top-1 accuracy against a majority-class baseline
and a pretrained VGG-16 evaluated on the same split. Explain both models with layer-wise
relevance propagation using zennit (EpsilonPlusFlat composite, VGG canonizer), on the same
12 validation images, and save a figure image | LeNet-5 heatmap | VGG-16 heatmap. GPU:
one GPU, training under 20 minutes.
```

The orchestrator creates a work branch (`harness/<project>/<date>`) and proposes a breakdown:
each task has its role, its dependencies, checkable success criteria and a validation
command. The training task is an experimenter task, with its hypothesis written before
training.

![The proposed breakdown: five tasks](docs/img/demo/a4.png)

**4. Answer what is yours to decide.** Licences, data terms and the go for the plan are owner
decisions: the orchestrator asks them as a menu, with a recommendation, instead of choosing
for you. Your answers are recorded as decision notes in `docs/memory/`.

![Licences of zennit, Imagenette and the VGG-16 weights](docs/img/demo/a5.png)
![A licence for the project itself](docs/img/demo/a6.png)
![Go for the breakdown](docs/img/demo/a7.png)

**5. Let it work.** Each task goes to a subagent with a fresh context: first the implementer
builds the environment in the background. Then several agents run at once, here an
implementer on the data task and a reviewer checking another task. The orchestrator runs the
gate, sends the diff to a reviewer, and commits the task alone when both pass.

![The implementer starts the env task](docs/img/demo/a8.png)
![An implementer and a reviewer in the background](docs/img/demo/a9.png)

**6. Read the report at the stop.** When the session gets long, the hooks make the
orchestrator stop cleanly: it reports what is committed, the numbers, the decisions it took
that you can overrule, any check it changed ("gate edit") and its own mistakes. Here it also
flags that the VGG-16 score is inflated, because most Imagenette validation images are in
ImageNet's training set.

![Report: four tasks committed, accuracy table](docs/img/demo/a10.png)
![Decisions, gate edit, mistake fixed, how to continue](docs/img/demo/a11.png)

You can ask anything before moving on:

![Where are the outputs?](docs/img/demo/a12.png)
![Results, local-only files and process records](docs/img/demo/a13.png)

**7. Continue in a fresh session.** `/clear`, then `/objective`: the new session starts from
the handoff `.harness/next.md`. You can paste the prompt it suggested and add a request; here,
a notebook to explore the heatmaps.

![/clear](docs/img/demo/a14.png)
![/objective with the suggested prompt and a request for a notebook](docs/img/demo/a15.png)

**8. The objective is reached.** The last task is committed, and a `judge` with a fresh
context checked each success criterion before the orchestrator called the objective reached.
Questions left for you come at the end; only you close the objective and pick the next one.

![Objective reached: figure, notebook, results](docs/img/demo/a16.png)
![Choices made, questions for you, next objective](docs/img/demo/a17.png)

![The notebook: image, LeNet-5 relevance, VGG-16 relevance](docs/img/demo/a19.png)

**9. Your repository stays yours.** With the default visibility `private`, the agent files
(rules, task graph, memory, reviews) are versioned in a local sidecar repository
(`.harness/git`), not in your project's history.

![harness visibility: agent files in the sidecar](docs/img/demo/a18.png)

<details>
<summary><b>10. Optional: publish a clean history</b></summary>

The work branch holds one commit per task. To publish only the result, I asked Claude to
remove the references to memory notes from the tracked files, checked it, then copied the
tree into a single commit on a new `main`.

![Ask to remove references to memory notes](docs/img/demo/a20.png)
![What was changed, file by file](docs/img/demo/a21.png)
![git grep: no reference left](docs/img/demo/a22.png)
![Commit the clean-up](docs/img/demo/a23.png)
![A new orphan main](docs/img/demo/a24.png)
![Copy the tree of the work branch](docs/img/demo/a26.png)
![The files staged on main](docs/img/demo/a27.png)
![One commit on main](docs/img/demo/a28.png)
![Back to the work branch](docs/img/demo/a29.png)
![The published repository](docs/img/demo/a30.png)

</details>

### B. With commands, in a time window

**Demo: a mini search engine.** Pure Python over about 300 Project Gutenberg books: a
tokenizer, an inverted index on disk, BM25 ranking with snippets, a CLI, a single-page web UI,
and a benchmark against a naive grep baseline.

**1. Create the project.** Same `harness init`; here with `--visibility tracked`, so the agent
files are versioned in the project repository itself.

![harness init --profile python --visibility tracked](docs/img/demo/b0.png)
![harness visibility: tracked](docs/img/demo/b1.png)

**2. Write the objective.** `harness objective new` starts one short agent session that
proposes a plan: it changes nothing else.

```bash
harness objective new --id search "A mini search engine in pure Python (standard library only,
plus pytest) over about 300 public-domain plain-text books from Project Gutenberg, downloaded
by a script with a polite delay. A tokenizer, an inverted index saved to disk, BM25 ranking,
a CLI 'search <query>' that prints the top 10 with highlighted snippets, a single-page web UI
served by http.server, and a benchmark against a naive grep baseline: index time, query
latency p50/p95, precision@10 on 20 hand-written queries with their expected books. Tests
for every module. Success: the benchmark table in reports/benchmark.md and all tests green."
```

![harness objective new](docs/img/demo/b2.png)

The plan comes back with its success criteria, stop conditions, risks, and ten tasks with
their roles, dependencies and checks (`harness objective show search` prints it again):

![The proposed objective: success and stop conditions](docs/img/demo/b3.png)
![The tasks and their checks](docs/img/demo/b4.png)
![The tasks and their checks (end)](docs/img/demo/b5.png)

It ends with the questions only you can answer, each with the default it would take if you
approved as is:

![Questions for the owner, with their defaults](docs/img/demo/b6.png)

**3. Revise until it is right, then approve.** Answer these questions once, in one
`revise`: environment, dev tools, metric, data, network access. Unattended sessions will not be able to
ask you, so this is where your decisions go.

![harness objective revise](docs/img/demo/b7.png)
![The revised plan, and approve](docs/img/demo/b8.png)

**4. Commit the plan on a work branch.** `harness run` never works on `main`: it switches to
a work branch by itself, but needs a repository with at least one commit. Here the
repository was empty, so I made a first commit, my own work branch, and a commit of the
scaffolding with the approved plan (with `tracked` visibility they belong to the project).
`harness task status` shows the graph.

![An empty first commit on main](docs/img/demo/b9.png)
![A work branch](docs/img/demo/b10.png)
![Commit the scaffolding and the plan](docs/img/demo/b11.png)
![harness task status: ten tasks to do](docs/img/demo/b13.png)

**5. Start the window.** One command; with `--tmux` you get the live log, the task board and
the latest commits side by side. You can also close the terminal (`--detach`) and come back.

```bash
harness run --objective search --until 15:00 --tmux
```

The run states its budget at the start: at most 8 sessions, no new session once the 5-hour
quota is 80% used, a dollar-equivalent cap per session and per run.

![The run starts: budget, first task](docs/img/demo/b14.png)

**6. A question blocks one task, not the run.** Here the first task stopped on a failure
criterion (the system Python could not create the venv): it was committed as `[blocked]` with
a question for the owner. Answer it with `harness task answer`, and the task goes back to
`todo`.

![harness task answer](docs/img/demo/b15.png)
![The next session reads the answer and resumes](docs/img/demo/b16.png)

**7. Parallel work, gates, reviews.** Tasks that share no file run at the same time. Each one
passes its gate before it closes; a reviewer can ask for changes, and non-blocking remarks
become follow-up tasks in the graph. Decisions go to memory notes as they are taken.

![Two implementers in parallel](docs/img/demo/b17.png)
![Review round 2, a follow-up task, the commit](docs/img/demo/b18.png)

**8. The run stops by itself.** At the deadline, when the objective is reached, or, as here,
when the subscription quota passes its limit: 8 of 11 tasks committed, one commit each,
and the 5-hour window at 86%. Run the same command again once the quota has reset; the next
session reconciles what was in progress and continues.

![The run stops at the quota limit](docs/img/demo/b19.png)

**9. The result.** The search engine answers from the command line, with BM25 scores and
highlighted snippets:

![search white whale: Moby Dick first](docs/img/demo/b20.png)

Then, to see where things stand:

```bash
harness dash        # one line per task, then what waits on you
harness usage       # turns, cost, tokens, subscription quota
git log --oneline   # one commit per task, to review and merge
```

## What it does

- **Task graph** (`docs/tasks/graph.yaml`): each task has its files, its validation command,
  its dependencies and its role. Tasks that share no file can run in parallel.
- **Gates**: a task is done only when its validation passes on the current code and, when
  required, a distinct reviewer agent accepted it. One commit per task, on a work branch;
  you review and merge.
- **Memory**: decisions, pitfalls and experiments as small notes in `docs/memory/`, an
  Obsidian vault that the next agent reads instead of rediscovering.
- **Unattended runs**: `harness run` chains fresh Claude Code sessions until a deadline,
  watches the subscription quota and a cost cap, and stops long sessions with a handoff note.
- **Sandbox (opt-in, Linux)**: a bubblewrap wall so that an unattended session sees only its
  project, cannot install outside it, and leaves you at least 4 free cores.

## Why it is built this way

The background is in my post
[The State of the Harness](https://vendenix.github.io/portfolio/blog/2026/the-state-of-the-harness/),
a literature map that extends Drew Breunig's
[The State of Context Engineering](https://www.dbreunig.com/2026/10/24/the-state-of-context-engineering.html).
Its short version: keep the state outside the context, throw contexts away often, and put in
code what must not depend on a model's good will. Each choice below follows from that; none
of it is proven to be optimal, it is what works for me so far.

- **The repository is the memory, the session is disposable.** Everything an agent needs to
  resume lives in plain files: the task graph, memory notes, reviews, a handoff note. A
  session can then be dropped at any time without losing work. A conversation used as a
  database has no index, no schema and no delete.
- **Fresh contexts, cut on a budget.** Long sessions drift: agents fixate on one idea and
  repeat themselves (context inertia, the "idea basins" of
  [Fork-and-Flush](https://arxiv.org/abs/2610.07447)), and clearing the context while keeping
  the work helps ([Scaling Discovery Requires Forgetting](https://arxiv.org/abs/2610.20563)).
  So each subagent starts with a targeted brief (`harness task context`), and the orchestrator
  writes a handoff and stops at a token threshold. The trigger is a budget, not a guess that
  progress has stalled, since stall detection tends to fire too late.
- **Memory: one short note per item, typed and linked.** Decisions, pitfalls and experiments,
  each with an id (`[[D-012]]`), tags and links, readable in Obsidian. Only what a future
  agent could not rediscover from the code or `git log` is kept, and a linter checks the
  notes. Memories that pile up without curation contradict each other and can do worse than
  no memory at all; small, addressable notes are easier to correct, replace or delete.
- **Mechanize what can be checked.** A task is done when its validation passes on the current
  code (the gate is bound to the tree state and goes stale when the code changes), not when an
  agent says so. Hooks stop sessions, lint memory and refuse protected branches. Rules that
  are only written as prose get skipped.
- **Several readers, one writer.** Reviewers, judges and workers read; only the orchestrator
  changes the graph and commits, one commit per task. Parallel writers fragment decisions.
  The reviewer is a separate agent with a fresh context, whose job is to find why the work is
  wrong.
- **The owner keeps the decisions.** Agents never push, never merge, never approve their own
  gates, and never choose licences, priorities or visible defaults: they ask, and work on
  something else meanwhile.
- **Thin and small.** Harness adds scheduling, git and memory discipline around Claude Code; it
  does not reimplement a session runtime. Python, three dependencies, plain files.

### Inspirations

- A private research project of mine, where the orchestrator, role subagents, task graph,
  gates and review rounds were first tried by hand.
- [OpenRig](https://openrig.dev/): supervised background sessions, closure reasons on work
  items, addressable markdown, the knowledge maturity ladder for memory.
- OpenClaw: active hours with a flood guard, "reconcile prior work" on resume, and the routing
  rule: facts to memory, codebase rules to `AGENTS.md`, procedures to skills.
- gstack: gate integrity (every weakened check listed for the owner), test results bound to a
  tree hash, decision classes, provenance markers on handoffs.
- qm: an agent cannot declare itself done; a fresh-context judge decides; past mistakes become
  named review lenses.
- harness2: the prompt is a pointer and the evidence is files; at most one lesson per run.
- Drew Breunig's writing on context engineering, and the papers cited in my post.

The full table, idea by idea, is in [`docs/design.md`](docs/design.md), section 2.

## Install

Requirements: Linux, Python >= 3.11, [Claude Code](https://claude.com/claude-code) logged in
with a subscription; for the sandbox, `bwrap`, `taskset` and `systemd-run`.

```bash
conda create -n harness python=3.12
~/miniconda3/envs/harness/bin/pip install -e ".[dev]"
```

Projects call `harness` from `PATH`. Point it at a frozen copy built from a commit, so that
editing this checkout never runs half-written code in other projects' hooks; rerun after each
merge (it creates the `harness-stable` conda env on first use):

```bash
scripts/install-stable.sh [<rev>]     # default: HEAD; ~/.local/bin/harness -> harness-stable
```

## Use

```bash
harness init [path] --profile generic|python|node   # create what is missing, never overwrite
harness upgrade [--apply]                           # rewrite managed blocks from the templates

harness task check | status | ready | layers        # the graph: docs/tasks/graph.yaml
harness task context <id>                           # targeted brief for a subagent
harness task verify <id> | fresh <id>               # gate, bound to the code state
harness task close <id> done --results "…"          # close; commits the task alone

harness task start | review | attempt | answer      # every status change goes through here

harness visibility [private|knowledge|tracked] [--dry-run]   # where agent files are versioned

harness mem new decision "Title" --tag area/ui      # one note per item, next free id
harness mem lint | digest --tag area/ui | show D-001 | index

harness objective new "what you want" [--yes]      # an agent proposes a plan; nothing else changes
harness objective show | revise <id> "…" | approve <id> | list

harness run --objective mvp --until 23:30           # unattended, narrated live
harness run --objective mvp --until 23:30 --tmux    # same, in a tmux view: run | status | commits
harness run --objective mvp --until 23:30 --detach  # in the background
harness watch                                       # follow the sessions from another terminal
harness dash                                        # compact task board, then what waits on you
harness usage                                       # turns, cost, tokens, subscription quota
harness stop                                        # stop a background run

harness sandbox <project> on|off                    # the bwrap wall for unattended sessions
```

`harness run` logs to `.harness/runs/log.md`, with one transcript per session next to it. It
guards the subscription: no new session once the 5-hour window is 80% used (7-day: 85%), the
running session is stopped at 95%, and each session and run has a dollar-equivalent cap; all
in the `budget` section of `.harness/project.yaml`.

The sandbox is off by default. `harness sandbox <project> on` turns it on in your registry
(`~/.harness`); unattended sessions of that project then start inside the wall. I use it on
my own projects, but no automated test yet starts Claude Code inside it, and its accepted
risks (open network, a token the session can read) are listed in
[`docs/technical.md`](docs/technical.md), section 13.

Long interactive sessions stop by themselves: the project's hooks measure the context and,
past `session.soft_tokens` / `hard_tokens` (120k / 200k), have the orchestrator write
`.harness/next.md` and stop. Type `/clear` then `/objective` to continue from it; or set
`session.run_window: "20:00-07:00"` and inside that window the session hands the objective
over to `harness run --until 07:00` by itself (design, section 7.1).

## Develop

```bash
~/miniconda3/envs/harness/bin/ruff check harness tests
~/miniconda3/envs/harness/bin/mypy harness
~/miniconda3/envs/harness/bin/pytest -q
```

## Licence

[MIT](LICENSE). No warranty, no liability: see above.
