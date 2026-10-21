# Agent orchestration

<!-- harness:managed begin protocol -->
How an objective becomes work done, reviewed, verified and remembered. The orchestrator is the
main Claude Code session (`/objective`); the other roles are subagents defined in
`.claude/agents/`.

```
objective (written by the owner)
  -> plan: tasks and dependencies in docs/tasks/graph.yaml              (orchestrator)
  -> ready tasks, parallel batches: harness task ready
  -> targeted brief: harness task context <id>
  -> production: implementer | researcher | experimenter                  (subagents)
  -> gate: harness task verify <id>                                     (script, not an agent)
  -> adversarial review: reviewer -> docs/reviews/<id>-<n>.md            (if review_required)
  -> memory: graph, state.md, decision / pitfall / experiment notes
  -> close and commit: harness task close <id> done --results "…"
  -> next: next task | new attempt | replan | stop
```

## Roles

| Role | Job | Writes | Output |
| --- | --- | --- | --- |
| orchestrator (main session) | plan, delegate, judge reports, verify, keep memory, close tasks | graph, `docs/memory/`, `docs/reviews/` | stop summary |
| `implementer` | one code task with its tests and docs | the task's files | implementer report |
| `researcher` | sourced research | the task's documents | researcher report |
| `experimenter` | experiment with a hypothesis fixed in advance | experiment note, task scripts | experimenter report |
| `reviewer` | find why the work is wrong (code, metrics) | nothing (read-only) | verdict and defects |
| `doc-reviewer` | one-round review of a document, cheaper model | nothing | verdict and defects |
| `worker` | answer ONE question in at most 15 turns | `.harness/work/<task>/` only | a few lines, fixed format |
| `judge` | fresh-context check that an objective's success criteria are met | nothing | met / not met, with evidence |
| owner (`human`) | decisions, visual judgement, merges | — | answers |

## Orchestrator protocol

1. **Read the state**: `docs/memory/state.md`, `harness task check`, `harness task status`.
   Settle tasks left `in_progress`, `review` or `failed` by an interrupted session (`git status`
   and `git log` say what was really produced): resume, set back to `todo`, or close.
2. **Plan** (new objective or replan): tasks that fit one agent session, each with a goal,
   **checkable** success criteria, failure criteria, files, context references, tags and
   validation commands. A code task has at least lint and the tests of its module. Run
   `harness task check`. A new objective's breakdown is shown to the owner before it is
   written, unless the owner said to go on without asking.
3. **Choose**: `harness task ready`. A batch = tasks without a common file: they may run in
   parallel (at most 2 subagents at once, one heavy compute at a time). `human` tasks are asked
   to the owner, never simulated.
4. **Delegate**: set `in_progress`, give the subagent the output of `harness task context <id>`
   and nothing more. The orchestrator may do a small task itself; the review stays with a
   distinct agent.
5. **Judge the report**: status, files really changed (`git status`), numbers.
6. **Verify**: `harness task verify <id>`. Only a passed gate on the current code allows `done`.
7. **Review** if `review_required`: `reviewer` with the brief and the diff; save the report as
   `docs/reviews/<id>-<n>.md` and add it to the task's `reviews`. `changes`: fixes by a **fresh**
   agent (review file, handoff, file list), never the original agent resumed; then verify and
   review again (2 rounds at most).
8. **Close**: memory notes first (only what will serve), then
   `harness task close <id> done --results "<numbers>" --handoff "<what next tasks need>"`,
   which commits the task alone on the work branch.
9. **Continue or stop** (below).

### Handoffs carry their provenance

Each remaining item of a handoff ends with how it is known: `(ran: <command>)`,
`(read: <path>)`, `(checked: <state>)` or `(assumed)`. Whoever resumes checks `assumed` items
read-only before building on them.

### Owner gates

| Class | Who decides | Effect |
| --- | --- | --- |
| mechanical | agent | done, visible in the commit |
| taste | agent, then shown | recommended option taken, listed in the stop summary |
| challenge | owner | `harness task close <id> blocked --blocked-on owner:<id>` with an `owner_gate` question; move on to independent tasks |
| consent | owner | licence, priority, visible default, path outside the project, large compute: same as challenge |

## Limits and stop conditions

| Situation | Action |
| --- | --- |
| gate or review failed | new attempt with the cause in the brief (the `attempts` history is in it) |
| review `reject`, or approach clearly wrong | **replan** once per task (attempt `replan`, resets the failure count) |
| `max_attempts` failures since the last replan | `blocked`: owner decision |
| 2 review rounds without `accept` | `blocked`: owner decision |
| a decision that belongs to the owner | stop that task, ask, never choose in their place |
| objective reached (its `success` criteria checked by the `judge`) | **stop**: summary for the owner |

No endless loop: at most 2 attempts per task, 2 review rounds, 2 subagents at once.

**Stop summary**: tasks closed with their commits, numbers, reviews, taste decisions, gate
edits, open owner questions; then the `/objective …` command to paste into a fresh session
(remaining tasks in order, decisions already given by the owner).

## Parallelism

Subagents of one batch share the working tree. The guarantee is the `files` field: two tasks of
a batch share no file. Only writes are declared: a task that **reads** what another writes goes
through `depends_on`. A task that finds it must touch a file outside its list stops and says so.

## Atomic delegation

A worker answers one question with a fresh context (images to inspect, a small run to validate,
a measurement) and returns a few lines. One level only: a subagent does not start subagents. A
role that needs more than 3 images, a generation or a long measurement lists it under "Worker
requests" in its report and returns; the orchestrator runs the workers and resumes the role
with the answers.

## Where to see what

| Question | Where |
| --- | --- |
| what is going on, what is waiting? | `harness task status`, `harness task ready` |
| why was this task redone or replanned? | its `attempts` |
| what did the reviewer say? | `docs/reviews/` and the task's `reviews` |
| did the gate really pass, on this code? | the task's `gates`, logs in `.harness/gates/`, `harness task fresh <id>` |
| why this choice? already tried? | `harness mem digest`, `docs/memory/INDEX.md` |
<!-- harness:managed end protocol -->

## Project-specific additions

(none yet)
