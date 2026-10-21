"""`harness run`: work on one objective unattended, in fresh Claude Code sessions, until it is
reached, blocked on the owner, out of time or out of sessions.

This is the single-project core of the supervisor (docs/design.md, section 6), without the
sandbox and leases of M2: each session is `claude -p "/objective --auto <objective>"`; when it
stops, the runner reads the graph and git to decide whether to start a fresh one. A session
that changes nothing twice in a row stops the run (no endless loop).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from harness.project import Project
from harness.tasks import graph as g
from harness.tasks.model import Graph

PERMISSION_MODES = ("auto", "acceptEdits", "bypassPermissions")


@dataclass
class RunConfig:
    objective: str
    until: dt.datetime | None
    max_sessions: int
    permission_mode: str
    model: str | None
    session_timeout_s: int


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


def progress_mark(project: Project) -> str:
    graph_text = project.graph.read_text(encoding="utf-8")
    head = _git(project.root, "rev-parse", "HEAD")
    status = _git(project.root, "status", "--porcelain")
    return hashlib.sha256(f"{graph_text}\n{head}\n{status}".encode()).hexdigest()[:12]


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
    """One fresh `claude -p` session; returns its final `result` event (or an error)."""
    d = runs_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    transcript = d / f"{stamp}-s{session}.jsonl"
    argv = ["claude", "-p", prompt(cfg, session), "--output-format", "stream-json",
            "--verbose", "--permission-mode", cfg.permission_mode,
            "--name", f"harness:{project.config.name}:{session}"]
    if cfg.model:
        argv += ["--model", cfg.model]
    timeout = cfg.session_timeout_s
    if cfg.until:
        left = int((cfg.until - dt.datetime.now()).total_seconds()) + 15 * 60   # grace
        timeout = max(60, min(timeout, left))
    result: dict[str, object] = {"subtype": "no_result", "is_error": True}
    with transcript.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(argv, cwd=project.root, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        deadline = time.monotonic() + timeout
        assert proc.stdout is not None
        for line in proc.stdout:
            out.write(line)
            out.flush()
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "result":
                result = event
            if time.monotonic() > deadline:
                proc.terminate()
                result = {"subtype": "timeout", "is_error": True}
                break
        proc.wait()
    result["transcript"] = project.rel(transcript)
    return result


def run(project: Project, cfg: RunConfig) -> int:
    branch = ensure_branch(project)
    _log(project, f"run start: objective {cfg.objective}, branch {branch}, "
                  f"until {cfg.until or '-'}, at most {cfg.max_sessions} sessions, "
                  f"permission mode {cfg.permission_mode}")
    idle = 0
    for session in range(1, cfg.max_sessions + 1):
        if cfg.until and dt.datetime.now() >= cfg.until:
            _log(project, "stop: window over")
            return 0
        graph = g.load_graph(project)
        if (reason := why_stop(graph, cfg.objective)) is not None:
            _log(project, f"stop: {reason}")
            return 0
        before = progress_mark(project)
        head_before = _git(project.root, "rev-parse", "--short", "HEAD")
        _log(project, f"session {session}: start")
        result = run_session(project, cfg, session)
        commits = _git(project.root, "log", "--oneline", f"{head_before}..HEAD")
        cost = result.get("total_cost_usd")
        _log(project, f"session {session}: {result.get('subtype')}"
                      f"{' (error)' if result.get('is_error') else ''}, "
                      f"{result.get('num_turns', '?')} turns"
                      f"{f', ${cost:.2f}' if isinstance(cost, int | float) else ''}, "
                      f"{len(commits.splitlines())} commit(s); {result['transcript']}")
        for c in commits.splitlines():
            _log(project, f"  commit {c}")
        text = str(result.get("result", "")).lower()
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

