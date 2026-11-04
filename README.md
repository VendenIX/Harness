# Harness

A personal orchestration layer around Claude Code. It scaffolds an agentic structure into any
project (orchestrator and role subagents, task graph, verification gates, adversarial review,
memory as an Obsidian vault), and will run that orchestrator autonomously inside time windows,
sharing the GPU and CPUs across projects. Design (intent): [`docs/design.md`](docs/design.md);
technical documentation (what is implemented, and how): [`docs/technical.md`](docs/technical.md).

Status: milestone M1 (scaffolding, task graph, memory) plus a single-project unattended runner.
Leases, sandbox, multi-project supervisor and retro come next (design, section 15).

## Install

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
harness usage                                       # turns, cost, tokens, subscription quota
harness stop                                        # stop a background run
```

`harness run` has no sandbox yet (milestone M2): use it on projects where that is acceptable.
Its log is `.harness/runs/log.md`, one transcript per session next to it. It guards the
subscription: no new session once the 5-hour window is 80% used (7-day: 85%), the running
session is stopped at 95%, and each session and run has a dollar-equivalent cap; all in the
`budget` section of `.harness/project.yaml`.

Typical loop, without opening Claude Code: `harness objective new "…"`, read the plan
(`show`), `revise` it or `approve` it, then `harness run --objective <id> --until HH:MM --tmux`;
answer owner questions with `harness task answer`. Interactively, `/objective <goal>` in Claude
Code runs the same orchestrator protocol (`docs/agents/orchestration.md`). Open `docs/memory/` as an Obsidian vault.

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
