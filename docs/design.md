# Harness: design

Status: design of intent, first written 2026-10-21. Partly implemented (2026-11-03): M1
(scaffolding, task graph, memory), the hooks and per-task commits of M3, `harness upgrade` of
M5, and a single-project unattended runner (`harness run`) that precedes `harnessd` (M4); see
the table in section 15. What is implemented, and how, is specified in
[`docs/technical.md`](technical.md); where the two disagree, that document and the code
prevail.

Harness is a personal orchestration layer around Claude Code. It turns the agentic setup
proven in one of the owner's private personal repositories ("the origin project" below:
orchestrator + role subagents, task graph, verification gates, adversarial review, memory in
the repo) into a reusable tool that:

1. scaffolds that setup into any new project with one command;
2. runs the orchestrator **autonomously inside time windows**, restarting it when it stops;
3. shares the GPU and CPUs **across projects**, so parallel projects never fight;
4. commits validated work on a branch, so the owner reviews and merges per task instead of
   writing one large commit every one to two hours;
5. keeps project memory as an **Obsidian vault** with a typed, tagged, linked structure whose
   knowledge matures over time, and learns lessons about the harness itself (meta-learning).

## 1. Principles

- **Thin layer over Claude Code.** Claude Code already provides background sessions
  (`claude --bg`, `claude agents --json`, `attach`, `logs`, `stop`, `--resume`), hooks,
  subagents, skills and the `auto` permission mode. Harness adds scheduling, resources, git and
  memory discipline; it does not reimplement a session runtime (no tmux scraping, no daemon
  protocol, unlike openrig and openclaw).
- **The repo is the memory.** Everything an agent needs to resume lives in the project
  (task graph, memory notes, handoffs). A session is disposable; a fresh one per batch of tasks
  is the default (measured in the origin project: context cost grows with the square of
  turns).
- **Mechanize what can be checked.** Rules that matter are enforced by scripts and hooks
  (`verify`, memory lint, Stop hook, leases), not only written as prose. openrig's own docs admit
  "nothing in this document is mechanized"; gstack enforces only a few rails with hooks.
- **The owner keeps sovereignty.** Agents never push, never merge into `main`, never approve
  their own human gates, never decide licences, priorities or visible defaults.
- **Small.** Python, few dependencies (`pydantic`, `pyyaml`, `typer`), one CLI, plain files.
  If a feature needs a database, it is probably too big.

## 2. Ideas borrowed, by source

| Idea | Source | Where it lands |
| --- | --- | --- |
| Orchestrator + role subagents, `graph.yaml`, `context <id>`, `verify`, review rounds, turn budgets, atomic workers | origin project (private) | `harness task`, templates |
| Background sessions resumed by a supervisor, honest restore outcome (`resumed / fresh`) | openrig | `harnessd` |
| Evidence-gated wakeups instead of fixed cadence ("agents learn to answer the reminder") | openrig | supervisor tick |
| Work items close only with a closure reason (handed off, blocked on, done with evidence) | openrig | task `closure` field |
| Same filename at every level, `intent:` composed leaf to root | openrig | memory/task notes |
| Knowledge maturity ladder (`stage:`) and the warrant rule | openrig | memory schema |
| Heartbeat with active hours, flood guard, "reconcile prior work" on resume | openclaw | windows, resume prompt |
| Facts to memory, codebase rules to `AGENTS.md`, procedures to skills | openclaw | memory routing rule |
| The agent cannot declare itself done: Stop hook pushes back while the goal is open; a fresh-context judge decides completion | qm | Stop hook, `judge` role |
| "Wall of shame": past mistakes become named review lenses | qm | pitfalls feed reviewer |
| Provenance markers on handoff items, "verify first" on restore | gstack | handoff format |
| Decision classes: mechanical / taste / user challenge; unattended runs queue approvals and never self-approve | gstack | `pending/` gates |
| Gate integrity: every weakened test or skipped check listed for the owner | gstack | review digest |
| Test results bound to a tree hash (stale as soon as code changes) | gstack, origin project `fresh` | `verify` |
| Prompt is a pointer, evidence is files | harness2 | `context <id>`, retro |
| One lesson per run at most, with cue / lesson / evidence / confidence, `NO_ENTRY` allowed | harness2 | retro |
| Completion markers fingerprinted by configuration for crash-safe resume | harness2 | supervisor state |

## 3. Architecture

```
            ~/.harness/                      (machine-wide, outside any repo)
            ├── projects.yaml                registry: windows, priority, resources
            ├── leases/                      GPU / CPU leases (flock)
            ├── run/<project>/               supervisor state, wind-down flags, logs
            └── vault/  ──► Obsidian         global vault (symlinks to project memories)

  harnessd (systemd --user)                  harness CLI
  ──────────────────────────                 ─────────────────────────────────────
  tick every minute:                         harness init        scaffold a project
   window open? ready tasks?                 harness task …      graph: check/ready/context/verify/close
   lease available? session alive?           harness mem …       new/lint/digest/index
   ─► bwrap … claude -p "/objective --auto"  harness lease …     run a command under a lease
   ─► resume / fresh / wind down             harness status      all projects at a glance
   ─► retro at window end                    harness review      per-task digest, merge or reject
                                             harness up/down     start/stop a window by hand

  project repo
  ├── AGENTS.md, CLAUDE.md -> AGENTS.md
  ├── .claude/agents/*.md, .claude/skills/objective/, .claude/settings.json (hooks)
  ├── .harness/project.yaml                  project-level config (validation, roles, paths)
  └── docs/
      ├── tasks/graph.yaml
      ├── memory/        ◄── vault folder: state.md + one note per decision/pitfall/experiment/lesson
      └── reviews/
```

## 4. Scaffolding: `harness init`

`harness init [path] [--profile python|python-ml|node] [--name N]` creates what is missing and
never overwrites a file. Generated files carry managed blocks:

```markdown
<!-- harness:managed begin agents-core v3 -->
...content owned by Harness templates...
<!-- harness:managed end agents-core -->
```

Everything outside managed blocks belongs to the project. `harness upgrade` rewrites only
managed blocks, shows the diff, and never touches project-owned text. This is how lessons
graduated into the templates (section 10) reach existing projects.

Created by `init`:

| File | Content |
| --- | --- |
| `AGENTS.md` | common rules (managed core: git, verification, budgets, compute, language) + project section to fill |
| `CLAUDE.md` | symlink to `AGENTS.md` |
| `.claude/agents/` | `implementer`, `reviewer`, `researcher`, `experimenter`, `worker`, `doc-reviewer`, `judge` |
| `.claude/skills/objective/SKILL.md` | orchestrator protocol, interactive and `--auto` modes |
| `.claude/settings.json` | hooks (section 7), permission allowlist from the profile |
| `.harness/project.yaml` | interpreter, lint/type/test commands, heavy-compute commands, protected paths |
| `docs/tasks/graph.yaml` | empty objectives and tasks |
| `docs/memory/` | `state.md`, `README.md`, `ontology.md`, folders `decisions/ pitfalls/ experiments/ lessons/` |
| `docs/agents/orchestration.md` | the protocol, generic part managed |

