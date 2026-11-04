"""`harness` command line."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Annotated

import typer

from harness import errors, registry, runner, scaffold, watch
from harness import project as proj
from harness import visibility as vis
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
objective_app = typer.Typer(no_args_is_help=True,
                            help="Plan a new objective without opening Claude Code.")
app.add_typer(objective_app, name="objective")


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
    visibility: Annotated[str, typer.Option(
        help="new project: private (agent files out of the project repo), knowledge, "
             "tracked")] = "private",
    verbose: Annotated[bool, typer.Option("-v")] = False,
) -> None:
    """Create the Harness structure in a project; never overwrites a file."""
    report = scaffold.init(path, name, profile, path_prepend, visibility)
    _print_report(report, verbose)
    root = path.resolve()
    try:
        added = register and registry.register(name or root.name, root)
    except registry.RegistryError as e:
        typer.echo(f"harness init: {e}", err=True)
        raise typer.Exit(1) from None
    if added:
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


@app.command("sandbox")
def sandbox_switch(
    project: Annotated[str, typer.Argument(help="registered project: its name or its path")],
    state: Annotated[str | None, typer.Argument(help="on or off (none: show the switch)")] = None,
) -> None:
    """Owner only: turn the bwrap wall of `harness run` on or off for a project (D-015, D-016).
    The switch lives in the owner's registry, never in the project's files."""
    if os.environ.get("HARNESS_RUN"):
        typer.echo("harness sandbox: refused inside `harness run` (HARNESS_RUN is set); "
                   "only the owner switches the wall, from their own shell", err=True)
        raise typer.Exit(1)
    if state not in (None, "on", "off"):
        typer.echo(f"harness sandbox: state must be on or off, got {state!r}", err=True)
        raise typer.Exit(2)
    try:
        name, item, _root = registry.single(project)
    except KeyError:
        typer.echo(f"harness sandbox: {project} is not in {registry.path()} "
                   "(`harness init --register` adds it)", err=True)
        raise typer.Exit(1) from None
    except registry.RegistryError as e:     # entries could disagree: the owner keeps one
        typer.echo(f"harness sandbox: {e}", err=True)
        raise typer.Exit(1) from None
    if state is None:
        typer.echo(f"{name}: sandbox {'on' if item.get('sandbox') is True else 'off'}")
        return
    registry.set_sandbox(name, state == "on")
    typer.echo(f"{name}: sandbox {state} (in {registry.path()})")


# --- task -------------------------------------------------------------------------------------

def _graph() -> tuple[proj.Project, Graph]:
    """The graph for the owner's commands; in a walled project (`Project.sandbox`) read without
    following a symlink a session may have planted (runner.load_graph)."""
    p = proj.load()
    return p, runner.load_graph(p, details=True)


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
    question: Annotated[str, typer.Option(help="the owner's question (blocked on owner)")] = "",
    kind: Annotated[str, typer.Option(help="taste | challenge | consent")] = "challenge",
    agent: Annotated[str, typer.Option()] = "orchestrator",
    commit: Annotated[bool, typer.Option(help="commit the task (per-task policy)")] = True,
) -> None:
    """Close a task with its closure; it is committed alone (blocked work as [blocked])."""
    if status not in ("done", "dropped", "blocked"):
        raise typer.BadParameter("status is done, dropped or blocked")
    p = proj.load()
    typer.echo(ops.close(p, task_id, status, results=results, handoff=handoff,
                         evidence=evidence, blocked_on=blocked_on, handed_off_to=handed_off_to,
                         reason=reason, question=question, kind=kind, agent=agent,
                         commit=commit))


@task_app.command("start")
def task_start(task_id: str) -> None:
    """Mark a ready task in progress before delegating it."""
    typer.echo(ops.start(proj.load(), task_id))


@task_app.command("review")
def task_review(
    task_id: str,
    file: Annotated[str, typer.Argument(help="docs/reviews/<id>-<n>.md, written first")],
    verdict: Annotated[str, typer.Argument(help="accept | changes | reject")],
    followup: Annotated[str, typer.Option(
        help="last round, changes without blocking defects: task holding the rest")] = "",
) -> None:
    """Record a review round."""
    if verdict not in ("accept", "changes", "reject"):
        raise typer.BadParameter("verdict is accept, changes or reject")
    typer.echo(ops.record_review(proj.load(), task_id, file, verdict, followup))


@task_app.command("attempt")
def task_attempt(
    task_id: str,
    outcome: Annotated[str, typer.Argument(help="failure | replan | abandoned")],
    summary: str,
    agent: Annotated[str, typer.Option()] = "orchestrator",
) -> None:
    """Record a failed attempt (task -> failed) or a replan (task -> todo)."""
    typer.echo(ops.record_attempt(proj.load(), task_id, outcome, summary, agent))


@task_app.command("answer")
def task_answer(task_id: str, text: str) -> None:
    """Owner: answer a task's question; the task goes back to todo."""
    typer.echo(ops.answer(proj.load(), task_id, text))


