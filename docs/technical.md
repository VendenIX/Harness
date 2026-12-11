# Harness: Technical Documentation

Status: living document, first version (2026-11-03). It describes the system **as
implemented** on the branch `feat/session-handoff`; intended but unimplemented behaviour is
confined to Section 13 and to `docs/design.md`, which remains the statement of intent. Where
the two documents disagree, the code and this document prevail.

## Abstract

Harness is a thin orchestration layer around Claude Code that makes long-running, partly
unattended software work by language-model agents *auditable* and *interruptible*. It
represents work as a typed task graph stored in the project repository, admits a task as
complete only when a verification gate bound to the exact state of the code has passed
(and, where required, when a distinct reviewer has accepted it), commits each completed task
in isolation on a non-protected branch, and persists the knowledge produced along the way as
typed, linted memory notes. Because a model can neither measure its own context nor be relied
upon to stop, session length and termination are decided by code: hooks measure the context
from the session transcript, and a runner restarts fresh sessions under explicit time,
quota and progress budgets. This document specifies the data model, the invariants enforced
on it, the verification and commit protocols, the memory model, session control and the
unattended execution loop, and states the known limitations.

## 1. Introduction

### 1.1 Problem

A coding agent working for hours exhibits three failure modes that prose instructions do not
prevent. (i) *Unverified completion*: the agent reports a task as done on the basis of its own
reading of the code, or of a test run that predates its last edit. (ii) *Context
degradation*: the cost of a session grows roughly with the square of its number of turns, and
its reliability decreases as the context fills, yet the agent has no reliable measure of
either. (iii) *Loss of provenance*: decisions, failed experiments and pitfalls discovered
during the work are either lost with the session or accumulated as unstructured text that
later agents cannot query.

### 1.2 Approach

Harness addresses these failure modes by *mechanisation*: every rule whose violation is
costly is enforced by a program rather than stated to the model. The guiding principles are:

- **Thin layer.** Harness relies on Claude Code for the session runtime (subagents, hooks,
  skills, permission modes, `claude -p` with stream-json output) and adds only scheduling,
  verification, git discipline and memory discipline.
- **The repository is the state.** Everything required to resume work (graph, memory,
  handoffs) is a plain file in the project. Sessions are disposable.
- **Done means verified.** Completion is a property established by a gate, never a claim.
- **Owner sovereignty.** Agents never push, never merge into a protected branch, never
  answer their own owner questions, and never take decisions reserved to the owner
  (objectives, priorities, licences, visible defaults, irreversible actions).
- **Small.** Python, three runtime dependencies (`pydantic`, `pyyaml`, `typer`), plain files,
  no database, no daemon protocol.

### 1.3 Terminology

| Term | Meaning |
| --- | --- |
| *Owner* | The human who sets objectives, answers owner gates and merges. |
| *Orchestrator* | The main Claude Code session, following `docs/agents/orchestration.md`. |
| *Role* | A subagent definition in `.claude/agents/<role>.md` (implementer, reviewer, ...). |
| *Objective* | A goal with success and stop conditions; it groups tasks. |
| *Task* | A unit of work that fits one agent session, with declared files and validation. |
| *Gate* | One recorded run of a task's validation commands. |
| *Fresh gate* | A passed gate whose code state and command set equal the current ones. |
| *Owner gate* | A question attached to a task that only the owner may answer. |
| *Note* | A typed memory item (decision, pitfall, experiment, lesson). |

## 2. System Overview

Harness consists of a command-line program (`harness`, module `harness/cli.py`) and of files
it scaffolds into each managed project:

```
project/
├── AGENTS.md, CLAUDE.md -> AGENTS.md      common rules; Harness-managed blocks
├── .claude/
│   ├── agents/*.md                        role definitions
│   ├── skills/objective/SKILL.md          the /objective orchestrator entry point
│   └── settings.json                      permissions and hooks (merged, never overwritten)
├── .harness/
│   ├── project.yaml                       configuration (Section 3)
│   ├── gates/  runs/  session/  work/     runtime state, ignored by git
│   ├── proposals/                         objective proposals awaiting approval
│   └── next.md                            session handoff (Section 8)
└── docs/
    ├── agents/orchestration.md            the orchestrator protocol
    ├── tasks/graph.yaml                   the task graph (Section 4)
    ├── memory/                            notes, state.md, ontology.md (Section 7)
    └── reviews/                           reviewer reports
```

