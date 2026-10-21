"""Checks and scheduling over the task graph."""

from __future__ import annotations

import hashlib
import os
import re

from harness.memory import notes as mem
from harness.project import Project
from harness.tasks.model import OPEN, Graph, Task, load


def load_graph(project: Project) -> Graph:
    return load(project.graph)


def commands_sha(commands: list[str]) -> str:
    return hashlib.sha256("\n".join(commands).encode()).hexdigest()[:12]


def review_passed(t: Task, graph: Graph) -> bool:
    """Accepted, or a last `changes` round without blocking defects whose remaining items were
    handed to a follow-up task (docs/agents/orchestration.md, step 7)."""
    if not t.reviews:
        return False
    last = t.reviews[-1]
    return last.verdict == "accept" or (
        last.verdict == "changes" and bool(last.followup)
        and any(u.id == last.followup for u in graph.tasks))


def failures(t: Task) -> int:
    """Failures since the last replan (a replan resets the count)."""
    n = 0
    for a in t.attempts:
        n = 0 if a.outcome == "replan" else n + (a.outcome == "failure")
    return n


def _cycle(graph: Graph) -> list[str]:
    deps = {t.id: t.depends_on for t in graph.tasks}
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(n: str) -> list[str]:
        state[n] = 1
        stack.append(n)
        for d in deps.get(n, []):
            if state.get(d) == 1:
                return [*stack[stack.index(d):], d]
            if d in deps and d not in state and (c := visit(d)):
                return c
        stack.pop()
        state[n] = 2
        return []

    for n in deps:
        if n not in state and (c := visit(n)):
            return c
    return []


def heading_match(text: str, title: str) -> bool:
    """A Markdown heading starting with `title`, after optional numbering ("3.2")."""
    return re.search(rf"^#+ +(?:[\d.]+ +)?{re.escape(title)}", text, re.M | re.I) is not None


def ref_exists(project: Project, ref: str) -> bool:
    if mem.ID.match(ref):
        return mem.find(project.memory, ref) is not None
    path, _, title = ref.partition("#")
    file = (project.root / path).resolve()
    if not file.is_relative_to(project.root) or not file.is_file():
        return False
    return not title or heading_match(file.read_text(encoding="utf-8"), title)


def check(graph: Graph, project: Project) -> list[str]:
    """Blocking errors of the graph; an empty list means a sound graph."""
    errors: list[str] = []
    ids = [t.id for t in graph.tasks]
    oids = [o.id for o in graph.objectives]
    errors += [f"duplicate task id: {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    errors += [f"duplicate objective id: {i}"
               for i in sorted({i for i in oids if oids.count(i) > 1})]
    objectives = set(oids)
    active = {o.id for o in graph.objectives if o.status == "active"}
    known = set(ids)
    by_id = {t.id: t for t in graph.tasks}
    declared = mem.namespaces(project.memory)

    for o in graph.objectives:
        if o.status == "done" and any(t.objective == o.id and t.status in OPEN
                                      for t in graph.tasks):
            errors.append(f"objective {o.id} done with open tasks")
    for t in graph.tasks:
        where = f"{t.id}:"
        if t.objective not in objectives:
            errors.append(f"{where} unknown objective {t.objective!r}")
        if t.agent not in project.roles:
            errors.append(f"{where} unknown role {t.agent!r} (roles: "
                          f"{', '.join(sorted(project.roles))})")
        errors += [f"{where} unknown dependency {d!r}" for d in t.depends_on if d not in known]
        errors += [f"{where} reference not found {r!r}" for r in t.context
                   if not ref_exists(project, r)]
        errors += [f"{where} tag namespace {tag.split('/')[0]}/ not declared in ontology.md"
                   for tag in t.tags if tag.split("/")[0] not in declared]
        errors += [f"{where} review follow-up {r.followup!r} is not a task" for r in t.reviews
                   if r.followup and r.followup not in known]
        errors += [f"{where} review report missing or outside docs/reviews/: {r.file!r}"
                   for r in t.reviews
                   if not (r.file.startswith("docs/reviews/")
                           and (project.root / r.file).is_file())]
        if (t.agent in project.config.roles_with_files and not t.files
                and t.objective in active):
            errors.append(f"{where} no files declared (needed to run tasks in parallel)")
        replans = sum(a.outcome == "replan" for a in t.attempts)
        if replans > 1 and t.status in OPEN:
            errors.append(f"{where} {replans} replans: only one allowed (owner decision)")
        n_fail = failures(t)
        if n_fail >= t.max_attempts and t.status not in ("blocked", "dropped", "done"):
            errors.append(f"{where} {n_fail} failures for {t.max_attempts} attempts allowed: "
                          "set it blocked (owner decision) or replan")
        if t.status in ("in_progress", "review") and t.objective not in active:
            errors.append(f"{where} in progress in an inactive objective")
        if t.status == "done" or (t.status in ("in_progress", "review") and t.agent != "human"):
            # a started task needs its dependencies produced (at least in review);
            # a done task needs them done
            allowed = {"done"} if t.status == "done" else {"done", "review"}
            for d in t.depends_on:
                if d in known and by_id[d].status not in allowed:
                    errors.append(f"{where} {t.status} while {d!r} is {by_id[d].status}")
        if t.status in OPEN and t.objective in active:
            for d in t.depends_on:
                dep = by_id.get(d)
                if dep and dep.status != "done" and (dep.status == "dropped"
                                                      or dep.objective not in active):
                    errors.append(f"{where} depends on {d!r}, which will not be done "
                                  f"({dep.status}, objective {dep.objective})")
        if t.status in ("done", "dropped", "blocked") and t.closure is None:
            errors.append(f"{where} {t.status} without a closure (evidence, blocked_on, "
                          "handed_off_to or reason)")
        if t.status == "blocked" and t.closure and not t.closure.blocked_on:
            errors.append(f"{where} blocked without closure.blocked_on")
        if (t.status == "blocked" and t.closure and t.closure.blocked_on.startswith("owner")
                and t.owner_gate is None):
            errors.append(f"{where} blocked on the owner without an owner_gate question")
        if t.status == "done":
            if not t.results.strip():
                errors.append(f"{where} done without results")
            if t.validation:
                last = t.gates[-1] if t.gates else None
                if not (last and last.passed):
                    errors.append(f"{where} done without a passed gate (harness task verify)")
                elif last.commands != commands_sha(t.validation):
                    errors.append(f"{where} stale gate: the commands changed since")
            if t.review_required and not review_passed(t, graph):
                errors.append(f"{where} done without an accepted review (or a follow-up task "
                              "for the last round's remaining items)")
        if t.status == "failed" and not t.attempts:
            errors.append(f"{where} failed without a recorded attempt")
    if cycle := _cycle(graph):
        errors.append("dependency cycle: " + " -> ".join(cycle))
    return errors