# --- objective --------------------------------------------------------------------------------

def _plan_report(path: Path, errors: list[str], p: proj.Project) -> None:
    from harness import planner

    if path.is_file():
        try:
            typer.echo("\n" + planner.show(path))
        except Exception as e:
            typer.echo(f"(proposal unreadable: {e})")
    if errors:
        typer.echo("\nproblems:\n- " + "\n- ".join(errors))
        typer.echo(f"\nretry: harness objective revise {path.stem} \"<what to change>\"")
    else:
        typer.echo(f"\napprove: harness objective approve {path.stem}"
                   f"\nchange:  harness objective revise {path.stem} \"<feedback>\"")


@objective_app.command("new")
def objective_new(
    goal: Annotated[str, typer.Argument(help="what you want, in your own words")],
    objective_id: Annotated[str | None, typer.Option("--id", help="default: from the goal")] = None,
    yes: Annotated[bool, typer.Option(
        "--yes", help="approve at once when the plan passes the checks and has no question")
    ] = False,
    permission_mode: Annotated[str, typer.Option()] = "auto",
    model: Annotated[str | None, typer.Option()] = None,
) -> None:
    """An agent proposes a breakdown (nothing else is modified); you review and approve."""
    from harness import planner

    p = proj.load()
    path, errors = planner.plan(p, goal, objective_id, permission_mode=permission_mode,
                                model=model)
    if yes and not errors and not planner.load(path).questions:
        typer.echo(planner.show(path))
        typer.echo(planner.approve(p, path.stem))
        return
    _plan_report(path, errors, p)