The modules map onto the concerns of this document as follows.

| Module | Concern | Section |
| --- | --- | --- |
| `project.py` | configuration schema, project discovery | 3 |
| `tasks/model.py` | graph schema, locked atomic update | 4 |
| `tasks/graph.py` | invariants, readiness, conflict detection, batching | 4 |
| `tasks/ops.py` | briefs, gates, freshness, closure, commits | 5, 6 |
| `memory/notes.py` | note schema, lint, digests, index | 7 |
| `hooks.py` | session-length control | 8 |
| `runner.py`, `usage.py`, `watch.py`, `dash.py` | unattended runs, accounting, live view | 9 |
| `planner.py` | objective proposals under owner approval | 10 |
| `scaffold.py` | `init` and `upgrade` | 11 |
| `compute.py` | CPU limits of gate commands | 5.3 |
| `visibility.py` | where agentic files are versioned | 12 |

## 3. Project Model and Configuration

A project is the nearest ancestor directory containing `.harness/project.yaml`
(`project.find_root`). The file is validated by a Pydantic schema that forbids unknown keys,
so a misspelt option is an error rather than a silently ignored setting. Its sections are:

- `git`: `commit` (`owner`: agents never commit; `per-task`: `harness task close` commits),
  `protected` branches (default `main`, `master`), `push` (`never` or `work-branch`), and an
  optional commit `trailer`.
- `compute.free_cpus`: cores never used by gate commands (default 4).
- `budget`: limits of unattended runs (Section 9.2).
- `session`: `soft_tokens`, `hard_tokens` and `run_window` (Section 8).
- `max_parallel`, `path_prepend` (directories prepended to `PATH` for validation commands,
  e.g. a conda environment), `profile`, `tmux.side_pane`.

The set of valid roles is the set of files in `.claude/agents/`, plus the pseudo-role
`human` for tasks that the owner performs.

## 4. The Task Graph

### 4.1 Data model

`docs/tasks/graph.yaml` holds a list of objectives and a list of tasks (`tasks/model.py`).
A task carries, besides its identity and prose (`title`, `goal`, `description`):

- planning fields: `objective`, `agent` (role), `priority` (1 to 3), `depends_on`,
  `success` and `failure` criteria, `files` (paths it writes), `context` (note ids, paths or
  `path#heading` references), `tags` (memory tags whose digest is included in the brief),
  `validation` (shell commands), `resources` (`gpu`, `cpus`), `review_required`,
  `max_attempts`;
- execution records, append-only by convention: `attempts`, `gates`, `reviews`;
- outcome fields: `status`, `closure`, `owner_gate`, `results`, `handoff`, `started`,
  `closed`.

The status set is `todo`, `in_progress`, `review`, `failed`, `blocked` (open) and `done`,
`dropped` (closed). A `Closure` must carry at least one of `evidence`, `blocked_on`,
`handed_off_to` or `reason`: a task never leaves the open states silently.

Figure 1 gives the transitions and the command that performs each of them. Closing commands
accept any open status; the guards of `done` are those of Section 6.

```mermaid
stateDiagram-v2
    [*] --> todo: objective approve / graph edit
    todo --> in_progress: task start
    failed --> in_progress: task start
    in_progress --> review: task review (round recorded)
    in_progress --> failed: task attempt failure
    review --> failed: task attempt failure
    in_progress --> todo: task attempt replan | abandoned
    review --> todo: task attempt replan | abandoned
    in_progress --> done: task close done [fresh gate, review, results]
    review --> done: task close done [fresh gate, review, results]
    in_progress --> blocked: task close blocked [blocked_on, question]
    todo --> blocked: task close blocked
    blocked --> todo: task answer
    todo --> dropped: task close dropped
    in_progress --> dropped: task close dropped
    blocked --> dropped: task close dropped
    done --> [*]
    dropped --> [*]
```

*Figure 1. Task life cycle. Every transition is a `harness task` subcommand writing the
graph through the locked update of Section 4.2.*

### 4.2 Concurrency control

Several processes write the graph concurrently: the orchestrator, `verify` runs that may last
an hour, the runner. `model.update(path, change)` therefore acquires an exclusive `flock` on
`graph.yaml.lock`, *re-reads* the file, applies the change function, writes to a temporary
file in the same directory and replaces the original with `os.replace`. Updates are thus
serialised and atomic, and a long gate cannot overwrite a change made while it ran. All
status transitions go through `harness task` subcommands, which use this primitive.

