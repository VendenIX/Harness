"""`harness run`: work on one objective unattended, in fresh Claude Code sessions, until it is
reached, blocked on the owner, out of time or out of sessions.

This is the single-project core of the supervisor (docs/design.md, section 6), without the
leases of M2: each session is `claude -p "/objective --auto <objective>"`, started inside the
sandbox wall of `harness.sandbox` when the owner's registry turns it on (D-016; docs/design.md,
section 13; D-015); when it stops, the runner
reads the graph and git to decide whether to start a fresh one. A session that changes nothing
twice in a row stops the run (no endless loop).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from harness import errors, sandbox, usage, visibility
from harness.project import Project
from harness.tasks import graph as g
from harness.tasks.model import Graph
from harness.watch import Narrator

PERMISSION_MODES = ("auto", "acceptEdits", "bypassPermissions")


@dataclass
class RunConfig:
    objective: str
    until: dt.datetime | None
    max_sessions: int
    permission_mode: str
    model: str | None
    session_timeout_s: int
    narrate: bool = True
    ignore_quota: bool = False          # no quota threshold: run until Claude Code refuses
    run_usd_max: float | None = None    # overrides budget.run_usd_max for this run


def runs_dir(project: Project) -> Path:
    return project.root / ".harness" / "runs"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          check=False).stdout.strip()


def _log(project: Project, line: str) -> None:
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = f"{stamp}  {line}"
    print(text, flush=True)
    d = runs_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "log.md").open("a", encoding="utf-8") as f:
        f.write(f"- {text}\n")


def pick_objective(graph: Graph, wanted: str | None) -> str:
    active = [o.id for o in graph.objectives if o.status == "active"]
    if wanted:
        if wanted not in {o.id for o in graph.objectives}:
            raise SystemExit(f"unknown objective {wanted!r}")
        return wanted
    if not active:
        raise SystemExit("no active objective: the owner writes one first (interactive "
                         "`/objective`)")
    return active[0]


def why_stop(graph: Graph, objective: str) -> str | None:
    """Reason to stop before starting a session, or None when there is work."""
    o = graph.objective(objective)
    if o.status != "active":
        return f"objective {objective} is {o.status}"
    tasks = [t for t in graph.tasks if t.objective == objective]
    if not tasks:
        return None                     # nothing planned yet: the orchestrator plans
    if all(t.status in ("done", "dropped") for t in tasks):
        return None                     # left to the orchestrator and its judge to close
    movable = [t for t in tasks if t.status in ("in_progress", "review", "failed")]
    ready = [t for t in g.ready(graph) if t.objective == objective and t.agent != "human"]
    if movable or ready:
        return None
    waiting = [t.id for t in tasks if t.status == "blocked" or t.agent == "human"]
    return f"nothing can move: waiting on the owner or blocked ({', '.join(waiting) or '-'})"


def _reads_walled(project: Project) -> bool:
    """Whether host-side reads of this project's files take the walled path (no symlink
    followed, regular files only). The registry switch (`Project.sandbox`) decides; when the
    registry cannot be read (errors.FileFormatError) reads take the walled path anyway: fail
    closed for a walled project, still readable for every other one (a regular graph file reads
    the same either way). Starting a session does not fall back: `run` and `claude_session`
    read `Project.sandbox` itself, so a broken registry stops them in one line."""
    try:
        return project.sandbox
    except errors.FileFormatError:
        return True


def graph_text(project: Project) -> str:
    """The graph file's text. In walled mode (`_reads_walled`) a session could have replaced
    it by a symlink, FIFO or device: it is read without following any symlink, regular file
    only, failing closed in one line (sandbox.read_project_file)."""
    if not _reads_walled(project):
        return project.graph.read_text(encoding="utf-8")
    rel = project.graph.relative_to(project.root)
    data = sandbox.read_project_file(project.root, rel)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise sandbox.WallError(f"sandbox: {rel} is not UTF-8 text; the supervisor of a walled "
                                "run stops (fail closed)") from None


def load_graph(project: Project, details: bool = False) -> Graph:
    """The graph, as every host-side reader of a project reads it (supervisor, `harness dash`,
    `harness task ...`). Default (sandbox off): `g.load_graph`, unchanged. In walled mode the
    file is read as in `graph_text` (no symlink followed, regular file only), so its text is
    the project's own file, never a target a session pointed it to. An invalid file is then
    one line that quotes nothing of it, unless `details` (the owner's diagnostic commands,
    `harness task check`): the detailed FileFormatError, quoting only that project file."""
    if not _reads_walled(project):
        return g.load_graph(project)
    text = graph_text(project)
    rel = project.graph.relative_to(project.root)
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        if details:
            raise errors.from_yaml(rel.as_posix(), e) from None
        data = None
    except (ValueError, TypeError, RecursionError):
        data = None
    if data is not None:
        try:
            return Graph.model_validate(data)
        except ValidationError as e:
            if details:
                raise errors.from_validation(rel.as_posix(), e, data) from None
        except (ValueError, TypeError, RecursionError):
            pass
    raise sandbox.WallError(
        f"sandbox: {rel} is not a valid task graph (details are not shown here in walled "
        "mode: they could quote the file); run `harness task check`") from None


def progress_mark(project: Project) -> str:
    text = graph_text(project)
    head = _git(project.root, "rev-parse", "HEAD")
    status = _git(project.root, "status", "--porcelain")
    side = visibility.sidecar_mark(project.root)      # hidden memory and reviews
    return hashlib.sha256(f"{text}\n{head}\n{status}\n{side}".encode()).hexdigest()[:12]


def ensure_branch(project: Project) -> str:
    branch = _git(project.root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch not in project.config.git.protected:
        return branch
    work = f"harness/{project.config.name}/{dt.date.today().isoformat()}"
    exists = _git(project.root, "branch", "--list", work)
    args = ["switch", work] if exists else ["switch", "-c", work]
    done = subprocess.run(["git", *args], cwd=project.root, capture_output=True, text=True,
                          check=False)
    if done.returncode != 0:
        raise SystemExit(f"cannot switch to {work}: {done.stderr.strip()}")
    return work


def prompt(cfg: RunConfig, session: int) -> str:
    until = cfg.until.strftime("%H:%M") if cfg.until else "none"
    return (f"/objective --auto {cfg.objective}\n\n"
            f"Unattended session {session} of at most {cfg.max_sessions}, started by "
            f"`harness run`. Window ends at {until} (check `date`). Follow the --auto rules of "
            "the skill: nobody answers questions; stop after one batch.")


def run_session(project: Project, cfg: RunConfig, session: int) -> dict[str, object]:
    """One fresh `/objective --auto` session of a run."""
    timeout = cfg.session_timeout_s
    if cfg.until:
        left = int((cfg.until - dt.datetime.now()).total_seconds()) + 15 * 60   # grace
        timeout = max(60, min(timeout, left))
    return claude_session(project, prompt(cfg, session), f"s{session}",
                          cfg.permission_mode, cfg.model, timeout, cfg.narrate)


def claude_session(project: Project, text: str, label: str, permission_mode: str,
                   model: str | None, timeout_s: int, narrate: bool = True) -> dict[str, object]:
    """One fresh `claude -p` session, narrated live, its transcript in .harness/runs/; returns
    its final `result` event (or an error) with the last subscription quota seen. With
    the sandbox switch on in the owner's registry (D-015, D-016) the session runs inside the bwrap
    wall and the result also holds the command that resumes it; otherwise it is a plain child
    with the owner's environment and login. Claude Code stops the session itself at the
    per-session budget (`--max-budget-usd`); the runner kills it above the hard quota
    threshold."""
    budget = project.config.budget
    claude = "claude"
    if project.sandbox:
        sandbox.require_tools()
        claude = shutil.which("claude") or ""
        if not claude:
            raise SystemExit("`claude` is not on PATH")
        _walled_preflight(project)
    d = runs_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    if project.sandbox:
        for stale in sandbox.sweep(project.root):   # a run killed before it could clean up
            _log(project, f"placeholder left by an earlier session, not removed: {stale}")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    transcript = d / f"{stamp}-{label}.jsonl"
    argv = [claude, "-p", text, "--output-format", "stream-json",
            "--verbose", "--permission-mode", permission_mode,
            "--name", f"harness:{project.config.name}:{label}",
            "--max-budget-usd", f"{budget.session_usd_max:g}"]
    if project.sandbox:
        argv += sandbox.CLAUDE_FLAGS
    if model:
        argv += ["--model", model]
    narrator = Narrator(root=str(project.root)) if narrate else None
    result: dict[str, object] = {"subtype": "no_result", "is_error": True}
    quota: usage.Quota | None = None

    def follow(proc: subprocess.Popen[str], out: Any) -> None:
        nonlocal result, quota
        deadline = time.monotonic() + timeout_s
        assert proc.stdout is not None
        for line in proc.stdout:
            out.write(line)
            out.flush()
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if narrator is not None:
                for shown in narrator.lines(event):
                    print(shown, flush=True)
            if event.get("type") == "rate_limit_event" and (q := usage.Quota.from_event(event)):
                quota = q
                usage.save_quota(q)
                if q.over(budget.hard_stop, budget.hard_stop):
                    proc.terminate()
                    result = {"subtype": "quota_hard_stop", "is_error": True}
                    break
            if event.get("type") == "result":
                result = event
            if time.monotonic() > deadline:
                proc.terminate()
                result = {"subtype": "timeout", "is_error": True}
                break
        proc.wait()

    if not project.sandbox:
        with transcript.open("w", encoding="utf-8") as out:
            # HARNESS_RUN: the project's hooks know the runner starts the next session itself
            proc = subprocess.Popen(argv, cwd=project.root, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    env={**os.environ, "HARNESS_RUN": "1"})
            follow(proc, out)
    else:
        wall, left = _walled(project, label, argv, transcript, follow)
        for p in left:
            _log(project, f"placeholder not removed (not empty): {project.rel(p)}")
        session_id = result.get("session_id")
        result["resume"] = wall.resume_command(session_id if isinstance(session_id, str)
                                               else None)
    result["transcript"] = project.rel(transcript)
    result["quota"] = quota
    return result


def _walled_preflight(project: Project) -> None:
    """Before the supervisor's first write under the project for a walled session: no
    planted symlink on its paths (fail closed, sandbox.prepare), and the supervisor's own git
    never runs the config of a nested repository a session committed (sandbox.HOST_GIT_CONFIG,
    inherited by every git this process starts)."""
    sandbox.prepare(project.root)
    sandbox.harden_host_git(os.environ)


def _walled(project: Project, label: str, argv: list[str], transcript: Path,
            follow: Any) -> tuple[sandbox.Session, list[Path]]:
    """Run one session inside the wall (HARNESS_RUN is set there too, sandbox.wall_env). The
    placeholders are removed whatever happens, also on `harness stop` (SIGTERM); a second
    SIGTERM during that cleanup is held until it ends, then delivered."""
    previous = _exit_on_sigterm()
    proc: subprocess.Popen[str] | None = None
    wall: sandbox.Session | None = None
    try:
        wall = sandbox.open_session(project, label)
        with transcript.open("w", encoding="utf-8") as out:
            proc = wall.popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            follow(proc, out)
    finally:
        held: list[int] = []
        if previous is not None:
            signal.signal(signal.SIGTERM, lambda signum, frame: held.append(signum))
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            left = wall.close() if wall is not None else []
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous[0])
                if held:
                    signal.raise_signal(signal.SIGTERM)
    return wall, left


def _exit_on_sigterm() -> tuple[Any] | None:
    """`harness stop` sends SIGTERM: exit through `finally` so the wall is cleaned up.
    Returns the previous handler (in a tuple: it may be None), or None off the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return None

    def handler(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, handler)
    return (previous if previous is not None else signal.SIG_DFL,)


