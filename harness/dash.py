"""Compact task board for the tmux side column: one line per task of the active objectives,
then what waits on the owner. Reads local files only (no session, no tokens)."""

from __future__ import annotations

import datetime as dt
import shutil

from harness import runner
from harness.project import Project
from harness.tasks.model import Task

ICONS = {"done": "✓", "in_progress": "▶", "review": "◐", "todo": "·", "failed": "✗",
         "dropped": "x"}


def _elapsed(t: Task, now: dt.datetime) -> str:
    if not t.started:
        return ""
    minutes = int(((t.closed or now) - t.started).total_seconds() // 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h{minutes % 60:02d}"


def icon(t: Task) -> str:
    if t.status == "blocked":
        return "⚑" if t.closure and t.closure.blocked_on.startswith("owner") else "⏸"
    return ICONS.get(t.status, "?")


def waiting_on_owner(tasks: list[Task]) -> list[Task]:
    return [t for t in tasks if t.owner_gate and not t.owner_gate.answer]


def board(project: Project, width: int | None = None) -> str:
    width = width or shutil.get_terminal_size((48, 20)).columns
    graph = runner.load_graph(project)      # walled mode: no symlink, FIFO or device read
    now = dt.datetime.now()
    lines: list[str] = []
    for o in graph.objectives:
        if o.status != "active":
            continue
        tasks = [t for t in graph.tasks if t.objective == o.id]
        done = sum(t.status == "done" for t in tasks)
        lines.append(f"{o.id}  {done}/{len(tasks)} done")
        idw = max(8, min(22, width - 22))
        order = {"in_progress": 0, "review": 0, "blocked": 1, "failed": 1, "todo": 2,
                 "done": 3, "dropped": 4}
        for t in sorted(tasks, key=lambda t: (order.get(t.status, 5), t.priority)):
            if t.status == "in_progress":
                what = t.agent[:6]
            elif t.status == "review":
                what = "review"
            elif t.status == "todo" and t.depends_on:
                pending = [d for d in t.depends_on if graph.task(d).status != "done"]
                what = ("← " + ",".join(pending))[:12] if pending else "ready"
            elif t.status == "todo":
                what = "ready"
            else:
                what = f"{len(t.reviews)} rev" if t.reviews else ""
            line = f" {icon(t)} {t.id[:idw]:<{idw}} {what:<7}{_elapsed(t, now):>6}"
            lines.append(line[:width])
        lines.append("")
    owner = waiting_on_owner(graph.tasks)
    lines.append(f"⚑ {len(owner)} question(s) for you" if owner else "⚑ nothing waits on you")
    for t in owner:
        assert t.owner_gate is not None
        lines.append(f"  {t.id}: {t.owner_gate.question}"[:width])
        lines.append(f"  → harness task answer {t.id} \"…\""[:width])
    return "\n".join(lines)