### 4.3 Invariants

`harness task check` (`graph.check`) rejects a graph that violates any of the following;
the list is the operational definition of a well-formed graph.

1. Every task refers to an existing objective and an existing role; an objective marked
   `done` has no open task.
2. Every non-human task declares `files` (required for conflict detection, 4.4).
3. At most one replan per task, and no more failures since the last replan than
   `max_attempts`.
4. No task is in progress inside an inactive objective. A started (non-human) task has
   every dependency at least in `review`, and a `done` task has every dependency `done`. No
   open task of an active objective depends on a task that will never be done (dropped, or
   in an inactive objective).
5. Closed and blocked tasks carry a closure; a blocked task names what it is blocked on, and
   a task blocked on the owner carries an `owner_gate` question.
6. A `done` task has `results`, a passed gate on its current command set, and, when
   `review_required`, an accepted review or a final `changes` round whose remaining items
   were handed to an existing follow-up task.
7. A `failed` task has a recorded attempt; the dependency relation is acyclic.

`check` also resolves every `context` reference, so a brief never points to a missing note
or heading.

### 4.4 Readiness, conflicts and batching

A task is *ready* when it is `todo`, its objective is active and all its dependencies are
`done`; ready tasks are ordered by `(priority, id)`. `task start` is slightly more permissive
than readiness: it also accepts dependencies in `review`, whose output already exists, so
that the orchestrator can pipeline a task behind a dependency awaiting its reviewer;
invariant 4 still forbids a `done` task whose dependencies are not done. Two tasks *conflict* when one declared
path equals, or is a path prefix of, a path of the other; a task without declared files
conflicts with every task. `busy` withholds ready tasks that conflict with a running one, and
`batches` greedily partitions the remainder into groups of at most `max_parallel` mutually
non-conflicting tasks containing at most one compute-heavy task (`gpu` or `cpus > 0`). Human
tasks are never batched with others. Because agents share a single working tree, this
file-level exclusion is the only isolation between parallel subagents, which is why
invariant 2 is enforced.

### 4.5 Briefs

`harness task context <id>` assembles the brief given to a subagent: the task's fields, the
`handoff` of each dependency (its `results` when it has no handoff), the referenced notes or document sections, and
a digest of the notes matching its tags. The orchestrator passes this brief rather than its
own context, which keeps subagent contexts small and reproducible.

## 5. Verification Gates

### 5.1 Code-state fingerprint

A gate must certify a specific state of the code. `ops.tree_fingerprint` computes a SHA-256
over (a) the commit id of `HEAD`, (b) the diff of the working tree against `HEAD`, and (c)
the names and content hashes of untracked, non-ignored files. Paths written by the
orchestration itself (`docs/tasks`, `docs/reviews`, `docs/memory`, `.harness`) are excluded,
since they change at every gate and do not constitute code. The fingerprint is taken
*before* the validation commands run, so a command that modifies the tree cannot certify its
own output.

### 5.2 Gate record and freshness

`harness task verify <id>` runs each validation command with `bash -c` from the project
root, logs the combined output to `.harness/gates/<id>-<timestamp>.log`, and appends a
`Gate` record containing the outcome, the failed commands, the fingerprint (`tree`), a hash
of the command list (`commands`) and the host name. A gate is *fresh* for a task if and only
if it is the task's last gate, it passed, its `tree` equals the current fingerprint and its
`commands` equals the hash of the current validation list. Any later edit to the code, or to
the validation commands themselves, therefore invalidates the gate; in particular, weakening
a test or removing a command cannot be combined with an earlier passing run.

### 5.3 Compute limits

Gate commands run on at most `nproc - compute.free_cpus` cores: they are pinned with
`taskset` when available, and the common thread-pool variables (`OMP_NUM_THREADS`,
`MKL_NUM_THREADS`, ...) are set to the same bound (`compute.limited`). Each command has a
timeout (one hour by default), recorded as exit code -1.

## 6. Closure and Commit Protocol

`harness task close <id> <status>` is the only way to close a task.

- **done** requires a fresh gate (when the task has validation commands), a passed review
  when `review_required`, non-empty `results`, and evidence (by default the last gate log).
- **blocked** requires `--blocked-on owner:<...>|external:<...>`, and a `--question` when
  blocked on the owner, which becomes the task's `owner_gate`.
- **dropped** records the reason or the task that carries the work on.