def with_overrides(project: Project, cfg: RunConfig) -> Project:
    """The project with this run's budget overrides applied (not written to disk)."""
    update: dict[str, float] = {}
    if cfg.ignore_quota:
        # utilization never exceeds 1.0: these thresholds are never reached
        update |= {"five_hour_max": 1.01, "seven_day_max": 1.01, "hard_stop": 1.01}
    if cfg.run_usd_max is not None:
        update["run_usd_max"] = cfg.run_usd_max
    if not update:
        return project
    budget = project.config.budget.model_copy(update=update)
    return dataclasses.replace(project, config=project.config.model_copy(update={"budget": budget}))


def run(project: Project, cfg: RunConfig) -> int:
    project = with_overrides(project, cfg)
    budget = project.config.budget
    if project.sandbox:          # no token, no run: one line, before anything starts
        sandbox.read_token()
        sandbox.require_tools()
        _walled_preflight(project)
    branch = ensure_branch(project)
    _log(project, f"run start: objective {cfg.objective}, branch {branch}, "
                  f"until {cfg.until or '-'}, at most {cfg.max_sessions} sessions, "
                  f"permission mode {cfg.permission_mode}; budget: "
                  + ("quota limits ignored (until Claude Code refuses), " if cfg.ignore_quota
                     else f"no new session above 5h {budget.five_hour_max:.0%} / 7d "
                          f"{budget.seven_day_max:.0%}, ")
                  + f"${budget.session_usd_max:g}/session, ${budget.run_usd_max:g}/run")
    try:
        return _sessions(project, cfg)
    except sandbox.WallError as e:      # one line built without file content (fail closed)
        _log(project, f"stop: {e}")
        raise