def ready(graph: Graph) -> list[Task]:
    """Tasks to do whose dependencies are all done, by priority."""
    done = {t.id for t in graph.tasks if t.status == "done"}
    active = {o.id for o in graph.objectives if o.status == "active"}
    out = [t for t in graph.tasks
           if t.status == "todo" and t.objective in active and set(t.depends_on) <= done]
    return sorted(out, key=lambda t: (t.priority, t.id))


def overlap(a: Task, b: Task) -> bool:
    """Two tasks clash when they write a common file or folder (prefix). A task without
    declared files clashes with every task (caution)."""
    if not a.files or not b.files:
        return True
    xs = [os.path.normpath(f) for f in a.files]
    ys = [os.path.normpath(f) for f in b.files]
    return any(x == y or x.startswith(y + os.sep) or y.startswith(x + os.sep)
               for x in xs for y in ys)


def busy(graph: Graph, tasks: list[Task]) -> tuple[list[Task], list[tuple[Task, Task]]]:
    """Split ready tasks into free ones and ones waiting on a running task they clash with."""
    running = [t for t in graph.tasks if t.status in ("in_progress", "review")]
    free: list[Task] = []
    waiting: list[tuple[Task, Task]] = []
    for t in tasks:
        clash = next((r for r in running if r.agent != "human" and overlap(t, r)), None)
        if clash is None or t.agent == "human":
            free.append(t)
        else:
            waiting.append((t, clash))
    return free, waiting


def batches(tasks: list[Task], max_parallel: int) -> list[list[Task]]:
    """Batches that can run in parallel: no two tasks of a batch share a file, at most
    `max_parallel` tasks, at most one heavy-compute task. Human tasks are never delegated:
    each is its own batch."""
    out: list[list[Task]] = []
    for t in tasks:
        heavy = t.resources.gpu or t.resources.cpus > 0
        for lot in out:
            if (t.agent != "human" and len(lot) < max_parallel
                    and all(u.agent != "human" and not overlap(t, u) for u in lot)
                    and not (heavy and any(u.resources.gpu or u.resources.cpus for u in lot))):
                lot.append(t)
                break
        else:
            out.append([t])
    return out


def layers(graph: Graph) -> list[list[str]]:
    """Topological levels of the open tasks of active objectives."""
    active = {o.id for o in graph.objectives if o.status == "active"}
    done = {t.id for t in graph.tasks if t.status == "done"}
    open_ids = {t.id for t in graph.tasks if t.status in OPEN and t.objective in active}
    # a dependency neither done nor open blocks the task: it appears in no level (check says it)
    deps = {t.id: [d for d in t.depends_on if d not in done] for t in graph.tasks
            if t.id in open_ids}
    out: list[list[str]] = []
    placed: set[str] = set()
    while len(placed) < len(deps):
        level = sorted(n for n, ds in deps.items() if n not in placed and set(ds) <= placed)
        if not level:
            break                                   # cycle: reported by check
        out.append(level)
        placed |= set(level)
    return out


def status_text(graph: Graph, show_all: bool = False) -> str:
    lines: list[str] = []
    for o in graph.objectives:
        if o.status != "active" and not show_all:
            continue
        tasks = [t for t in graph.tasks if t.objective == o.id]
        counts = {s: sum(t.status == s for t in tasks) for s in
                  ("done", "in_progress", "review", "todo", "failed", "blocked", "dropped")}
        summary = ", ".join(f"{n} {s}" for s, n in counts.items() if n) or "no tasks"
        lines += [f"\n[{o.status}] {o.id}: {o.goal}", f"  {summary}"]
        for t in sorted(tasks, key=lambda t: (t.status == "done", t.priority, t.id)):
            if t.status in ("done", "dropped") and not show_all:
                continue
            deps = f"  <- {', '.join(t.depends_on)}" if t.depends_on else ""
            gate = "  [owner]" if t.owner_gate and not t.owner_gate.answer else ""
            lines.append(f"  {t.status:<11} p{t.priority} {t.id:<26} {t.agent:<12} "
                         f"{t.title}{deps}{gate}")
    return "\n".join(lines).lstrip("\n") or "no objectives"