`init` also registers the project in `~/.harness/projects.yaml` (no window by default) and links
its memory into the global vault.

## 5. Task graph

The origin project's task tool becomes `harness task`, generalized and translated:

- statuses `todo | in_progress | review | done | failed | blocked | dropped`;
- roles from `.harness/project.yaml` instead of a hard-coded list;
- `files` (written paths, the parallelism guarantee), `depends_on`, `success`, `failure`,
  `validate` (commands), `context` (memory ids and doc sections), `review_required`,
  `max_attempts`, `attempts`, `reviews`, `gates`, `handoff`;
- new: `resources` (`gpu: 1`, `cpus: 8`) so the supervisor knows what a task needs;
- new: `closure` on `done | dropped | blocked`: `evidence` (gate or review id), `blocked_on`
  (`owner:<question>` or `external:<thing>`), or `handed_off_to` (task id). `check` rejects a
  closed task without one (openrig's rule: work ends by passing the ball);
- new: `gate` on a task needing the owner: `class: taste | challenge | consent`, see section 8.

Commands: `check`, `status`, `ready`, `layers`, `context <id>`, `verify <id>`, `fresh <id>`,
`close <id>`. `verify` binds its result to a hash of the commands and of the working tree; a
gate on stale code does not count.

## 6. Autonomous windows: `harnessd`

### Registry

```yaml
# ~/.harness/projects.yaml
defaults:
  free_cpus: 4                 # always left to the owner
  max_sessions: 2              # orchestrators running at once, all projects
projects:
  project-a:
    path: ~/Documents/P_R_O_J_E_C_T_S/project-a
    priority: 1
    sandbox: true              # bwrap wall for unattended sessions (13, D-016); default off
    windows:
      - days: mon-fri
        from: "20:00"
        to: "07:00"
      - days: sat
        from: "09:00"
        to: "18:00"
    objective: feedback              # optional: which objective to work on
    limits:
      tasks_per_window: 6           # pause regularly for owner review
      resumes_per_window: 3
      turns_per_session: 200
  project-b:
    path: ~/Documents/P_R_O_J_E_C_T_S/project-b
    priority: 2
    windows: [{days: daily, from: "01:00", to: "06:00"}]
```

### Tick (every minute)

For each project, in priority order:

1. **Window closed** and a session is running: write `run/<p>/wind-down`; a hook tells the
   session to finish the current task, write its handoff and stop (section 7). After a grace
   period (15 min), `claude stop`.
2. **Window open, no session**: start one only if there is evidence of work
   (`harness task ready` is not empty for the configured objective and not everything that is
   ready waits on the owner) and the global session cap allows it. Command, inside the project
   sandbox (section 13):
   `claude -p --output-format stream-json --permission-mode auto "/objective --auto <objective>"`
   from the project checkout, on the day branch (section 9), with the flags and settings of
   section 13.2. The transcript stays in a per-session Claude Code config directory under the
   project's `.harness/` (section 13.5, D-008); Harness prints the command that resumes it.
   (`claude --bg` is not used for autonomous runs because its sessions are hosted outside the
   sandbox; to verify in M4.)
   The supervisor only works on the objective the owner wrote in the registry; it never picks,
   creates or reorders objectives (section 8).
3. **Session stopped**: read why (`claude agents --json`, last transcript lines, graph state).
   - objective reached, task budget reached, or every ready task blocked on the owner: stay
     stopped until the next window or until the owner answers;
   - usage limit hit: back off until the reset time;
   - otherwise (crash, unexpected stop): start a **fresh** session with the reconcile prompt
     ("read state.md and the graph; check `git status` and `in_progress` tasks against what was
     really produced; then continue"). Resume with `--resume` only if the last task is
     mid-flight and the session is short. Count against `resumes_per_window`; a crash loop
     (3 stops within 10 minutes) parks the project and records it in `status`.
4. **Batch done** (orchestrator closed a batch and stopped): start a fresh session for the next
   batch rather than continuing a long one.

The supervisor writes one log note per window into the vault (`harness/runs/<date>-<p>.md`):
sessions started, outcomes, tasks closed, commits, cost.

### Why not cron nudges or `/loop`

A fixed-cadence prompt in a living session grows its context forever and teaches the agent to
answer the reminder. The supervisor only acts on evidence (ready tasks, a stopped session, a
closing window) and always prefers a fresh session.

## 7. Hooks installed in each project

| Hook | Behaviour |
| --- | --- |
| `SessionStart` | inject a short digest: window end time, leases held, pending owner answers, last handoff of the active objective; (implemented) after `/clear` or at startup, `.harness/next.md`; after a compaction, a request to wrap up |
| `Stop` | (implemented, `harness hook stop`) once a session stopped for its length has written `.harness/next.md`: tell the owner to `/clear` and `/objective`, or inside `session.run_window` hand the objective over to `harness run --until <end> --detach`. It never pushes a session to continue: a fresh session does better than a long one (section 7.1). Completion of an objective is accepted only after the `judge` role (fresh context) confirms its `success` criteria |
| `PostToolUse` | if `wind-down` exists: add context "window closing: finish or hand off the current task, then stop" |
| `PostToolUse` (length) | (implemented) context size read from the transcript; past `session.soft_tokens`, at `harness task close`: start no new task; past `session.hard_tokens`: hand off now; then write `.harness/next.md` and stop |
| `PreCompact` | write a restore packet (active task, handoff with provenance markers) to `.harness/restore.md` |
| `PreToolUse` (Bash) | deny `git push`, `git merge` into `main`, `git reset --hard`, `git checkout -- …`, `git stash`, `rm -rf` outside `out/`; heavy-compute commands from `project.yaml` that do not go through `harness lease` get a denial that says how to rerun them |

### 7.1 Session length (implemented)

The owner often starts `claude` and lets the orchestrator drive `harness` itself; such a
session used to run on until auto-compaction (about 967k tokens on 1M-context models). The
state of the art agrees that a long context anchors the agent on its own history and that
compaction does not fix it; that the trigger must be a fixed rule in code (models cannot
measure their own context; plateau triggers often never fire); and that the state must live in
files so the context is disposable. Hence:

- `session.soft_tokens` (120k) and `session.hard_tokens` (200k) in `.harness/project.yaml`,
  measured by the `PostToolUse` hook from the transcript (input + cache tokens of the last
  main-thread call; the transcript lags by one model call, which does not matter at these
  sizes). Soft speaks only after `harness task close`, so a session stops between tasks;
- the session writes `.harness/next.md` (front matter `objective`, `status`; summary; next
  prompt, or with `status: reached` a proposed next objective for the owner) and stops; the
  `Stop` hook blocks once if a hard-limit session tries to stop without it;
- a session cannot `/clear` itself: interactively the owner types `/clear` then `/objective`,
  and `SessionStart` injects `next.md`; inside `session.run_window` (`"20:00-07:00"`) the `Stop`
  hook starts `harness run --until <end> --detach` instead (not when `status` is `reached` or
  `blocked`, nor when a run is already going); runner sessions carry `HARNESS_RUN=1` and are
  left to the runner;
- safety net: `CLAUDE_CODE_AUTO_COMPACT_WINDOW=300000` in the project's settings;
- `harness init` / `upgrade` merge the hooks, env keys and permission rules into an existing
  `.claude/settings.json` without touching what the project set.

## 8. Owner gates

Every task closure is classified (openrig closeouts, gstack decision classes):

| Class | Who decides | Effect in `--auto` |
| --- | --- | --- |
| mechanical | agent | done silently, visible in the commit |
| taste | agent, then shown | decided with the recommended option, listed in the review digest |
| challenge | owner | the agent writes `pending/<id>.md` (context, options, recommendation), marks the task `blocked: owner:<id>` and moves on to independent tasks |
| consent | owner | licence, priority, visible default, large compute spend, data: same as challenge |

The owner answers with `harness answer <id> <option> [note]` or by editing the pending file; the
answer becomes a decision note (`D-NNN`, `source: owner`) and unblocks the task.

What stays with the owner, always: choosing, creating, reordering or closing an **objective**;
access to a path outside the project; licences; priorities; visible defaults; large compute.
Within the objective the owner configured, the orchestrator plans tasks, retries and replans
once per task (origin project protocol); a new task that falls outside the objective's goal is a
`challenge`, not something it adds by itself.

## 9. Git: branch per window, commit per task

- At window start the supervisor checks out `harness/<project>/<YYYY-MM-DD>` from `main`
  (or continues today's branch: one branch per day, even with several windows that day). The working tree must be clean; otherwise the window does not
  start and `status` says why.
- When a task reaches `done` (gate passed on the current tree, review accepted if required),
  the orchestrator commits exactly the task's `files` plus `graph.yaml` and memory notes:
  `"<task-id>: <title>"`, body with the gate id, review verdict and memory ids. One task, one
  commit, so `git bisect` and per-task revert work.
- Never `push`, never merge into `main`.
- `harness review [project]` builds the digest of a window branch: per commit, the task goal,
  diffstat, gate result, review verdict, taste decisions, **gate edits** (tests weakened,
  skipped or deleted, tolerances loosened: listed by name, gstack's gate integrity), and pending
  owner gates. The owner then merges the branch, cherry-picks tasks, or drops commits.

Checkout mode (`checkout:` in the registry): `in-place` (default; the owner must not edit the
checkout during a window, the supervisor holds a lock) or `worktree`
(`~/.harness/worktrees/<p>`, untracked heavy paths such as `data/` symlinked from the main
checkout). The origin project avoided worktrees because moving uncommitted changes back was costly; with
commits per task that cost is gone.

## 10. Memory and the Obsidian vault

### One note per item

Decisions and pitfalls stay the two core types (the most useful ones in the origin project), next to
experiments and lessons. Each item is its own note with a unique id, so `[[D-012]]` links,
tags and the Obsidian graph work (openrig's addressable-markdown idea, with wikilinks).
Existing projects of the owner are not touched; their migration, if any, is M6
and the owner's decision.

What deserves a note (keep it short, not a bible):

- **decision**: medium or larger choices a future agent could undo by mistake without knowing
  them (an approach chosen over another, an owner rule, a contract). Not: naming, small
  refactors, anything the code or `git log` already makes obvious;
- **pitfall**: a bug whose cause was not obvious, or a trap that can come back: symptom, cause,
  fix, module tag;
- **experiment**: hypothesis, setup, numbers, conclusion, negative results included;
- **lesson**: written by the retro only (section 11).

Layout:

```
docs/memory/
├── state.md                  always read first, at most 80 lines
├── README.md                 routing rule and schema (managed)
├── ontology.md               allowed tag namespaces and their meaning
├── decisions/D-031-english-switch.md
├── pitfalls/P-025-free-cores.md
├── experiments/EXP-004-ink-texture-model.md
├── lessons/L-003-fresh-agent-for-fixes.md
└── handoffs/<task-id>.md
```

### Frontmatter

```yaml
---
id: D-031
type: decision            # decision | pitfall | experiment | lesson | handoff
title: Progressive switch to English
date: 2026-10-14
stage: established        # wip | provisional | established | canonical | superseded | retired
source: owner             # owner | observed | experiment | inferred | cross-project
confidence: high          # low | medium | high
tags: [area/docs, topic/language]
warrant: "Owner request 2026-10-14; external readers of the dataset are English-speaking."
supersedes: []
superseded_by:
applies_when: "writing or touching any file"
---
Body: context, decision, consequences. Links: [[P-025-free-cores]], [[EXP-004-ink-texture-model]].
```

Rules, all checked by `harness mem lint`:

- `id` unique and never reused; the filename starts with it.
- `stage: superseded` requires `superseded_by`; `established` and above require a `warrant`
  (openrig: "canon without warrants is cargo cult with good formatting").
- Every tag belongs to a namespace declared in `ontology.md` (`area/`, `topic/`, `module/`,
  `tool/`, `risk/`). An unknown tag is a warning with the closest existing tag; adding a
  namespace is a decision of its own. The ontology grows deliberately, not by drift.
- Links `[[...]]` must resolve. Pitfalls name the module they bite (`module/` tag) so
  `context <id>` can pick them for a task touching that module.
- Volatile values are not stored: write the command that derives them (openrig volatility test).

### Agents read digests, not the vault

`harness mem digest --tags module/render --stage provisional+` prints the one-line
`title` + `applies_when` + id of matching notes; `context <id>` includes the digest of the task's
tags and the full text only of the ids the task lists. An agent never browses the vault.

### Handoffs with provenance

Each remaining item in a handoff ends with how it is known (gstack):
`(ran: <command>)`, `(read: <path>)`, `(checked: <state>)`, `(assumed)`. On resume, `assumed`
items are verified read-only before anything is built on them.

### Global vault

```
~/.harness/vault/             open this folder in Obsidian
├── projects/project-a -> <project-a>/docs/memory
├── projects/project-b -> …
├── meta/lessons/             lessons about the harness itself (section 11)
├── meta/ontology.md          tag namespaces shared by all projects
└── harness/                  generated: status.md, runs/<date>-<project>.md
```

The graph view then shows each project's knowledge and the meta layer connecting them; the
`stage` property can drive colour groups so maturing knowledge is visible.

## 11. Meta-learning: the retro

At the end of each window (or every N tasks) the supervisor runs a short fresh session with the
`retro` role. Evidence is files, the prompt is a pointer (harness2): the window log, attempts and
reviews of the tasks closed, gate failures, and the cost table (`harness cost`, from the origin project's
`agent_cost.py`).

Output, at most one of each, `NO_ENTRY` allowed:

- **one project lesson** → `docs/memory/lessons/L-NNN.md`, `stage: wip`, with
  cue (when it applies), lesson, evidence (task ids, numbers), confidence;
- **one harness lesson** (about prompts, roles, budgets, hooks; true outside this project) →
  `vault/meta/lessons/`, `stage: wip`.

Maturation:

- a lesson confirmed by later evidence moves up a stage (the retro cites the new evidence);
  contradicted, it goes to `superseded` or `retired` loudly;
- a harness lesson that reaches `established` in at least two projects is proposed for
  **graduation**: a patch to `templates/` that the owner accepts or rejects in `harness review`;
  `harness upgrade` then carries it into every project's managed blocks.

This is the loop that improves the harness from project to project, with the owner as the
only gate into the templates.

## 12. Resources: GPU permission, CPU quota, leases

Three layers, from coarse to fine.

**1. Per-project permission and quota (registry, written by the owner).**

```yaml
defaults:
  free_cpus: 4          # never granted to any agent, whatever the projects running
projects:
  project-a: {gpu: false, cpus: 12}
  project-b: {gpu: true,  cpus: 12, gpu_mem_gb: 24}
```

- `gpu: false`: the GPU device files are not even mounted in the project's sandbox
  (section 13), so a GPU job is impossible, not just discouraged.
- `cpus`: hard cap for the whole session and everything it starts (cgroup quota via
  `systemd-run --user --scope -p CPUQuota=…`, verified on this machine; section 13.4), on top
  of the leases below.

**2. Global pool.** Usable cores = `nproc - free_cpus` (32 - 4 = 28 here). The sum of granted
CPU leases over all projects never exceeds it, so at least 4 cores always stay free for the
owner, even with several projects running.

**3. Leases for heavy commands.** `harness lease [--gpu] [--cpus N] [--wait|--no-wait] -- <cmd>`
replaces `tools/limited`:

- leases are files under `~/.harness/leases/` held with `flock` for the command's lifetime
  (released automatically when the process dies, even on a crash);
- CPU: the granted cores are pinned with `taskset` and thread variables (`OMP_NUM_THREADS`…)
  capped; a request above the project quota or the free pool waits or is refused;
- GPU: exclusive by default (one job on the card at a time); `gpu_mem_gb` allows sharing when
  jobs are known to be small. Before granting, the real usage from `nvidia-smi` is checked, so a
  job started outside Harness (by the owner, or by agents of a project not yet managed by
  Harness) counts as occupying the card;
- `harness status` lists who holds what, in every project.

Example: project-a (`gpu: false`) and project-b (`gpu: true`) run in the same window.
project-b's training takes the GPU lease and 8 cores; project-a's generation takes 12 cores;
a second project-b GPU job waits for the first to end. In `--auto` mode an agent that cannot
get a lease does another ready task without heavy compute instead of waiting (origin project: one heavy
compute at a time).

Long jobs (trainings) run detached under a lease; a watcher reads their metrics and wakes the
orchestrator only on divergence, stagnation, crash or end (origin project).

## 13. Safety: sandbox, grants, installs

Many projects under `~/Documents/P_R_O_J_E_C_T_S/` are private, so an autonomous session must
not see them. Permission rules inside Claude Code are not enough (a Bash command can read any
file the user can), so the wall is at the OS level.

This section is the **sandbox v1 spec**, as decided by the owner on 2026-11-04 (notes D-001 to
D-015) on the basis of [`docs/research/sandbox.md`](research/sandbox.md) (cited below as
"research 2.2" and so on). It is implemented in `harness/sandbox.py` and used by
`harness/runner.py` (`docs/technical.md` 9.3), except the live check (13.6) and the grants
(13.8).

**Opt-in per project (D-015), switched in the owner's registry (D-016).** The wall is used
only when the project's entry in `~/.harness/projects.yaml` has `sandbox: true`, set by the
owner with `harness sandbox <project> on|off` (by registry name or path; with no state it shows
the switch). The command refuses to run when `HARNESS_RUN` is set (any session `harness run`
starts) and then writes nothing; the registry is never bound in a wall either. One root has
one entry: registering a root already registered under another name is refused, and with
several entries left from before (an older registry) the switch is on if any of them is on and
`harness sandbox` refuses, naming them all, until the owner keeps one. A registry that cannot
be parsed is a one-line error: `harness run` stops before any session, and graph reads take
the walled path (no symlink followed), which reads a regular graph file of any project. The switch is
never read from a project file, which a session can edit or commit: a `sandbox` key left in
`.harness/project.yaml` is ignored with a one-line warning. By default (no entry, no flag, or
`off`) `harness run` behaves as before the sandbox: `claude -p` is a plain child process with
the owner's environment plus `HARNESS_RUN=1` and the owner's usual login; no token is needed.
Everything below describes a project with the switch on.

**Why a whole-session wall, and not Claude Code's native sandbox.** The native sandbox covers
Bash commands only; the file tools, hooks and local (stdio) MCP servers stay outside it
(research 1.1, 4). On this machine it does not even start where it matters: its seccomp helper
fails, and nested inside a bwrap wall it cannot create its namespaces, because the stacked
AppArmor profile `unpriv_bwrap` denies the capabilities it needs (research 1.6, 2.5; pitfall
P-002). The owner keeps that AppArmor profile as it is, and Harness relies neither on the
native sandbox nor on `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` inside the wall (D-004). The barrier is
therefore one `bwrap` around the whole `claude -p` process tree; Claude Code's own permission
settings are a second layer inside it (research 4).

### 13.1 The wall

The supervisor starts every autonomous session as

```
systemd-run --user --scope --quiet -p CPUQuota=<n*100>% -- \
  bwrap --die-with-parent --unshare-all --share-net --new-session <binds below> \
    --clearenv --setenv <whitelist> --args <fd> --chdir <project> \
    taskset -c <lease> <claude> -p <flags below>
```

Harness refuses to start a sandboxed session when `bwrap`, `taskset` or `systemd-run` is
missing (it fails closed, never falls back to an unwalled session).

`$HOME` is an empty tmpfs; only what the table lists is bound into it (research 2.1,
2.2). bwrap applies mounts in argument order, so every bind comes after the tmpfs it sits in
(research 2.1).

| Path | Access | Why, source |
| --- | --- | --- |
| `/usr` (+ `/bin`, `/lib`, `/lib64`, `/sbin` symlinks), `/etc` | ro | system, research 2.1 |
| `/proc`, `/dev` | fresh (`--proc`, `--dev`) | GPU device files only for a project with `gpu: true` (section 12) |
| `/tmp`, `/run` | fresh tmpfs | `/run/user/<uid>` (session D-Bus, X cookie) is never bound, `XAUTHORITY` never passed (research 2.1) |
| `/run/systemd/resolve` | ro | DNS: `/etc/resolv.conf` points there; without it DNS fails (research 2.1) |
| `~/.local/share/claude/versions/<v>` + a `~/.local/bin/claude` symlink | ro | the Claude Code binary; the rest of `~/.local` stays hidden (research 2.2) |
| per-session `CLAUDE_CONFIG_DIR`, `<project>/.harness/sessions/<stamp>-<label>/` | rw, new for each session; `settings.json` copied from, then ro-bound over by, a supervisor-owned template (`~/.harness/wall/settings.json`, written by Harness at each launch); `CLAUDE.md`, `agents/`, `skills/`, `commands/`, `hooks/`, `output-styles/` masked by ro placeholders | `.claude.json`, backups, the session's own transcript (research 2.2; D-008). Earlier sessions' directories are masked: `--tmpfs .harness/sessions`, then only the current one bound back (D-013) |
| the project checkout, at its real absolute path | rw, with the ro overlays and placeholders of 13.3 | the work; same path so that a resume finds the transcript (research 2.3) |
| `~/miniconda3` (base) | ro, with `--tmpfs ~/miniconda3/envs` on top, remounted ro after the env binds below | conda and python; other projects' envs stay hidden, no new env can be created there (research 2.2, threat table) |
| `~/miniconda3/envs/harness-stable` | ro | `harness hook ...` runs inside the session (research 2.2); `~/.local/bin/harness` is recreated as a symlink to it |
| the project's own envs: `<project>/.harness/envs/` only (inside the project bind; `CONDA_ENVS_DIRS` points there, so `conda create -n` lands there too). No env under `~/miniconda3/envs/` is writable: matching them by name prefix would give project `harness` the env `harness-video`, project `ped` every `ped-*` | rw | installs happen only there |
| envs named in the project's `path_prepend` (e.g. a dev env's `bin/`) | ro | gates and tools run; nothing is installed there |
| `~/miniconda3/pkgs` | ro, shared | package cache (D-006, EXP-001) |
| `~/.condarc`, `~/.conda/tos` | ro | channels; the ToS acceptance, without which any install querying `defaults` fails. The rest of `~/.conda` (`environments.txt` lists every project's envs, `aau_token`) stays hidden (EXP-001) |
| `<project>/.harness/cache/conda-pkgs`, listed **first** in `CONDA_PKGS_DIRS`, and `<project>/.harness/cache/pip` (`PIP_CACHE_DIR`) | rw, kept between sessions | new conda downloads and the pip cache land there, never in the shared cache (D-006, D-014, EXP-001). Repodata is not shared: about 1.1 GB per project at its first conda install |
| paths granted to the project (below) | as granted | grants |
| everything else under `/home`: other projects, `~/Documents`, `~/.ssh`, the rest of `~/.local`, **all of `~/.claude` and `~/.claude.json`**, the owner's `.credentials.json`, `~/.harness/` | **not visible** | research 2.2; P-003 |

Never bind all of `~/.claude`, nor even this project's real `~/.claude/projects/<encoded>/`:
it holds the plaintext transcripts of every project, and its auto memory is loaded into the
owner's next interactive session, which runs outside the wall (research 2.2; P-003).
`~/.harness/` is not needed inside: the hooks read nothing there, and `quota.json` is
written and read by the runner outside the wall (research 2.2). If a later hook needs one
file, that file alone is bound, never the directory.

Inside the wall there is no `sudo` (`no_new_privs`), `~/.local` is not visible and the base
env is read-only, so `pip install --user`, the conda base env, other envs and system packages
cannot be modified: installing packages is possible only in the project's own envs (research 3,
"install system-wide"). The wall covers everything that runs on this machine (file tools,
hooks, stdio MCP servers); it does not cover what runs off-machine (13.2) (research 2.1).

**Environment (D-012).** bwrap keeps the supervisor's environment unless `--clearenv` is given,
so any secret in it (API keys, tokens) would reach every command in the wall. The wall starts
from `--clearenv` (placed before every `--setenv`, since bwrap applies them in order) and keeps
only `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LANGUAGE`, `LC_*`, `TERM` and `TZ` from the
supervisor; `SSH_AUTH_SOCK`, `XAUTHORITY`, `DBUS_SESSION_BUS_ADDRESS` and every other variable
stay out. The wall sets:

- `HARNESS_RUN=1`: the stop hook's hand-over is skipped only when it is set, otherwise a hook
  inside the wall starts a new `harness run` inside the wall. With `--unshare-all` the wall has
  its own PID namespace, so the hook's `runner.pid` liveness check means nothing inside;
  `HARNESS_RUN` is the signal to use (research 2.2; P-003);
- `CLAUDE_CONFIG_DIR=<per-session dir>` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (D-008);
- `CLAUDE_CODE_OAUTH_TOKEN=<dedicated token>` (13.2; D-002);
- `ENABLE_CLAUDEAI_MCP_SERVERS=false` (D-002);
- `OMP_NUM_THREADS=<n>` and the other thread-pool variables (13.4);
- `PIP_CACHE_DIR`, `CONDA_PKGS_DIRS`, `CONDA_ENVS_DIRS` (table above);
- **not** `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`: on Linux it forces every command into the native
  sandbox, which cannot start inside the wall here; whether Bash then runs unsandboxed, is
  refused, or Claude Code exits at startup is not documented (research 2.6; D-004, P-004).

### 13.2 Credential, settings and off-machine channels

**Credential (D-002).** Unattended sessions use a dedicated one-year token from
`claude setup-token`, passed in `CLAUDE_CODE_OAUTH_TOKEN`; the owner's `.credentials.json` is
never bound nor copied. The setup-token "can only make model requests": it cannot fetch
claude.ai connectors nor start Remote Control (research 2.6, [authentication]). The token is
stored in `~/.harness/secrets/claude-oauth-token` (mode 600; `~/.harness/` is never bound) and
read by the supervisor at launch (D-011); when it is missing or empty, `harness run` stops
before any session with a one-line error. It enters the wall as
`--setenv CLAUDE_CODE_OAUTH_TOKEN` read by bwrap from a pipe (`--args <fd>`), so it appears on
no command line (`/proc/<pid>/cmdline` of `systemd-run` or `bwrap` is readable by every local
user). **The session can read it**: every Bash command and hook inherits the environment, and
`/proc/<claude pid>/environ` is readable in the wall's single PID namespace even if the
variable is removed from a child (research 2.6, run here; P-004). The owner accepts this
(D-002): a leak is worth model requests on the subscription for up to a year, not the claude.ai
account.

**Settings passed per launch (D-003).** No root-owned `/etc/claude-code/managed-settings.json`:
it would also change the owner's interactive sessions. Harness passes, at every unattended
launch:

```
claude -p --permission-mode auto --strict-mcp-config \
  --settings '{"permissions":{"blockReadsOutsideWorkingDirectories":true,"blockWritesOutsideWorkingDirectories":true},"disableClaudeAiConnectors":true,"autoMemoryEnabled":false}' \
  "/objective --auto <objective>"
```

- `--strict-mcp-config` with no `--mcp-config` (or a supervisor-owned one listing no remote
  server): project `.mcp.json` and config-directory servers are ignored, and no remote
  (HTTP/SSE) server is reached; "servers you pass explicitly with `--mcp-config` are
  unaffected" (research 2.6, 4; [cli-reference], [settings-reference]);
- `disableClaudeAiConnectors: true` (honoured as `true` from any scope) plus
  `ENABLE_CLAUDEAI_MCP_SERVERS=false` close the claude.ai connector channel, which runs
  off-machine where the wall cannot see it (research 2.6; D-002). The setup-token cannot fetch
  connectors anyway; both locks stay on in case the credential changes;
- the `block*OutsideWorkingDirectories` locks are defence in depth against a wall
  misconfiguration (research 4).

**Permission mode (D-010).** Unattended sessions keep `--permission-mode auto`, today's
`harness run` default; `dontAsk` is not added to `runner.PERMISSION_MODES`. To revisit after the
first sandboxed runs. Never `bypassPermissions` (harness2 and qm do; harness2 documents a
rollout that fetched its own grading rubric). The PreToolUse guard (section 7) stays, for git
and destructive commands, failing closed when it cannot parse its input.

### 13.3 Protected paths: overlays and placeholders (D-009)

Inside the rw project, the wall makes read-only the same set Claude Code itself protects,
relative to the project root (research 2.1): `.claude/` (whole directory), `.mcp.json`, shell
startup files (`.bashrc`, `.zshrc`, `.profile`, ...), `.gitconfig`, `.vscode/`, `.idea/`,
`.git/hooks`, `.git/config`, and top-level `HEAD`, `objects`, `refs`, `config`, `hooks`.
`CLAUDE.md` and `AGENTS.md` stay writable: they are part of the work and reviewed at task close.
When `.git` is a directory, `.git/hooks`, `.git/config` and `.git/commondir` are covered (a
`commondir` file would point git at another repository's config; when missing it is masked by
a placeholder holding `.`, the git dir itself, so git keeps working); when there is no `.git`
at all, `.git` itself is masked (an empty ro directory), so the session cannot create a
repository whose hooks would run at the owner's next `git`. A gitfile `.git` (worktree,
submodule) is ro, its git dir outside is not bound (git does not work inside); a symlinked
`.git` fails closed. The sidecar repository `.harness/git` (harness/visibility.py), on which
the host runs git too, gets the same treatment. `.harness/runs` (the supervisor writes the
transcripts and the run log there during the session) and `.harness/project.yaml` (it decides
the wall: `sandbox`, `path_prepend`) are ro inside.

**Every directory that holds a mask or supervisor-written state is a mount point** (P-005): a
mask on a child does not pin its parent, which the session could rename away and replace (a
fresh `.git` with `core.fsmonitor = <cmd>`, run by the host's next `git status`). Only mount
points resist a rename (`EBUSY`), so after the project bind the wall self-binds (`--bind p p`)
`.harness`, `.harness/cache`, `.harness/envs`, `.git` and `.harness/git` (when they are
directories), before the masks inside them; `.harness/sessions` is a tmpfs and the config dir
a bind; every other mask is a mount point itself.

**The supervisor never follows a symlink in the project.** Every directory it creates or
writes for the wall (`.harness`, `sessions/`, the config dir, `cache/{pip,conda-pkgs}`,
`envs/`, `runs/`) is reached from the project root one component at a time with `O_NOFOLLOW`;
files (`.gitignore`s, `settings.json`, placeholders, records, `wall.lock`) are created with
`O_EXCL|O_NOFOLLOW` in such a directory, and placeholders are removed the same way; a
protected path that is a symlink out of the project fails closed (a bind would show its target
inside). Anything else — a symlink or a non-directory where Harness expects its own — stops the
session before any write, with one line (`sandbox.WallError`); the runner checks this before
its first write under `.harness` (`runs/log.md`). The supervisor's own git commands get
`core.fsmonitor=false` and `diff.ignoreSubmodules=all` (through `GIT_CONFIG_COUNT`, inherited
by any git it starts): a session can commit a nested repository (a gitlink) whose own config
`git status` would otherwise run on the host.

- an existing path: `--ro-bind <path> <path>`;
- a missing file: `--ro-bind /dev/null <path>`; a missing directory:
  `--tmpfs <path> --remount-ro <path>`. **Never `--ro-bind-try`**: it skips a missing source
  silently, and the session can then create the file on the host (research 2.1, run here;
  P-003). bwrap cannot ro-bind a missing source otherwise.

The masks need empty placeholders (an empty `.mcp.json`, an empty `.idea/`, ...) in the
checkout as mount points, visible in `git status` during the session; the session cannot remove
or rename them (`EBUSY`). Harness creates them itself before bwrap starts and records each one
with its identity (device, inode, ctime) in `.harness/sessions/<id>.wall.json`, with the pid of
the owning runner (hidden from the session by the tmpfs of D-013). After the session, **also
after a crash**, Harness removes each placeholder that is still that very inode, unchanged, and
checks that none remains (D-009): a path the owner recreated later (another inode) is never
removed; one written to meanwhile is kept and logged.

Removing a placeholder on the host while a wall uses it as a mount point detaches that wall's
mask (the protected path becomes writable, checked by probe). So placeholders are removed only
when **no walled session of the project is live**: each walled session holds a shared `flock`
on `.harness/sessions/wall.lock` from before it looks at the checkout until its end, and its
record holds its own lock (released first at the end, so that whoever takes the exclusive
lock last cleans every record); removal takes the exclusive lock without waiting. A session that
ends while another wall of the project is live (`harness plan` beside `harness run`, two
foreground runs) leaves its record; the last session to end, or the sweep at the next session,
removes them all, and a sweep skips every record whose lock is held. A second wall that starts
while a first one is live ro-binds the first one's placeholders as existing paths. The runner
removes them in a `finally`: on `harness stop` a `SIGTERM` handler exits through it, and a
second `SIGTERM` during the cleanup is held until it ends, then delivered. These handlers exist
only for walled sessions; with the switch off the session is started exactly as before
(D-015). How Claude Code parses an empty `.mcp.json` is part of the live check (13.6).

### 13.4 CPU (D-007)

`systemd-run --user --scope -p CPUQuota=<n*100>%` is the enforced cap: it bounds the total CPU
time of everything in the session, the agents' own commands included. `n` is the project's
`cpus` in the owner's registry (section 12), capped at `nproc - free_cpus`, where `free_cpus`
is the larger of the registry's default and the project's own (a session can edit
`project.yaml`, not the registry); the lease is the first `n` CPUs the runner itself may run
on (`os.sched_getaffinity`), so `taskset` never fails for a runner pinned elsewhere. With
several projects running at once the sum is not yet coordinated (leases, M2).
`taskset -c <lease>` and `OMP_NUM_THREADS=<n>` (and similar) only make `nproc` and thread pools
match the quota; a process can widen its own affinity again, the quota still
holds (research 2.4, run here). No reserved cores: `AllowedCPUs=` is recorded and silently
ignored here, because the user manager is not delegated `cpuset`, and the owner does not add
the root drop-in that would delegate it (research 2.4; P-001). "At least 4 free cores"
therefore means 4 cores' worth of time on average, not 4 specific cores never touched.

### 13.5 Transcripts and memory (D-008)

Each unattended session gets its own `CLAUDE_CONFIG_DIR` under the project's
`.harness/sessions/` (the directory ignores itself in git),
never the real `~/.claude/projects/<encoded>/`, with auto memory off
(`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, and `autoMemoryEnabled: false` in `--settings`). The
session's transcript stays there; it is not copied into `~/.claude/projects/`, so an
unattended session writes nothing the owner's next interactive session loads. Harness logs,
for each session, the command that resumes it from that directory:
`cd <project> && CLAUDE_CONFIG_DIR=<dir> CLAUDE_CODE_OAUTH_TOKEN="$(cat ~/.harness/secrets/claude-oauth-token)" claude --resume <session id>`. Plain `claude --resume` from the owner's usual
config is expected not to see these sessions, since they live in another config directory
(inferred, to confirm in the live check). This departs from the research, which proposed copying
the transcript out after exit: D-008 keeps it under `.harness/`. Whether the resume works outside the wall is not verified
(research 2.3): it is part of the live check (13.6).

The per-session config directory is writable by the session: Bash inside the wall can write
its `settings.json` or `.claude.json` and, by live reload, widen the same session (allow
rules, hooks, MCP servers). Hence the ro binds of its settings files from a template the
session cannot reach, the `--settings` locks, and a fresh directory per session so nothing
carries over (research 2.2).

### 13.6 One live check (D-005)

The owner allows one minimal `claude -p` session inside the wall, spent by the implementation
task to verify what the research could not: the behaviour of the setup-token inside the wall
(OAuth), the resume of a session from its per-session config directory, how an empty
`.mcp.json` placeholder is handled, the `dangerouslyDisableSandbox` retry under `-p`, and the
outcome of `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` inside the wall (research 5, question 5).

### 13.7 Accepted risks, later steps, open points

**Accepted by the owner (v1):**

- **Open network** (`--share-net`, D-001): a session can send out anything the wall shows it
  (this project, its token) and reach host-local services: loopback listeners
  (`127.0.0.1:631`, `:6463`, `:9277` here) and abstract Unix sockets (the X11 one) connect from
  inside (research 2.1, run here). The X cookie and session D-Bus stay hidden (`--tmpfs /run`).
- **Readable token** (D-002, P-004): the session can read and, with the open network, send
  its own token (13.2).
- No reserved cores: only the total CPU time is enforced (D-007).
- Placeholders show in the checkout during a session (D-009).

**Consequences of the design, noted by the research, not decided by the owner:**

- The shared conda cache, bound read-only (D-006), is readable from every wall (research 5,
  question 6).
- `taskset` pinning is advisory: a session can widen it; only `CPUQuota` is enforced
  (research 2.4).
- Project files (`CLAUDE.md`, `AGENTS.md`, docs, code) are writable by design and can carry
  text into later sessions; they are reviewed at task close (research 3, "persist / inject").
- The per-session configuration directory is writable by the session (research 2.2).
- `.harness/project.yaml` is ro inside the wall, but a session can still commit a change to
  it (a `path_prepend` env) on a branch: a later host checkout of that branch (the owner's
  merge, or `ensure_branch` switching to an existing work branch) brings it back. The change
  shows in the diff reviewed at task close; nothing enforces it otherwise. The sandbox switch
  itself is out of reach: it is read from the owner's registry only (D-016).
- The `HARNESS_RUN` check of `harness sandbox` is a convenience, not a boundary: the real
  boundary is that a walled session cannot reach `~/.harness` at all, while a session of an
  unwalled project has the owner's rights and could edit the registry directly (D-015).
- a session can commit a nested repository (a gitlink) carrying its own config: the
  supervisor's git ignores submodules (13.3), but **the owner's own** `git status` or
  `git diff` in that checkout runs the nested repository's `core.fsmonitor` (checked by probe).
  Setting `diff.ignoreSubmodules = all` (and reviewing gitlinks before a merge) in the owner's
  git config would close it: an owner decision, not taken here.
- the host-side `harness objective new` (harness/planner.py) writes and reads
  `.harness/proposals/<id>.*` by path: a session can plant a symlink there that a later
  planning run follows. Not covered by this wall (another module).

**Later, not in v1:**

- a domain allowlist: `--unshare-net` plus a filtering proxy reachable from inside (a Unix
  socket bound into the wall), `srt` or Harness's own, allowing `api.anthropic.com`,
  `claude.ai`, `platform.claude.com`, PyPI and conda. A new tool dependency, so a new owner
  decision; not built or tested (research 4, point 3; D-001);
- keeping the credential out of the session's reach (a credential-holding proxy outside the
  wall): not researched (research 2.6).

**Open points (not decided):**

- how to revoke the setup-token: not documented on the pages read (research 2.6; D-002);
- the results of the live check (13.6), including whether Claude Code starts with this exact
  wall (no `/sys`, no `/var`, tmpfs home) and whether the resume command works outside it;
- `pip install --user` and `conda create -p ~/...` "succeed" into the tmpfs home and vanish at
  exit (no host write);
- the rest of the project's `.harness/` (gate records, `next.md`, proposals, `work/`) is
  writable by the session; `runs/` and `project.yaml` are ro, `sessions/` masked.

**Decided since (2026-11-04):** the environment (`--clearenv` plus a whitelist, D-012); the
token location (D-011); conda with several `pkgs_dirs` (verified, EXP-001); the pip cache
(per project, D-014); earlier sessions' directories masked (D-013); the wall opt-in per project
(D-015), its switch in the owner's registry (D-016).

### 13.8 Grants, written by the owner

Extra paths are listed in `~/.harness/grants.yaml`, a file outside every sandbox (agents can
neither read nor edit it; `~/.harness/` is not bound):

```yaml
project-a:
  - path: ~/Documents/datasets/some-dataset
    access: read
    granted: 2026-10-21
    note: "public CC BY images for a calibration task"
```

`harness grant <project> <path> --read|--write --note "…"` writes an entry; there is no command
an agent can call to grant itself access. An agent that needs a path writes a `consent` request
(section 8) with the path and the reason, and works on something else.

### 13.9 Inside the sandbox, as a second layer

- the permission mode, settings locks and PreToolUse guard of 13.2;
- text read from files, web pages or other agents is data, not instructions (harness2's
  "evidence is data" boundary), stated in every role prompt;
- each window has a turn budget per session and a task budget; usage-limit stops back off
  instead of retrying.

Interactive sessions the owner starts by hand are not sandboxed and are unchanged (the owner
watches them; no managed settings, D-003); `harness shell <project>` opens the same sandbox
for a manual check.

## 14. Repository layout

```
Harness/
├── harness/                  Python package
│   ├── cli.py                typer entry point: harness …
│   ├── registry.py           ~/.harness/projects.yaml, windows, sandbox switch
│   ├── tasks/                graph schema, check, ready, context, verify
│   ├── memory/               note schema, lint, digest, vault links
│   ├── leases.py
│   ├── supervisor/           harnessd tick, session control, retro launch
│   ├── hooks/                scripts called by Claude Code hooks
│   ├── review.py             window digest, gate-edit detection
│   └── scaffold.py           init, upgrade, managed blocks
├── templates/                project skeleton (AGENTS.md, agents, skills, memory, profiles)
├── systemd/                  harnessd.service, harnessd.timer
├── docs/design.md
└── tests/
```

Installed with `uv tool install -e .`; `harness install-daemon` writes the systemd user units.

## 15. Milestones

| # | Content | Done when | State (2026-11-03) |
| --- | --- | --- | --- |
| M1 | `harness task` (port of `tasks.py`, English, new fields), `harness mem` (schema, lint, digest), templates, `harness init` | `init` on an empty repo gives a project where `/objective` runs one task end to end, interactively | done |
| M2 | `harness lease`, `harness status`, `harness grant`, `harness shell` (sandbox) | two projects running heavy commands never overlap on the GPU; 4 cores stay free; inside the sandbox other projects and ungranted paths are invisible and the conda base env is read-only | not started |
| M3 | hooks, git branch + commit per task, `harness review` | an interactive objective produces one commit per task on a branch and a readable digest | hooks and per-task commits done; `harness review` to do |
| M4 | `harnessd`, registry, windows, resume, wind-down | a night window runs a few tasks unattended, survives a killed session, stops cleanly at the end | `harness run` (single project, no sandbox) done; `harnessd`, registry, windows to do |
| M5 | global vault, retro, lessons, `harness upgrade` | a lesson goes from `wip` to a template patch the owner can accept | `harness upgrade` done; global vault, retro, lessons to do |
| M6 | optional: migrate the owner's existing projects to Harness (owner's decision) | they run from Harness templates without losing their rules | not started |

## 16. Owner decisions (2026-10-21)

1. Agents work in the project's own checkout, where the owner cloned it (mostly under
   `~/Documents/P_R_O_J_E_C_T_S/`), inside a sandbox that hides everything else (section 13).
2. Memory: decisions (medium-size only) and pitfalls kept as core types, one note per item with
   unique ids, tags and links. The owner's existing projects are not migrated now.
3. One branch per day.
4. The supervisor never decides an objective or any important question: it asks the owner.
5. Filesystem access beyond the project only through a grant written by the owner; package
   installs only in the project's own envs.
6. Per-project GPU permission and CPU quota; at least 4 cores always free.
7. While Harness is built, other projects of the owner have live agents: Harness development
   never writes, runs or uses git there.

## 17. Open points to verify while building

- M2: `systemd-run --user --scope -p CPUQuota=` works for a user session on this machine:
  verified (`docs/research/sandbox.md` section 2.4); `AllowedCPUs=` does not (section 13.4).
- M4: the list of Claude Code state paths the sandbox needs is in section 13.1; whether a
  session started by `claude -p` inside `bwrap` can be resumed outside it, and the other open
  points of section 13.7, remain to verify.
- Where the owner's datasets live (the path to grant), asked when the first grant is needed.

## 18. Improvement levers (later)

Ideas noted while Harness was in use; none is scheduled yet.

### Binary files in task `context`

`context:` entries that are not note ids are read as UTF-8 text, so an image there crashes
`harness task context` (`UnicodeDecodeError`). Seen when the planner listed slide PNGs in
63 tasks of a video project. Lever:

- the brief lists a binary file by path only ("image: media/slide-01.png, open it with
  Read"), since agents can look at images;
- `harness task check` warns on a missing or binary context file, so the planner's proposal
  fails the checks instead of the run;
- a context file that does not exist yet is accepted when a dependency lists it in its
  `files`. Today `check` rejects a plan whose later tasks reference docs created by its
  pilot (seen: 120 "reference not found" errors for `motion/STYLE.md`);
- the graph format section of `orchestration.md` says what `context:` may hold.

### A less abstract live view

The narration shows tool calls, which is precise but hard to follow when several
subagents run. Lever:

- one small pane per running subagent (tmux), or one line per subagent without tmux. The
  stream-json events already carry `parent_tool_use_id`, which gives the grouping.
- each pane shows a plain-language summary ("rendering slide 12; checking the duration with
  ffprobe"), refreshed every minute or so by a small model (`claude -p --model haiku` or
  `sonnet`) over that subagent's last events.
- costs to weigh: each summary is a call on the same subscription quota. Summarize only
  when new events came, cap the rate, and fall back to the raw narration.

### Model choice per task

Most work does not need the strongest model. Levers, from cheapest to adopt:

1. `model:` per role in `.claude/agents/*.md`; some roles already use `sonnet`. Make it a
   per-project setting (`roles: {worker: haiku, ...}`) written by `harness upgrade`.
2. A `model` field on tasks: the planner picks it, the orchestrator passes it when it
   starts the subagent.
3. `harness run --model` for the orchestrator only, while subagents keep their role
   model. Check how `CLAUDE_CODE_SUBAGENT_MODEL` ranks against frontmatter before relying
   on it.
4. Third-party routers, e.g. the open-source Claude Code Router proxy, or hosted
   OpenAI-compatible routers that pick the provider per request. Not adopted:
   - they leave the Claude subscription for per-token billing;
   - they send the private repositories' code to more parties;
   - some route to modified models with safety behaviour removed ("abliterated"), which
     Harness must never use for unattended agents.

   Revisit only for a public project, with an explicit owner decision.