Each closure appends an `Attempt` (outcome `success`, `failure` or `abandoned`). Under
`git.commit: per-task`, `_commit` then creates exactly one commit containing the task's
declared files, the graph, the memory folder and the reviews folder, and nothing else (the
paths are passed to `git commit -- <paths>`, so unrelated changes of a parallel task remain
uncommitted). The commit is refused on a protected branch. Its message contains the task
id and title, the results (or the blocking reason and question, with a `[blocked]` marker),
and references to the gate log and the last review. With `git.push: work-branch` the work
branch is pushed afterwards; a failed or timed-out push keeps the commit locally. Harness
never merges: the owner reviews the branch commit by commit.

When the visibility mode hides some of these paths (Section 12), the commit is split: the
visible paths are committed to the project repository first, with a message reduced to the
title and results, and the hidden ones (typically graph, memory and reviews) are then
committed to the sidecar repository with the full record and the project commit id. A failed
sidecar commit is reported and never rolls back the project commit; the files remain on disk.

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant S as Subagent (role)
    participant H as harness task
    participant G as graph.yaml (locked)
    participant R as Reviewer
    participant Git as git (work branch)
    O->>H: start <id>
    H->>G: todo → in_progress
    O->>H: context <id>
    H-->>O: brief (task, dependency handoffs, notes)
    O->>S: brief
    S-->>O: report (files changed, numbers)
    O->>H: verify <id>
    H->>H: fingerprint tree, run validation (CPU-limited)
    H->>G: append Gate(passed, tree, commands)
    opt review_required
        O->>R: brief + diff
        R-->>O: report in docs/reviews/
        O->>H: review <id> <file> <verdict>
        H->>G: append Review, in_progress → review
    end
    O->>H: close <id> done --results
    H->>H: guard: gate fresh? review passed? results?
    alt guard holds
        H->>G: → done, Closure, Attempt(success)
        H->>Git: commit -- task files, graph, memory, reviews
        Git-->>O: sha (or refusal on a protected branch)
    else gate stale or review missing
        H-->>O: refused: rerun verify / record review
    end
```

*Figure 2. Verification, review and closure of one task. The refusal branch is what makes
"done" a verified property: a stale gate (code or commands changed since step 9) sends the
orchestrator back to `verify`.*

## 7. Memory

### 7.1 Note model

Memory lives in `docs/memory/` as Markdown files with YAML front matter, one item per note
(`memory/notes.py`). Four types exist, each with an id prefix and a folder: decisions
(`D-`, `decisions/`), pitfalls (`P-`, `pitfalls/`), experiments (`EXP-`, `experiments/`) and
lessons (`L-`, `lessons/`). The front matter records `stage`, `source` (owner, observed,
experiment, inferred, cross-project), `confidence`, `tags`, `warrant`, `applies_when`, and
`supersedes`/`superseded_by`. Besides notes, `state.md` holds the current state and
priorities (at most 80 lines), and `ontology.md` declares the tag namespaces.

### 7.2 Maturity and warrant

The `stage` field orders knowledge by maturity: `wip`, `provisional`, `established`,
`canonical`, then `superseded` or `retired`. A note at `established` or `canonical` must
carry a non-empty `warrant`, the compressed evidence that justifies it. This makes the
strength of a claim explicit and prevents a conjecture from acquiring authority merely by
being written down.

### 7.3 Lint

`harness mem lint` reports as errors: duplicate ids; a type, id prefix, folder or file name
that disagree; a warranted stage without warrant; a superseded note without successor;
references to unknown notes; malformed tags or tags in an undeclared namespace; and
`[[wiki links]]` that resolve to no Markdown file of the vault (with a suggestion when the
link uses an id instead of a file name, since Obsidian links by file name). It warns when two
tag values of one namespace differ by a few characters (vocabulary drift), when supersession
links are not reciprocal, and when `state.md` exceeds its length limit.

### 7.4 Access

`harness mem new <type> "<title>"` allocates the next free id. Agents consume memory through
digests (`mem digest --tag ...`) and task briefs (4.5) rather than by reading the whole
vault. The folder is intended to be opened as an Obsidian vault.

## 8. Session-Length Control

The hooks scaffolded into `.claude/settings.json` call `harness hook <event>`
(`hooks.py`). The design rests on the observation that the context size is measurable from
outside the model but not from inside it.

- **Measurement.** After each `Bash`, `Agent` or `Task` tool call of the main thread
  (subagent calls are ignored), the `post-tool-use` hook reads the tail of the session
  transcript and takes the context size of the last main-thread model call as the sum of its
  input, cache-read and cache-creation tokens.
- **Soft limit** (`session.soft_tokens`, default 120k). The hook speaks only at a task
  boundary, i.e. when the tool call was a `harness task close`, and asks the session to start
  no new task, write `.harness/next.md` and stop.
- **Hard limit** (`session.hard_tokens`, default 200k). At the first crossing the hook asks
  the session to finish or record the current task immediately, then hand off and stop.
- **Stop.** Once a limit was signalled, the `stop` hook blocks a stop once if
  `.harness/next.md` has not been written since the request. Afterwards it either tells the
  owner to `/clear` and resume with `/objective`, or, inside `session.run_window`, hands the
  objective over to a detached `harness run --until <end of window>`.
- **Start.** The `session-start` hook injects `.harness/next.md` after `/clear` or at
  startup, and asks a session resumed after compaction to wrap up.

```mermaid
flowchart TD
    A[tool call of the main thread] --> B{context ≥ soft_tokens?}
    B -- no --> Z[silent]
    B -- yes --> C{≥ hard_tokens?}
    C -- no --> D{was it a task close?}
    D -- no --> Z
    D -- yes --> E[ask: no new task, write next.md, stop]
    C -- yes, first time --> F[ask: finish or record current task, write next.md, stop]
    E --> S[stop hook]
    F --> S
    S --> W{next.md written since the request?}
    W -- no, hard level, first time --> X[block the stop once: write next.md]
    X --> S
    W -- yes --> R{started by harness run?}
    R -- yes --> Q[nothing: the runner starts a fresh session]
    R -- no --> T{inside run_window?}
    T -- yes --> U[detach harness run --until end of window]
    T -- no --> V[tell the owner: /clear then /objective]
