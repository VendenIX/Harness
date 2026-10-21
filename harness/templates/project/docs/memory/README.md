# Project memory

<!-- harness:managed begin memory -->
Shared by every agent and machine: it lives in the repository. The folder opens as an Obsidian
vault (one note per item, `[[wikilinks]]`, nested tags, the graph view shows how knowledge
grows).

| Where | What | When to read |
| --- | --- | --- |
| `state.md` | current state, priorities, next steps, environment | **always**, first (short) |
| `decisions/D-NNN-*.md` | decisions that constrain what follows: context, decision, consequences | when a task touches the subject (its tags) |
| `pitfalls/P-NNN-*.md` | traps already met: symptom, cause, fix | before touching the module, and after a failure |
| `experiments/EXP-NNN-*.md` | one note per experiment, negative ones included | before proposing an experiment |
| `lessons/L-NNN-*.md` | lessons about how the work goes, written by the retro | the orchestrator, at planning |
| `INDEX.md` | generated list of every note (`harness mem index`) | to browse |
| `ontology.md` | the tag namespaces | when tagging |

Agents do not browse the vault: `harness task context <id>` gives them the notes their task
lists and a one-line digest of the notes under its tags; `harness mem show <id>` prints one note.

## What deserves a note

Write only what a future agent needs, briefly (this is not a bible):

- **decision**: a medium or larger choice a future agent could undo by mistake without knowing
  it (an approach chosen over another, an owner rule, a contract). Not naming, small refactors,
  or what the code and `git log` already make obvious;
- **pitfall**: a bug whose cause was not obvious, or a trap that can come back: symptom, cause,
  fix, and a `module/` tag;
- **experiment**: hypothesis, setup, numbers, conclusion;
- a change of **state** (step done, priority changed): `state.md` and the graph, not a note.

Do not write implementation details (the code and git keep them), what only serves the current
session, or a copy of another file (link it).

## Note format

`harness mem new decision "Title" --tag area/ui` creates the file with its next id. The
frontmatter:

```yaml
id: D-004
type: decision              # decision | pitfall | experiment | lesson
title: …
date: 2026-10-21
stage: wip                  # wip | provisional | established | canonical | superseded | retired
source: owner               # owner | observed | experiment | inferred | cross-project
confidence: medium          # low | medium | high
tags: [area/ui]
warrant: ""                 # required from `established`: the evidence, compressed
applies_when: ""            # one line: when an agent should read this note
supersedes: []
superseded_by:              # required when stage is superseded
```

- **Maturity**: a note starts `wip`; it moves up only with new evidence, cited in `warrant`.
  A replaced note stays, `superseded` with `superseded_by`. Ids are never reused.
- **Links**: `[[D-004-short-title]]` (Obsidian links by file name; lint suggests the exact name).
- **Volatile values** (counts, versions, sizes) are not stored: write the command that gives
  them.
- `harness mem lint` checks ids, folders, stages, warrants, tags and links;
  `harness mem index` regenerates `INDEX.md`.
<!-- harness:managed end memory -->
