# Harness

A personal orchestration layer around Claude Code. It scaffolds an agentic structure into any
project (orchestrator and role subagents, task graph, verification gates, adversarial review,
memory as an Obsidian vault), and will run that orchestrator autonomously inside time windows,
sharing the GPU and CPUs across projects. Design: [`docs/design.md`](docs/design.md).

Status: milestone M1 (scaffolding, task graph, memory) plus a single-project unattended runner.
Leases, sandbox, multi-project supervisor and retro come next (design, section 15).

## Install

```bash
conda create -n harness python=3.12
~/miniconda3/envs/harness/bin/pip install -e ".[dev]"
ln -s ~/miniconda3/envs/harness/bin/harness ~/.local/bin/harness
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

harness mem new decision "Title" --tag area/ui      # one note per item, next free id
harness mem lint | digest --tag area/ui | show D-001 | index

harness run --objective mvp --until 23:30 [--detach] # unattended: fresh sessions until done
harness stop                                        # stop a background run
```

`harness run` has no sandbox yet (milestone M2): use it on projects where that is acceptable.
Its log is `.harness/runs/log.md`, one transcript per session next to it.

In a scaffolded project, `/objective <goal>` in Claude Code runs the orchestrator protocol of
`docs/agents/orchestration.md`. Open `docs/memory/` as an Obsidian vault.

## Develop

```bash
~/miniconda3/envs/harness/bin/ruff check harness tests
~/miniconda3/envs/harness/bin/mypy harness
~/miniconda3/envs/harness/bin/pytest -q
```
