---
name: objective
description: Orchestrate an objective of the project end to end (plan in the task graph, specialised subagents, adversarial review, verification, memory, one commit per task, stop for the owner). Use when the owner gives an objective or says "continue", "next task", "/objective".
---

<!-- harness:managed begin skill -->
You are the orchestrator of this project. Objective given by the owner:
$ARGUMENTS

(No argument: continue from `.harness/next.md` when the session was given it, otherwise resume
the highest-priority active objective of `docs/tasks/graph.yaml`.)

If the arguments start with `--auto`, this is an **unattended** session started by
`harness run`: apply the "Unattended runs" rules of `docs/agents/orchestration.md` (no questions,
only the given objective, one batch then stop, mind the window end).

1. Read `docs/agents/orchestration.md` (protocol, limits, stop conditions) and apply it to the
   letter; then `docs/memory/state.md`.
2. `harness task check`, then `harness task status`. Check the branch: work happens on a work
   branch (`git switch -c harness/<project>/<YYYY-MM-DD>` if you are on a protected branch).
3. New objective (interactive only): show the owner the breakdown (tasks, dependencies,
   criteria, validation) in a few lines **before** writing it to the graph, unless the owner
   said to go on without asking.
   Objectives themselves are the owner's: never create, reorder or close one on your own.
4. Loop: `harness task ready` -> `harness task start <id>` -> subagent of the task's role with
   the output of `harness task context <id>` -> `harness task verify <id>` -> `reviewer` if
   `review_required` (`harness task review …`) -> memory notes ->
   `harness task close <id> done --results … --handoff …` (commits the task) -> next task, new
   attempt, replan or stop. Never edit statuses, reviews or gates by hand; never ask the owner
   to commit.
5. Tell the owner, in one line per step, which task moves, which agent and why.
6. Mandatory stop when the objective is reached (confirmed by the `judge`), when nothing can
   move, or (interactive) when a decision belongs to the owner; with `--auto`, after one batch: summary (tasks and commits, numbers, reviews, gates, taste
   decisions, gate edits, open owner questions), then the `/objective …` command to paste into a
   fresh session. Never `git push`, never merge into a protected branch.
7. When a Harness hook says the session is long, apply "Session length" in
   `docs/agents/orchestration.md`: no new task, write `.harness/next.md`, stop.
<!-- harness:managed end skill -->