```

*Figure 3. Session-length control by the hooks. The model is never asked to estimate its
own context; it is only told what to do once code has measured it.*

Hooks never fail the session: exceptions are logged to `.harness/session/hooks.log` and the
hook returns nothing. Per-session state (level reached, time of request) is kept in
`.harness/session/`.

## 9. Unattended Execution

### 9.1 Run loop

`harness run --objective <id> [--until HH:MM]` (`runner.run`) first switches from a protected
branch to the work branch `harness/<project>/<date>`. It then repeatedly starts a fresh
session `claude -p "/objective --auto <id>"` with stream-json output, a per-session dollar cap
and a timeout, and records its transcript in `.harness/runs/`. Between sessions it reads the
graph and git rather than the session's own account of its work.

### 9.2 Termination

Before each session the runner stops when any of the following holds: the window is over or
fewer than `budget.min_minutes_left` minutes remain; the last reported subscription
utilisation exceeds `budget.five_hour_max` or `budget.seven_day_max`; the run's accumulated
API-equivalent cost exceeds `budget.run_usd_max`; or no task of the objective can move
(`why_stop`: the objective is inactive, or every open task is blocked or human). During a
session, utilisation above `budget.hard_stop` terminates it. After a session the runner
stops on a usage-limit error, and when two consecutive sessions leave the *progress mark*
unchanged; the mark is a hash of the graph file, the `HEAD` commit and `git status`. The last
rule bounds the cost of a session that loops without effect to two sessions. The run ends
in any case after `--max-sessions` sessions (default 8).

```mermaid
flowchart TD
    S0[switch to work branch] --> P{before session n}
    P -- window over or too short --> E0[stop, exit 0]
    P -- quota above thresholds --> E2[stop, exit 2]
    P -- run budget spent --> E2
    P -- nothing can move --> E0
    P -- work available --> M[progress mark m₀ = hash of graph, HEAD, status]
    M --> L["claude -p /objective --auto (fresh session)"]
    L --> Q{after the session}
    Q -- hard quota stop or usage limit --> E2
    Q -- mark unchanged twice in a row --> E1[stop, exit 1]
    Q -- otherwise --> N{n < max_sessions?}
    N -- yes --> P
    N -- no --> E0