def _sessions(project: Project, cfg: RunConfig) -> int:
    """The session loop of `run`: one session at a time until a stop condition."""
    budget = project.config.budget
    idle, spent = 0, 0.0
    quota = usage.load_quota()
    for session in range(1, cfg.max_sessions + 1):
        if cfg.until and dt.datetime.now() >= cfg.until:
            _log(project, "stop: window over")
            return 0
        if cfg.until and cfg.until - dt.datetime.now() < dt.timedelta(
                minutes=budget.min_minutes_left):
            _log(project, f"stop: less than {budget.min_minutes_left} min left in the window, "
                          "too short for a task")
            return 0
        if quota and (over := quota.over(budget.five_hour_max, budget.seven_day_max)):
            _log(project, f"stop: subscription quota: {over}; {quota.text()}")
            return 2
        if spent >= budget.run_usd_max:
            _log(project, f"stop: run budget spent (${spent:.2f} of ${budget.run_usd_max:g})")
            return 2
        graph = load_graph(project)
        if (reason := why_stop(graph, cfg.objective)) is not None:
            _log(project, f"stop: {reason}")
            return 0
        before = progress_mark(project)
        head_before = _git(project.root, "rev-parse", "--short", "HEAD")
        _log(project, f"session {session}: start" + (f" ({quota.text()})" if quota else ""))
        result = run_session(project, cfg, session)
        commits = _git(project.root, "log", "--oneline", f"{head_before}..HEAD")
        cost = result.get("total_cost_usd")
        if isinstance(cost, int | float):
            spent += cost
        tokens = usage.Tokens.from_model_usage(
            result.get("modelUsage") if isinstance(result.get("modelUsage"), dict)
            else {})  # type: ignore[arg-type]
        q = result.get("quota")
        quota = q if isinstance(q, usage.Quota) else quota
        _log(project, f"session {session}: {result.get('subtype')}"
                      f"{' (error)' if result.get('is_error') else ''}, "
                      f"{result.get('num_turns', '?')} turns"
                      f"{f', ${cost:.2f}' if isinstance(cost, int | float) else ''}, "
                      f"{tokens.text()}, {len(commits.splitlines())} commit(s)"
                      f"{'; ' + quota.text() if quota else ''}; {result['transcript']}")
        if "resume" in result:
            _log(project, f"  resume: {result['resume']}")
        for c in commits.splitlines():
            _log(project, f"  commit {c}")
        text = str(result.get("result", "")).lower()
        if result.get("subtype") == "quota_hard_stop":
            _log(project, f"stop: hard quota threshold {budget.hard_stop:.0%} reached during "
                          "the session (its uncommitted work stays in the tree)")
            return 2
        if result.get("is_error") and ("usage limit" in text or "rate limit" in text):
            _log(project, "stop: usage limit reached")
            return 2
        if progress_mark(project) == before:
            idle += 1
            if idle >= 2:
                _log(project, "stop: two sessions in a row changed nothing")
                return 1
        else:
            idle = 0
    _log(project, f"stop: {cfg.max_sessions} sessions done")
    return 0


