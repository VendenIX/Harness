"""`harness` command line."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from harness import project as proj
from harness import registry, scaffold
from harness.memory import notes as mem
from harness.tasks import graph as g
from harness.tasks import ops
from harness.tasks.model import Graph

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Personal orchestration layer around Claude Code.")
task_app = typer.Typer(no_args_is_help=True, help="Task graph: docs/tasks/graph.yaml.")
mem_app = typer.Typer(no_args_is_help=True, help="Project memory: docs/memory/ (Obsidian vault).")
app.add_typer(task_app, name="task")
app.add_typer(mem_app, name="mem")


def _print_report(report: scaffold.Report, verbose: bool = False) -> None:
    for label, items in (("created", report.created), ("updated", report.updated)):
        for item in items:
            typer.echo(f"{label:<8} {item}")
    if verbose:
        for item in report.kept:
            typer.echo(f"kept     {item}")
    for note in report.notes:
        typer.echo(f"note: {note}")


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="project root")] = Path("."),
    name: Annotated[str | None, typer.Option(help="project name (default: folder)")] = None,
    profile: Annotated[str, typer.Option(
        help=f"one of {', '.join(scaffold.PROFILES)}")] = "generic",
    path_prepend: Annotated[list[str] | None, typer.Option(
        "--path-prepend", help="directory put first on PATH for gates (repeatable)")] = None,
    register: Annotated[bool, typer.Option(help="add to ~/.harness/projects.yaml")] = True,
    verbose: Annotated[bool, typer.Option("-v")] = False,
) -> None:
    """Create the Harness structure in a project; never overwrites a file."""
    report = scaffold.init(path, name, profile, path_prepend)
    _print_report(report, verbose)
    root = path.resolve()
    if register and registry.register(name or root.name, root):
        typer.echo(f"registered {name or root.name} in {registry.path()} (no window yet)")


@app.command()
def upgrade(apply: Annotated[bool, typer.Option(help="write the changes")] = False) -> None:
    """Rewrite managed blocks from the current templates (dry run unless --apply)."""
    report = scaffold.upgrade(Path.cwd(), apply)
    for diff in report.diffs:
        typer.echo(diff)
    _print_report(report)
    if not (report.created or report.updated):
        typer.echo("up to date")
    elif not apply:
        typer.echo("dry run: rerun with --apply")


# --- task -------------------------------------------------------------------------------------

def _graph() -> tuple[proj.Project, Graph]:
    p = proj.load()
    return p, g.load_graph(p)


@task_app.command("check")
def task_check() -> None:
    """Schema, dependencies, cycles, closure rules."""
    p, graph = _graph()
    errors = g.check(graph, p)
    for e in errors:
        typer.echo(f"- {e}")
    typer.echo(f"{len(graph.tasks)} tasks, {len(errors)} error(s)")
    raise typer.Exit(1 if errors else 0)


@task_app.command("status")
def task_status(all_: Annotated[bool, typer.Option("--all")] = False) -> None:
    """Overview by objective."""
    _, graph = _graph()
    typer.echo(g.status_text(graph, all_))


@task_app.command("ready")
def task_ready() -> None:
    """Ready tasks, in batches without a common file."""
    p, graph = _graph()
    free, waiting = g.busy(graph, g.ready(graph))
    running = [t for t in graph.tasks if t.status in ("in_progress", "review")]
    if running:
        typer.echo("running: " + ", ".join(t.id for t in running))
    lots = g.batches(free, p.config.max_parallel)
    if not lots:
        typer.echo("no ready task")
    for i, lot in enumerate(lots, 1):
        typer.echo(f"batch {i} (parallel):")
        for t in lot:
            heavy = " [gpu]" if t.resources.gpu else (f" [cpus {t.resources.cpus}]"
                                                      if t.resources.cpus else "")
            typer.echo(f"  p{t.priority} {t.id:<26} {t.agent:<12} {t.title}{heavy}")
    for t, clash in waiting:
        typer.echo(f"waits for {clash.id} (common files): {t.id}")


@task_app.command("layers")
def task_layers() -> None:
    """Topological levels: what can move forward in parallel."""
    _, graph = _graph()
    for i, level in enumerate(g.layers(graph)):
        typer.echo(f"level {i}: {', '.join(level)}")


@task_app.command("context")
def task_context(task_id: str) -> None:
    """Targeted brief for the task's agent."""
    p, graph = _graph()
    typer.echo(ops.context(graph, p, task_id), nl=False)


@task_app.command("verify")
def task_verify(task_id: str,
                timeout: Annotated[int, typer.Option(help="seconds per command")] = 3600) -> None:
    """Run the task's validation and record the gate."""
    p, graph = _graph()
    gate = ops.verify(graph, p, task_id, timeout)
    typer.echo(f"{'gate passed' if gate.passed else 'GATE FAILED'}; log: {gate.log}")
    raise typer.Exit(0 if gate.passed else 1)