@objective_app.command("revise")
def objective_revise(
    objective_id: str,
    feedback: Annotated[str, typer.Argument(help="what to change, answers to its questions")],
    permission_mode: Annotated[str, typer.Option()] = "auto",
    model: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Re-plan with your feedback."""
    from harness import planner

    p = proj.load()
    path, errors = planner.plan(p, "", objective_id, feedback, permission_mode, model)
    _plan_report(path, errors, p)


@objective_app.command("show")
def objective_show(objective_id: str) -> None:
    """Show a proposal."""
    from harness import planner

    p = proj.load()
    path = planner.proposals_dir(p) / f"{objective_id}.yaml"
    if not path.is_file():
        raise typer.BadParameter(f"no proposal {objective_id}")
    _plan_report(path, planner.check(p, planner.load(path)), p)


@objective_app.command("approve")
def objective_approve(objective_id: str) -> None:
    """Add the proposal to the graph and commit the plan."""
    from harness import planner

    typer.echo(planner.approve(proj.load(), objective_id))


@objective_app.command("list")
def objective_list() -> None:
    """Objectives of the graph and pending proposals."""
    from harness import planner

    p = proj.load()
    graph = runner.load_graph(p, details=True)
    for o in graph.objectives:
        tasks = [t for t in graph.tasks if t.objective == o.id]
        done = sum(t.status == "done" for t in tasks)
        typer.echo(f"{o.status:<8} {o.id:<20} {done}/{len(tasks)}  {o.goal[:70]}")
    for path in sorted(planner.proposals_dir(p).glob("*.yaml")):
        if path.name.endswith(".approved.yaml"):
            continue
        typer.echo(f"proposed {path.stem:<20}      harness objective show {path.stem}")


# --- run --------------------------------------------------------------------------------------

@app.command("visibility")
def visibility_cmd(
    mode: Annotated[str | None, typer.Argument(
        help="private | knowledge | tracked; none: show where agent files are versioned")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="print the plan only")] = False,
    commit: Annotated[bool, typer.Option(help="commit the project repo change")] = True,
) -> None:
    """Where agent files are versioned: the project repo, or the local sidecar .harness/git."""
    p = proj.load()
    if mode is None:
        typer.echo(vis.status(p.root, p.config.git.visibility))
        return
    for line in vis.switch(p.root, p.config.git.visibility, mode, p.config.git.protected,
                           dry_run=dry_run, commit=commit):
        typer.echo(line)


@app.command("run")
def run_cmd(
    objective: Annotated[str | None, typer.Option(help="default: first active objective")] = None,
    until: Annotated[str | None, typer.Option(help="HH:MM, end of the window")] = None,
    max_sessions: Annotated[int, typer.Option(help="fresh sessions at most")] = 8,
    permission_mode: Annotated[str, typer.Option(
        help=", ".join(runner.PERMISSION_MODES))] = "auto",
    model: Annotated[str | None, typer.Option()] = None,
    session_timeout: Annotated[int, typer.Option(help="minutes per session")] = 120,
    detach: Annotated[bool, typer.Option(help="run in the background")] = False,
    tmux: Annotated[bool, typer.Option(
        help="run inside tmux: run | task board + live diff, summary in the status bar")] = False,
    plain: Annotated[bool, typer.Option(help="with --tmux: the run only, no side column")] = False,
    ignore_quota: Annotated[bool, typer.Option(
        help="no subscription quota threshold: go on until Claude Code refuses")] = False,
    run_budget: Annotated[float | None, typer.Option(
        help="API-equivalent $ for this run (default: budget.run_usd_max)")] = None,
    quiet: Annotated[bool, typer.Option(help="no live narration, only the run log")] = False,
) -> None:
    """Work on one objective unattended, in fresh Claude Code sessions."""
    if permission_mode not in runner.PERMISSION_MODES:
        raise typer.BadParameter(f"one of {', '.join(runner.PERMISSION_MODES)}")
    p = proj.load()
    chosen = runner.pick_objective(runner.load_graph(p), objective)
    runner.parse_until(until)                       # fail early on a bad time
    argv = ["run", "--objective", chosen, "--max-sessions", str(max_sessions),
            "--permission-mode", permission_mode, "--session-timeout", str(session_timeout)]
    argv += ["--until", until] if until else []
    argv += ["--model", model] if model else []
    argv += ["--ignore-quota"] if ignore_quota else []
    argv += ["--run-budget", f"{run_budget:g}"] if run_budget is not None else []
    if tmux:
        name = runner.tmux(p, argv, plain)
        typer.echo(f"tmux session {name} started; attach: tmux attach -t {name} "
                   "(detach: Ctrl-b d; the run goes on)")
        if os.environ.get("TMUX") is None and sys.stdout.isatty():
            os.execvp("tmux", ["tmux", "attach", "-t", name])
        return
    if detach:
        pid = runner.detach(p, argv)
        typer.echo(f"run started in the background (pid {pid}); follow it: "
                   "tail -f .harness/runs/log.md ; stop it: harness stop")
        return
    cfg = runner.RunConfig(chosen, runner.parse_until(until), max_sessions, permission_mode,
                           model, session_timeout * 60, narrate=not quiet,
                           ignore_quota=ignore_quota, run_usd_max=run_budget)
    try:
        code = runner.run(p, cfg)
    finally:
        runner.release_pid(p)
    raise typer.Exit(code)


@app.command("watch")
def watch_cmd() -> None:
    """Follow the sessions of this project's run as they happen (Ctrl-C to quit)."""
    p = proj.load()
    with contextlib.suppress(KeyboardInterrupt):
        watch.watch(runner.runs_dir(p))


@app.command("dash")
def dash_cmd() -> None:
    """Compact task board: one line per task, then what waits on you."""
    from harness import dash

    typer.echo(dash.board(proj.load()))


@app.command("statusline", hidden=True)
def statusline_cmd() -> None:
    """One-line summary (used by the tmux status bar)."""
    try:
        typer.echo(runner.statusline(proj.load()))
    except SystemExit:
        typer.echo("")


@app.command("hook", hidden=True)
def hook_cmd(event: Annotated[str, typer.Argument(help="post-tool-use | stop | session-start")]
             ) -> None:
    """Claude Code hook: reads the event's JSON on stdin (installed by `harness init`)."""
    from harness import hooks

    if event not in hooks.HANDLERS:
        raise typer.BadParameter(f"one of {', '.join(hooks.HANDLERS)}")
    out = hooks.main(event, sys.stdin.read())
    if out:
        typer.echo(out)


@app.command("usage")
def usage_cmd() -> None:
    """Turns, API-equivalent cost, tokens and subscription quota of this project's sessions."""
    from harness import usage

    p = proj.load()
    typer.echo(usage.report(runner.runs_dir(p)))
    b = p.config.budget
    typer.echo(f"budget: no new session above 5h {b.five_hour_max:.0%} / 7d "
               f"{b.seven_day_max:.0%}, hard stop {b.hard_stop:.0%}, "
               f"${b.session_usd_max:g}/session, ${b.run_usd_max:g}/run "
               "(.harness/project.yaml, budget)")


@app.command("stop")
def stop_cmd() -> None:
    """Stop the background run of this project."""
    typer.echo(runner.stop(proj.load()))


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
    try:
        app()
    except errors.FileFormatError as e:     # an agent reads this: no traceback
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