```

*Figure 4. The run loop of `harness run`. Decisions read the graph and git, never the
session's own account of its work.*

Quota figures are those reported by Claude Code in `rate_limit_event` messages; costs and
token counts are taken from the final `result` message (`usage.py`). `harness usage`
aggregates them over the transcripts, and `harness watch` and the tmux view narrate the run
live.

### 9.3 Isolation

Isolation is opt-in per project (D-015). The switch is the project's `sandbox` flag in the
owner's registry (`registry.sandbox_on`, read once per `Project` as `Project.sandbox`; set by
`harness sandbox <project> on|off`, which refuses with `HARNESS_RUN` set and writes nothing;
D-016); a `sandbox` key in `.harness/project.yaml` is dropped at load with one line on stderr.
`registry.resolve` is the one lookup of a project (name or path) and returns every entry for
its resolved root; `sandbox_on` is on if any is on, `register` refuses a root registered under
another name and `registry.single` (used by `set_sandbox` and the command) refuses a root
registered twice, writing nothing. `registry.load` reads a missing file, an empty file or
`projects:` with no value as no projects; invalid YAML or shape is one `FileFormatError` line.
`Project.sandbox` raises it; `runner.load_graph` then reads the graph the walled way (no
symlink followed, regular file only), while `run` and `claude_session` stop.
By default (no registry entry, no flag, or off), `runner` starts `claude -p ... --permission-mode <mode>` (default
`auto`, from `runner.PERMISSION_MODES`) as a plain child process with the owner's environment
plus `HARNESS_RUN=1`, the owner's Claude Code configuration and credential, and no CPU cap of
its own: it can read and write what the owner can, within its permission mode and the
PreToolUse guard.

With the switch on, every session `runner.claude_session` starts (those of `harness run` and
the planning sessions of `harness objective new`) goes through `harness/sandbox.py`:

- `open_session` reads the token (`~/.harness/secrets/claude-oauth-token`, one-line error when
  missing; `run` checks it, and the presence of `bwrap`, `taskset` and `systemd-run`, before
  any session), creates a fresh `CLAUDE_CONFIG_DIR` under `.harness/sessions/`, the project's
  caches and envs directories (`.harness/cache/{pip,conda-pkgs}`, `.harness/envs`, each
  ignoring itself in git); under a shared `flock` on `.harness/sessions/wall.lock`, held
  until the session ends, it creates the placeholders of the missing protected paths and
  records them with their identity (device, inode, ctime) and its pid. Every directory and
  file it creates or writes under the project is reached without following a symlink
  (component by component from the root with `O_NOFOLLOW`, files with `O_EXCL|O_NOFOLLOW`);
  a planted symlink or non-directory fails closed with one line (`sandbox.WallError`) before
  any write, also in `runner` before its first write under `.harness`, whose own git commands
  then ignore submodules and fsmonitor (`sandbox.harden_host_git`);
- `Wall.argv` builds `systemd-run --user --scope -p CPUQuota=<n*100>% -- bwrap ...`
  (pure; the full layout is `docs/design.md` 13.1-13.5): tmpfs home, project rw at its path
  with ro overlays or placeholders on Claude Code's protected paths (`.git/commondir`
  included), `.harness`, `.harness/cache`, `.harness/envs`, `.git` and the sidecar
  `.harness/git` self-bound so none can be renamed away (P-005), `.harness/runs` and
  `.harness/project.yaml` ro, conda base ro with only
  `harness-stable` and its `path_prepend` envs (writable envs only in `.harness/envs`),
  `--clearenv` plus the whitelist, `taskset -c` on the first `n` CPUs of the runner's
  affinity, and `claude` with `--strict-mcp-config` and the `--settings`
  locks. The token enters through `--args <fd>` from a pipe, never on a command line;
- after the session (in a `finally`; `SIGTERM` exits through it, a second `SIGTERM` is held
  until the cleanup ends) the placeholders still unchanged are removed, only if the exclusive
  lock is free (no other walled session of the project live; else the last one to end does),
  and any left is logged; a run killed outright is swept at its next session (`sandbox.sweep`,
  which skips records whose lock is held). The log gives the command that resumes each
  session. With the switch off none of this runs: no handler, no lock (D-015).

`n` is the project's `cpus` in the owner's registry, capped at `nproc - free_cpus`. Tests run
real bwrap with ordinary commands (`tests/test_sandbox.py`): other projects, `~/.ssh`,
`~/.claude`, `~/.harness` and `~/Documents` invisible, the project writable and its protected
paths read-only, installs outside the project's envs refused, `conda create -n/-p` and the
caches under the project, the parent's secrets absent, placeholders gone after a kill of the
runner, two overlapping walls keeping their masks, `.git`, `.harness` and every self-bound
or masked directory refusing a rename, planted symlinks failing closed with nothing written
outside, the last of two simultaneous ends cleaning everything, and one run through the real
`systemd-run --user --scope` (skipped without a user systemd).

## 10. Planning under Owner Approval

`harness objective new "<goal>"` (`planner.py`) runs a planning session that writes a
proposal (one objective and its tasks) to `.harness/proposals/<id>.yaml`. The proposal is
validated against the graph schema and then *merged in memory* with the current graph; it is
rejected if it reuses an id, assigns tasks to another objective, includes execution records,
or introduces any `check` error that the current graph does not already have. A rejected
proposal receives one retry with the errors. Nothing enters the graph until the owner runs
`harness objective approve <id>`; `revise` reruns the planner with the owner's feedback.

## 11. Scaffolding and Upgrades

`harness init` creates every missing template file and never overwrites an existing one.
Two kinds of files are merged instead: `.gitignore` is completed line by line (except in
`private` mode, where the ignore lines go to `info/exclude`, Section 12), and
`.claude/settings.json` receives the Harness hooks, permissions and environment keys while
preserving the project's own. `CLAUDE.md` is created as a symbolic link to `AGENTS.md`.
Template files contain *managed blocks* delimited by `<!-- harness:managed begin <name> -->`
and `<!-- harness:managed end <name> -->`; `harness upgrade` reports the difference between
the managed blocks of a project and those of the current templates, and `--apply` rewrites
only those blocks, leaving project-specific text intact.

## 12. Visibility of Agentic Files

The files Harness adds to a project fall into three families: *runtime* state (gate logs,
transcripts, locks), always ignored; *tooling* (`AGENTS.md`, `CLAUDE.md`, `.claude/`,
`.harness/project.yaml`, `docs/agents/`), the configuration of the agents, comparable to an
editor's settings folder; and *knowledge* (`docs/memory/`, `docs/tasks/`, `docs/reviews/`),
the decisions, experiments, plan and reviews produced by the work. Tooling is not part of the
deliverable; knowledge may or may not be meant for collaborators. The key `git.visibility`
selects one of three modes:

| Mode | Project repository tracks | Sidecar tracks |
| --- | --- | --- |
| `private` (default of new projects) | neither family | tooling and knowledge |
| `knowledge` | knowledge | tooling |
| `tracked` (projects created before the key existed) | both | nothing |

**Mechanism.** Hidden paths are listed in a managed block of the project repository's
`info/exclude`, a local ignore file that is never committed; in `private` mode the runtime
patterns are moved there as well, so that the project's `.gitignore` carries no trace of the
tool. Excluding alone would leave the hidden files unversioned, losing their history and the
ability to compare with a previous state; they are therefore versioned in a *sidecar*
repository, `.harness/git`, used as `git --git-dir=.harness/git --work-tree=.`. It has no
remote, so it cannot be pushed by accident, and its own exclude file keeps runtime state out.

**Search.** Claude Code's search tools are backed by ripgrep, which honours
`info/exclude`: an excluded `docs/memory/` would be skipped *silently* by agent searches, a
failure that looks like the absence of a relevant note. Harness therefore writes a managed
block of negations (`!docs/memory/`, ...) to a `.ignore` file, which ripgrep reads with a
higher precedence than git's ignore files, and excludes `.ignore` itself. A test checks that
`rg` finds a note under a hidden path and still skips runtime files.

**Switching.** `harness visibility <mode>` writes the mode to `project.yaml`, commits the
paths it hides to the sidecar, rewrites the two managed blocks and the Harness lines of
`.gitignore`, runs `git rm --cached` on newly hidden paths and `git add` on newly shared
ones, and commits the result to the project repository with a neutral message. Files never
leave the disk, the operation is idempotent, `--dry-run` prints the plan, and the switch is
refused on a protected branch or when unrelated changes are already staged (the commit takes
the whole index, since `git commit -- <paths>` would read the untracked files back from the
disk). History is never rewritten: when a path to hide is reachable from a remote ref, the
command warns that it remains in the published history. Without an argument the command
reports, per agentic path, where it is versioned and where the mode expects it.

**Interactions.** Hidden files are excluded from git's view, hence from the code-state
fingerprint of Section 5.1, as orchestration paths already were. The progress mark of the
runner (Section 9.2) and the stray-write check of the planner include the sidecar's state, so
that a session writing only hidden memory still counts as progress.

## 13. Limitations and Future Work

- **No cross-project leases.** The GPU/CPU leases shared across projects and the path grants
  (milestone M2, `docs/design.md` sections 6, 12, 13.8) are not implemented. Without
  the sandbox switch an unattended session has no CPU cap of its own (gates only, 5.3).
- **Sandbox v1: implemented, opt-in, used by hand, no automated live test.** The wall of 9.3
  follows `docs/design.md` 13 (decision notes D-001 to D-017, research `docs/research/sandbox.md`,
  experiment EXP-001). The owner has run Claude Code sessions inside it on their own projects,
  but the recorded live `claude -p` check (D-005, task `sandbox-live-check`) is not written:
  no test covers Claude Code starting inside this exact wall, the setup-token there, an empty
  `.mcp.json` placeholder, or the resume command outside the wall.
- **Sandbox v1: accepted risks.** The network stays open (D-001): a session can send out
  what the wall shows it, and reach host-local services (loopback listeners, abstract Unix
  sockets such as X11's) (research 2.1). The session can read its own token, from its
  environment or from `/proc/<pid>/environ` of the `claude` process, and send it out; a leak
  is worth model requests for up to a year (research 2.6; D-002). The shared conda cache,
  bound read-only (D-006), is readable from every wall; the per-session configuration is
  writable by the session, so it can widen itself within that session (research 2.2). A domain
  allowlist proxy (`--unshare-net`) is a later step and a new dependency decision (D-001).
- **Sandbox v1: open points.** How to revoke the token (not documented on the pages read,
  research 2.6); the results of the live check (D-005); `.harness/project.yaml` and
  `.harness/runs/` are ro inside the wall, but a session can commit a `project.yaml` change on a
  branch that a later host checkout brings back, and the rest of `.harness/` (gate records,
  proposals, `next.md`) is writable inside; a committed nested repository (gitlink) runs its
  own `core.fsmonitor` at the owner's own `git status` (the supervisor's git ignores
  submodules); `planner.py` writes `.harness/proposals/` by path (design 13.7); the
  `.harness/sessions/`, `cache/` and `envs/` directories ignore themselves with their own
  `.gitignore` rather than through the project template's `dot-gitignore`.
- **Sandbox pitfalls, for the implementation.** `AllowedCPUs=` is recorded and silently
  ignored under `systemd-run --user` here, because `cpuset` is not delegated to the user
  manager (P-001). The native sandbox's seccomp helper fails, and a nested bwrap cannot
  create its namespaces under the stacked AppArmor profile `unpriv_bwrap` (P-002). Binding
  all of `~/.claude` exposes every project's transcripts; `--ro-bind-try` silently skips a
  missing path, which the session can then create on the host; a wall that clears the
  environment must keep `HARNESS_RUN=1`; the hook's `runner.pid` liveness check is
  meaningless in the wall's PID namespace (P-003). The session can read its own credential,
  and `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` must not be set inside the wall before the live
  check, since it forces every command into a native sandbox that cannot start there (P-004).
- **Shared working tree.** Parallel subagents are isolated only by declared files (4.4). An
  agent writing outside its declared files is detected at review, not prevented.
- **Fingerprint scope.** Files ignored by git are not part of the code-state fingerprint
  (5.1); a gate does not certify generated artefacts kept in ignored paths.
- **Self-reported context.** Session control depends on the transcript format of Claude
  Code; if usage fields are absent the hooks remain silent rather than fail.
- **Visibility, remaining work.** History published before a project switched to `private`
  still contains its agentic files; a `harness publish` command that builds a clean history
  is not implemented. The default commit trailer (`git.trailer`) still names the model, and
  no lint yet flags memory ids or agentic terms in tracked files. Whether Claude Code's file
  pattern search and `@` file picker honour `.ignore` like its content search has not been
  verified. The sidecar is local: sharing hidden knowledge with collaborators through a
  sidecar remote is not implemented.
- **Not yet implemented from the design**: the per-window supervisor `harnessd`, the
  retrospective (meta-learning) at the end of a window, `harness review`, and the global
  Obsidian vault.

## References

- `docs/design.md`: design rationale, sources of the borrowed ideas, milestones and owner
  decisions.
- `docs/agents/orchestration.md` (template under `harness/templates/project/`): the
  orchestrator protocol executed by the model.
- `docs/research/sandbox.md`: evidence for the sandbox v1 (Claude Code's native sandbox
  versus a bwrap wall, runs on this machine, owner questions).
- `README.md`: installation and command summary.