@task_app.command("fresh")
def task_fresh(task_id: str) -> None:
    """Does the last gate cover the current code?"""
    p, graph = _graph()
    ok, message = ops.fresh(graph.task(task_id), p)
    typer.echo(message)
    raise typer.Exit(0 if ok else 1)


@task_app.command("close")
def task_close(
    task_id: str,
    status: Annotated[str, typer.Argument(help="done | dropped | blocked")],
    results: Annotated[str, typer.Option(help="numbers and outcome (done)")] = "",
    handoff: Annotated[str, typer.Option(help="what later tasks must know")] = "",
    evidence: Annotated[str, typer.Option(help="default: the last gate log")] = "",
    blocked_on: Annotated[str, typer.Option(help="owner:<question id> | external:<thing>")] = "",
    handed_off_to: Annotated[str, typer.Option(help="task carrying the work on")] = "",
    reason: Annotated[str, typer.Option()] = "",
    agent: Annotated[str, typer.Option()] = "orchestrator",
    commit: Annotated[bool, typer.Option(help="commit a done task (per-task policy)")] = True,
) -> None:
    """Close a task with its closure; a done task is committed alone."""
    if status not in ("done", "dropped", "blocked"):
        raise typer.BadParameter("status is done, dropped or blocked")
    p = proj.load()
    typer.echo(ops.close(p, task_id, status, results=results, handoff=handoff,
                         evidence=evidence, blocked_on=blocked_on, handed_off_to=handed_off_to,
                         reason=reason, agent=agent, commit=commit))


# --- mem --------------------------------------------------------------------------------------

def _split(values: list[str] | None) -> list[str]:
    return [v.strip() for item in values or [] for v in item.split(",") if v.strip()]


@mem_app.command("new")
def mem_new(
    note_type: Annotated[str, typer.Argument(help="decision | pitfall | experiment | lesson")],
    title: str,
    tag: Annotated[list[str] | None, typer.Option(help="namespace/value (repeatable)")] = None,
    source: Annotated[str, typer.Option()] = "observed",
    applies_when: Annotated[str, typer.Option(help="when an agent should read it")] = "",
) -> None:
    """Create a note with the next free id."""
    if note_type not in mem.TYPES:
        raise typer.BadParameter(f"type is one of {', '.join(mem.TYPES)}")
    p = proj.load()
    path = mem.new_note(p.memory, note_type, title, _split(tag), source, applies_when)
    typer.echo(f"{p.rel(path)}  (link: [[{path.stem}]])")


@mem_app.command("lint")
def mem_lint() -> None:
    """Ids, folders, stages, warrants, tags, links."""
    p = proj.load()
    issues = mem.lint(p.memory)
    for issue in issues:
        typer.echo(f"- {issue}")
    errors = sum(i.level == "error" for i in issues)
    notes, _ = mem.load_notes(p.memory)
    typer.echo(f"{len(notes)} notes, {errors} error(s), {len(issues) - errors} warning(s)")
    raise typer.Exit(1 if errors else 0)


@mem_app.command("digest")
def mem_digest(
    tag: Annotated[list[str] | None, typer.Option(help="match a tag and its sub-tags")] = None,
    type_: Annotated[list[str] | None, typer.Option("--type")] = None,
    min_stage: Annotated[str | None, typer.Option()] = None,
    all_: Annotated[bool, typer.Option("--all", help="include superseded and retired")] = False,
) -> None:
    """One line per matching note."""
    p = proj.load()
    notes, _ = mem.load_notes(p.memory)
    chosen = mem.select(notes, _split(tag), _split(type_), min_stage, all_)
    typer.echo(mem.digest(chosen) or "no note")


@mem_app.command("show")
def mem_show(ref: str) -> None:
    """Print one note (by id or file name)."""
    p = proj.load()
    note = mem.find(p.memory, ref)
    if note is None:
        raise typer.BadParameter(f"no note {ref}")
    typer.echo(note.path.read_text(encoding="utf-8"), nl=False)


@mem_app.command("index")
def mem_index(
    check: Annotated[bool, typer.Option(help="fail if INDEX.md is stale")] = False,
) -> None:
    """Regenerate docs/memory/INDEX.md."""
    p = proj.load()
    text = mem.index(p.memory)
    path = p.memory / "INDEX.md"
    if check:
        ok = path.is_file() and path.read_text(encoding="utf-8") == text
        typer.echo("INDEX.md is up to date" if ok else "INDEX.md is stale: harness mem index")
        raise typer.Exit(0 if ok else 1)
    path.write_text(text, encoding="utf-8")
    typer.echo(p.rel(path))


def main() -> None:
    app()