def parse_until(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    hour, minute = (int(x) for x in value.split(":"))
    now = dt.datetime.now()
    until = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return until if until > now else until + dt.timedelta(days=1)


def detach(project: Project, argv: list[str]) -> int:
    """Rerun the same command in the background; its output goes to .harness/runs/."""
    d = runs_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    pid_file = d / "runner.pid"
    if pid_file.is_file() and _alive(int(pid_file.read_text())):
        raise SystemExit(f"a run is already going (pid {pid_file.read_text().strip()}): "
                         "`harness stop` first")
    with (d / "runner.out").open("a", encoding="utf-8") as out:
        proc = subprocess.Popen([sys.executable, "-m", "harness.cli", *argv], cwd=project.root,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    return proc.pid


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def release_pid(project: Project) -> None:
    """At the end of a background run, remove its pid file (only if it is ours)."""
    pid_file = runs_dir(project) / "runner.pid"
    if pid_file.is_file() and pid_file.read_text().strip() == str(os.getpid()):
        pid_file.unlink()


def stop(project: Project) -> str:
    pid_file = runs_dir(project) / "runner.pid"
    if not pid_file.is_file() or not _alive(pid := int(pid_file.read_text())):
        return "no run going"
    os.killpg(os.getpgid(pid), signal.SIGTERM)
    pid_file.unlink()
    return f"stopped run {pid} (the current session is killed; its work stays in the tree)"



def tmux(project: Project, argv: list[str], plain: bool = False) -> str:
    """Open a tmux session for a run: the narrated run on the left; on the right the task
    board (top) and the live diff or the project's own side pane (bottom); a one-line summary
    in the status bar. Everything but the run reads local files: no tokens."""
    import shlex
    import shutil

    if not shutil.which("tmux"):
        raise SystemExit("tmux is not installed")
    name = f"harness-{project.config.name}"
    if subprocess.run(["tmux", "has-session", "-t", name], capture_output=True,
                      check=False).returncode == 0:
        raise SystemExit(f"tmux session {name} exists: tmux attach -t {name}")
    harness = shlex.quote(shutil.which("harness") or "harness")
    root = str(project.root)
    run_cmd = (f"{harness} {shlex.join(argv)}; echo; "
               "echo '[run finished: press enter to close]'; read")
    line = f"cd {shlex.quote(root)} && {harness} statusline"
    side = project.config.tmux.side_pane or (
        "watch -c -t -n 5 'git -c color.ui=always diff --stat=45 HEAD; "
        "git status --short | grep \"^??\" | head -8'")
    steps = [
        ["new-session", "-d", "-s", name, "-c", root, "-x", "200", "-y", "50", run_cmd],
        ["set-option", "-t", name, "status-interval", "5"],
        ["set-option", "-t", name, "status-left", f" {project.config.name} "],
        ["set-option", "-t", name, "status-left-length", "30"],
        ["set-option", "-t", name, "status-right", f"#({line}) "],
        ["set-option", "-t", name, "status-right-length", "160"],
        ["set-option", "-t", name, "mouse", "on"],
    ]
    if not plain:
        steps += [
            ["split-window", "-h", "-d", "-t", f"{name}:0", "-c", root, "-l", "46",
             f"watch -t -n 5 {harness} dash"],
            ["split-window", "-v", "-d", "-t", f"{name}:0.1", "-c", root, "-l", "40%", side],
        ]
    for step in steps:
        subprocess.run(["tmux", *step], check=True)
    return name


def statusline(project: Project) -> str:
    """One line: objective progress, running tasks, quota, last commit."""
    graph = load_graph(project)
    parts: list[str] = []
    for o in graph.objectives:
        if o.status != "active":
            continue
        tasks = [t for t in graph.tasks if t.objective == o.id]
        done = sum(t.status == "done" for t in tasks)
        running = [t.id for t in tasks if t.status in ("in_progress", "review")]
        waiting = sum(t.status == "blocked" for t in tasks)
        text = f"{o.id} {done}/{len(tasks)}"
        if running:
            text += " ▶ " + ",".join(running)
        if waiting:
            text += f" · {waiting} blocked"
        parts.append(text)
    owner = [t for t in graph.tasks if t.owner_gate and not t.owner_gate.answer]
    if owner:
        parts.append(f"⚑ {len(owner)} for you")
    quota = usage.load_quota()
    if quota:
        parts.append(quota.text().replace("quota ", ""))
    last = _git(project.root, "log", "-1", "--format=%h %s")
    if last:
        parts.append(last[:50])
    return " | ".join(parts) or "no active objective"
