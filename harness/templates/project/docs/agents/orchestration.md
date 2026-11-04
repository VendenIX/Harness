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

Every graph change goes through `harness task` (`start`, `verify`, `review`, `attempt`,
`close`, `answer`); only planning (adding objectives' tasks) edits `docs/tasks/graph.yaml` by
hand, in the format below. **Commits only happen through `harness task close`**: never ask the
owner to commit, and never leave a task's work uncommitted at a stop.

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
4. **Delegate**: `harness task start <id>`, give the subagent the output of
   `harness task context <id>` and nothing more. The orchestrator may do a small task itself; the review stays with a
   distinct agent.
5. **Judge the report**: status, files really changed (`git status`), numbers. A failed
   attempt: `harness task attempt <id> failure "<cause>"`, then a new attempt with the cause in
   the brief.
6. **Verify**: `harness task verify <id>`. Only a passed gate on the current code allows `done`.
7. **Review** if `review_required`: `reviewer` with the brief and the diff; save the report as
   `docs/reviews/<id>-<n>.md`, then `harness task review <id> <file> <verdict>`. `changes`:
   fixes by a **fresh** agent (review file, handoff, file list), never the original agent
   resumed; then verify and review again. At the **last round** (round 2), a `changes` verdict
   **without blocking defects** does not block the work: add a follow-up task (same objective,
   `depends_on` the task, the remaining items as success criteria, `review_required`), record
   the review with `--followup <new id>`, and close the task. Only a blocking defect or a
   `reject` at the last round blocks the task.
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
| challenge | owner | `harness task close <id> blocked --blocked-on owner --question "…"` (commits the work as `[blocked]`); move on to independent tasks; the owner answers with `harness task answer <id> "…"` |
| consent | owner | licence, priority, visible default, path outside the project, large compute: same as challenge |

## Limits and stop conditions

| Situation | Action |
| --- | --- |
| gate or review failed | new attempt with the cause in the brief (the `attempts` history is in it) |
| review `reject`, or approach clearly wrong | **replan** once per task (attempt `replan`, resets the failure count) |
| `max_attempts` failures since the last replan | `blocked`: owner decision |
| last review round `changes`, no blocking defect | follow-up task for the rest, close the task (step 7) |
| last review round with a blocking defect, or `reject` after a replan | `blocked`: owner decision |
| a decision that belongs to the owner | stop that task, ask, never choose in their place |
| objective reached (its `success` criteria checked by the `judge`) | **stop**: summary for the owner |

No endless loop: at most 2 attempts per task, 2 review rounds, 2 subagents at once.

**Stop summary**: tasks closed with their commits, numbers, reviews, taste decisions, gate
edits, open owner questions; then the `/objective …` command to paste into a fresh session
(remaining tasks in order, decisions already given by the owner).

## Session length

A long orchestrator session costs more at every turn and anchors on its own history; a fresh
one that reads the files does better. You cannot measure your own context, so the project's
hooks do: past `session.soft_tokens` (`.harness/project.yaml`) a message after
`harness task close` says to start no new task; past `session.hard_tokens` it says to hand off
the current task now. Either way, then:

1. leave no task half done without a trace: close it, or record where it stands (handoff
   with provenance);
2. write `.harness/next.md` (overwrite it), in this format:

   ```markdown
   ---
   objective: mvp              # the objective to continue
   status: continue            # continue | reached | blocked (nothing moves without the owner)
   ---
   ## Summary
   Tasks closed with their commits, numbers, reviews, taste decisions, gate edits, open owner
   questions.

   ## Next
   /objective mvp: <remaining tasks in order, decisions already given by the owner>
   ```

   With `status: reached`, `## Next` proposes the owner's next objective as a command they can
   run (`harness objective new "<goal>"`): a proposal only, objectives stay the owner's;
3. stop with the stop summary.

The owner continues with `/clear` then `/objective` (the new session is given
`.harness/next.md`). Inside `session.run_window`, the hook hands the objective over to
`harness run` instead, which continues in fresh unattended sessions: do no more work in the
stopped session.

## Unattended runs (`--auto`)

`harness run` starts fresh sessions with `/objective --auto <objective>` until the objective is
reached, nothing can move without the owner, the window ends or the session budget is spent.
In such a session nobody reads or answers questions:

- never ask a question and never wait for an answer: a decision that belongs to the owner
  becomes an owner question on its task (`close … blocked --blocked-on owner --question`), and
  the session moves on to independent tasks; a `taste` decision takes the recommended option
  and is listed in the stop summary;
- work only on the given objective; never create, reorder or close an objective other than by
  the `judge` confirming its success criteria;
- process **one batch** (at most 3 tasks), close them, update `state.md`, then stop: the runner
  starts a fresh session (short contexts are cheaper and steadier);
- do not start a task that cannot finish before the window ends (`date`); leave it `todo`;
- end with the stop summary: it is read later in `.harness/runs/`.

## Graph format

```yaml
objectives:
- id: mvp                       # written or approved by the owner
  goal: one sentence
  success: [checkable criteria]
  stop: [conditions to give up]
tasks:
- id: ops-core                  # lowercase, digits, dashes
  objective: mvp
  title: short title
  goal: one or two sentences
  description: optional details
  agent: implementer            # a role of .claude/agents/, orchestrator or human
  priority: 2                   # 1 high .. 3 low
  depends_on: [scaffold]
  files: [src/core/]            # paths the task writes (parallelism guarantee)
  success: [checkable criteria]
  failure: [when to stop and report]
  context: [D-002, docs/spec.md#Player]   # notes or document sections given in full
  tags: [area/core]             # digest of the memory notes under these tags
  validation: [npm run lint, npm test]
  resources: {gpu: false, cpus: 0}        # heavy compute needs
  review_required: true
  max_attempts: 2
```

Statuses, attempts, reviews, gates, closures and owner questions are written by
`harness task`, never by hand.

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
| history of the graph, memory, reviews, agent files | `harness visibility` says where they are versioned; under `private` (or `knowledge` for the agent files) they are in the sidecar: `git --git-dir=.harness/git --work-tree=. log -- <path>` (same for `show HEAD:<path>`) |
<!-- harness:managed end protocol -->

## Project-specific additions

(none yet)
