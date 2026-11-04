"""Operations on one task: targeted context, verification gate, freshness and closure."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import os
import platform
import re
import subprocess
from pathlib import Path

from harness import compute
from harness import visibility as vis
from harness.memory import notes as mem
from harness.project import Project
from harness.tasks import graph as g
from harness.tasks.model import Attempt, Closure, Gate, Graph, OwnerGate, Review, Task, update

MAX_REF_CHARS = 4000            # longer references are cut: the context stays targeted
# orchestration writes change at every gate: they are not part of the verified state
NOT_CODE = ("docs/tasks", "docs/reviews", "docs/memory", ".harness")


# --- context ----------------------------------------------------------------------------------

def _section(text: str, start: int) -> str:
    """From the heading at `start` to the next heading of the same or a higher level."""
    line_end = text.find("\n", start)
    line_end = len(text) if line_end < 0 else line_end
    level = len(text[start:line_end]) - len(text[start:line_end].lstrip("#"))
    m = re.compile(rf"^#{{1,{level}}} ", re.M).search(text, line_end + 1)
    return text[start:m.start() if m else len(text)].strip()


def resolve(project: Project, ref: str) -> str:
    """Text of a reference: a memory note, a document section (`path#heading start`) or a
    whole document, cut beyond the limit."""
    if mem.ID.match(ref):
        note = mem.find(project.memory, ref)
        if note is None:
            return f"[{ref}: note not found]"
        where = project.rel(note.path)
        text = f"### {note.meta.id} · {note.meta.title} ({note.meta.stage}, {where})\n\n" \
               f"{note.body.strip()}"
    else:
        path, _, title = ref.partition("#")
        full = (project.root / path).read_text(encoding="utf-8")
        text = full
        if title:
            m = re.search(rf"^#+ +(?:[\d.]+ +)?{re.escape(title)}", full, re.M | re.I)
            text = _section(full, m.start()) if m else full
    if len(text) > MAX_REF_CHARS:
        text = text[:MAX_REF_CHARS] + f"\n[… cut: read {ref.split('#')[0]} if needed]"
    return text


def context(graph: Graph, project: Project, task_id: str) -> str:
    """Brief of an agent: its task, what its dependencies hand over, the references chosen for
    it and the digest of the memory notes under its tags. Nothing else."""
    t = graph.task(task_id)
    objective = graph.objective(t.objective)
    lines = [f"# Task `{t.id}`: {t.title}", "",
             f"Objective ({objective.id}): {objective.goal}", "",
             f"**Goal**: {t.goal}", ""]
    if t.description:
        lines += [t.description.strip(), ""]
    meta = [f"role: {t.agent}", f"priority: {t.priority}"]
    if t.resources.gpu or t.resources.cpus:
        meta.append(f"compute: gpu={t.resources.gpu}, cpus={t.resources.cpus}")
    lines += ["- " + " · ".join(meta)]

    def bullets(title: str, items: list[str]) -> None:
        if items:
            lines.extend(["", f"## {title}", "", *[f"- {i}" for i in items]])

    bullets("Success criteria", t.success)
    bullets("Failure criteria (stop and report)", t.failure)
    bullets("Files (the only files to modify)", t.files)
    bullets("Validation (must pass: `harness task verify` reruns it)",
            [f"`{c}`" for c in t.validation])
    deps = [graph.task(d) for d in t.depends_on]
    if any(d.handoff or d.results for d in deps):
        lines += ["", "## Handed over by previous tasks"]
        for d in deps:
            if d.handoff or d.results:
                lines += ["", f"### `{d.id}` ({d.status})", "", (d.handoff or d.results).strip()]
    if t.attempts:
        lines += ["", "## Previous attempts (do not repeat them)", ""]
        lines += [f"- {a.date} · {a.agent} · {a.outcome}: {a.summary}" for a in t.attempts]
    if t.reviews:
        lines += ["", "## Previous reviews", ""]
        lines += [f"- {r.file}: {r.verdict}" for r in t.reviews]
    if t.owner_gate and t.owner_gate.answer:
        lines += ["", "## Owner answer", "", f"- Q: {t.owner_gate.question}",
                  f"- A: {t.owner_gate.answer}"]
    if t.context:
        lines += ["", "## References chosen for this task"]
        for ref in t.context:
            lines += ["", resolve(project, ref)] if mem.ID.match(ref) \
                else ["", f"### {ref}", "", resolve(project, ref)]
    if t.tags:
        notes, _ = mem.load_notes(project.memory)
        listed = set(t.context)
        others = [n for n in mem.select(notes, tags=t.tags) if n.meta.id not in listed]
        if others:
            lines += ["", f"## Other memory notes under {', '.join(t.tags)} "
                      "(read one with `harness mem show <id>` if it applies)", "",
                      mem.digest(others)]
    lines += ["", "## Always", "",
              "- Common rules: `AGENTS.md`; project state: `docs/memory/state.md`.",
              "- Never `git commit`, `git push`, branch or history rewrite: the orchestrator "
              "closes and commits the task.",
              "- End with the output format of your role (`.claude/agents/<role>.md`)."]
    return "\n".join(lines) + "\n"


# --- verification -----------------------------------------------------------------------------

def tree_fingerprint(root: Path) -> str:
    """Hash of the code state: tracked changes and untracked files, outside orchestration
    writes (graph, reviews, memory), which change at every gate."""
    skip = [f":(exclude){p}" for p in NOT_CODE]
    try:
        head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=root,
                              capture_output=True, check=False).stdout.strip()
        base = ["git", "diff", "HEAD"] if head else ["git", "diff", "--cached"]
        diff = subprocess.run([*base, "--", ".", *skip], cwd=root,
                              capture_output=True, check=True).stdout
        names = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z", "--",
                                ".", *skip], cwd=root, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return ""
    h = hashlib.sha256(head + b"\n" + diff)
    for name in sorted(n for n in names.decode().split("\0") if n):
        h.update(name.encode())
        with contextlib.suppress(OSError):
            h.update(hashlib.sha256((root / name).read_bytes()).digest())
    return h.hexdigest()[:12]


def _env(project: Project) -> dict[str, str]:
    prepend = [str((project.root / os.path.expanduser(p)).resolve())
               for p in project.config.path_prepend]
    return {**os.environ, "PATH": os.pathsep.join([*prepend, os.environ.get("PATH", "")])}


def verify(graph: Graph, project: Project, task_id: str, timeout_s: int = 3600) -> Gate:
    """Run the task's validation commands from the root, under the compute limit, and keep the
    log. The gate is recorded in the graph under its lock."""
    t = graph.task(task_id)
    if not t.validation:
        raise SystemExit(f"{task_id}: no validation commands")
    project.gates.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now()
    log = project.gates / f"{task_id}-{now:%Y%m%d-%H%M%S-%f}.log"
    tree = tree_fingerprint(project.root)          # verified state: taken before the commands
    failed: list[str] = []
    with log.open("w", encoding="utf-8") as f:
        for cmd in t.validation:
            f.write(f"$ {cmd}\n")
            f.flush()
            argv, env = compute.limited(["bash", "-c", cmd], _env(project),
                                        project.config.compute.free_cpus)
            try:
                code = subprocess.run(argv, cwd=project.root, stdout=f, stderr=subprocess.STDOUT,
                                      timeout=timeout_s, check=False, env=env).returncode
            except subprocess.TimeoutExpired:
                code = -1
                f.write(f"[timeout: {timeout_s} s]\n")
            f.write(f"[exit {code}]\n\n")
            f.flush()
            print(f"{'ok  ' if code == 0 else 'FAIL'}  {cmd}")
            if code != 0:
                failed.append(cmd)
    gate = Gate(date=now.replace(microsecond=0), passed=not failed, log=project.rel(log),
                failed=failed, commands=g.commands_sha(t.validation), tree=tree,
                host=platform.node())
    update(project.graph, lambda gr: gr.task(task_id).gates.append(gate))
    return gate


def fresh(t: Task, project: Project) -> tuple[bool, str]:
    last = t.gates[-1] if t.gates else None
    current = tree_fingerprint(project.root)
    ok = bool(last and last.passed and last.tree == current
              and last.commands == g.commands_sha(t.validation))
    seen = last.tree if last else "-"
    return ok, ("gate is fresh" if ok
                else f"rerun the gate (gate on {seen}, code now {current})")


# --- closure ----------------------------------------------------------------------------------

def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def close(project: Project, task_id: str, status: str, *, results: str = "", handoff: str = "",
          evidence: str = "", blocked_on: str = "", handed_off_to: str = "", reason: str = "",
          question: str = "", kind: str = "challenge", agent: str = "orchestrator",
          commit: bool = True) -> str:
    """Close a task (done, dropped, blocked) with its closure; for `done`, only on a fresh
    passed gate and a passed review when required. Under the per-task git policy the task is
    committed alone (its files, the graph, memory notes, reviews): a done task as finished
    work, a blocked one marked `[blocked]`, so the working tree stays clean for the next task
    and the owner sees everything in the branch."""
    graph = g.load_graph(project)
    t = graph.task(task_id)
    if status == "done":
        if t.validation:
            ok, why = fresh(t, project)
            if not ok:
                raise SystemExit(f"{task_id}: {why}: `harness task verify {task_id}`")
        if t.review_required and not g.review_passed(t, graph):
            raise SystemExit(f"{task_id}: review required and not passed (accept, or a last "
                             "`changes` round with a follow-up task: `harness task review`)")
        if not (results or t.results):
            raise SystemExit(f"{task_id}: --results is required to close as done")
        evidence = evidence or (t.gates[-1].log if t.gates else "")
        if not evidence:
            raise SystemExit(f"{task_id}: no gate: give --evidence")
    if status == "blocked":
        if not blocked_on:
            raise SystemExit(f"{task_id}: --blocked-on is required (owner:<question> or "
                             "external:<thing>)")
        if blocked_on.startswith("owner") and not question:
            raise SystemExit(f"{task_id}: blocked on the owner: --question is required")
    closure = Closure(evidence=evidence, blocked_on=blocked_on, handed_off_to=handed_off_to,
                      reason=reason)

    def change(gr: Graph) -> None:
        task = gr.task(task_id)
        task.status = status  # type: ignore[assignment]
        task.closure = closure
        task.closed = dt.datetime.now().replace(microsecond=0)
        if results:
            task.results = results
        if handoff:
            task.handoff = handoff
        if question:
            task.owner_gate = OwnerGate(kind=kind, question=question)  # type: ignore[arg-type]
        outcome = {"done": "success", "dropped": "abandoned", "blocked": "failure"}[status]
        summary = (results or reason or blocked_on or handed_off_to or status).splitlines()[0]
        task.attempts.append(Attempt(date=dt.date.today(), agent=agent,
                                     outcome=outcome,  # type: ignore[arg-type]
                                     summary=summary))

    graph = update(project.graph, change)
    _warn(graph, project, task_id)
    if status == "dropped" or not commit or project.config.git.commit != "per-task":
        return f"{task_id}: {status}"
    return _commit(project, graph.task(task_id))


def _warn(graph: Graph, project: Project, task_id: str) -> None:
    mine = [e for e in g.check(graph, project) if e.startswith(f"{task_id}:")]
    if mine:
        print("warning: the graph check reports for this task:\n- " + "\n- ".join(mine))


def start(project: Project, task_id: str) -> str:
    """Mark a ready task in progress (the orchestrator, before delegating it)."""
    graph = g.load_graph(project)
    t = graph.task(task_id)
    if t.status not in ("todo", "failed"):
        raise SystemExit(f"{task_id}: is {t.status}, not todo or failed")
    done = {u.id for u in graph.tasks if u.status in ("done", "review")}
    missing = [d for d in t.depends_on if d not in done]
    if missing:
        raise SystemExit(f"{task_id}: dependencies not produced yet: {', '.join(missing)}")

    def change(gr: Graph) -> None:
        task = gr.task(task_id)
        task.status = "in_progress"
        task.started = task.started or dt.datetime.now().replace(microsecond=0)

    update(project.graph, change)
    return f"{task_id}: in_progress"


def record_review(project: Project, task_id: str, file: str, verdict: str,
                  followup: str = "") -> str:
    """Record a review report (already written under docs/reviews/)."""
    if not file.startswith("docs/reviews/") or not (project.root / file).is_file():
        raise SystemExit(f"{file}: write the report under docs/reviews/ first")
    if followup and verdict != "changes":
        raise SystemExit("--followup only applies to a `changes` verdict")

    def change(gr: Graph) -> None:
        if followup and followup not in {u.id for u in gr.tasks}:
            raise SystemExit(f"follow-up task {followup!r} is not in the graph: add it first")
        task = gr.task(task_id)
        task.reviews.append(Review(file=file, verdict=verdict,  # type: ignore[arg-type]
                                   followup=followup))
        if task.status == "in_progress":
            task.status = "review"

    graph = update(project.graph, change)
    _warn(graph, project, task_id)
    return f"{task_id}: review {verdict} recorded ({len(graph.task(task_id).reviews)} round(s))"


def record_attempt(project: Project, task_id: str, outcome: str, summary: str,
                   agent: str = "orchestrator") -> str:
    """Record a failed attempt (back to `failed`) or a replan (back to `todo`)."""
    status = {"failure": "failed", "replan": "todo", "abandoned": "todo"}.get(outcome)
    if status is None:
        raise SystemExit("outcome is failure, replan or abandoned (success: harness task close)")

    def change(gr: Graph) -> None:
        task = gr.task(task_id)
        task.attempts.append(Attempt(date=dt.date.today(), agent=agent,
                                     outcome=outcome,  # type: ignore[arg-type]
                                     summary=summary))
        task.status = status  # type: ignore[assignment]

    graph = update(project.graph, change)
    _warn(graph, project, task_id)
    return f"{task_id}: {outcome} recorded, now {status}"


def answer(project: Project, task_id: str, text: str) -> str:
    """The owner answers a task's question: the task goes back to `todo`."""
    def change(gr: Graph) -> None:
        task = gr.task(task_id)
        if task.owner_gate is None:
            raise SystemExit(f"{task_id}: no owner question")
        task.owner_gate.answer = text
        if task.status == "blocked":
            task.status = "todo"
            task.closure = None

    update(project.graph, change)
    return f"{task_id}: answered, back to todo"


def _commit(project: Project, t: Task) -> str:
    """Commit the task alone. Paths the visibility mode hides (graph, memory, reviews, agent
    tooling under `private`) go to the sidecar repository, after the project commit; the
    project commit message then carries only the title and results, the sidecar one the
    full record (task id, gate, review)."""
    root = project.root
    mode = project.config.git.visibility
    label = "done" if t.status == "done" else t.status
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch in project.config.git.protected:
        return (f"{t.id}: {label}, NOT committed: {branch} is protected; commit from a work "
                "branch (git switch -c harness/<project>/<date>)")
    candidates = [*t.files, project.rel(project.graph), project.rel(project.memory),
                  project.rel(project.reviews)]
    shown = [p for p in candidates if not vis.is_hidden(p, mode)]
    hidden = [p for p in candidates if vis.is_hidden(p, mode)]
    tracked = set(_git(root, "ls-files").stdout.splitlines())
    paths = [p for p in shown
             if (root / p).exists() or any(f == p or f.startswith(p.rstrip("/") + "/")
                                           for f in tracked)]

    gate = t.gates[-1] if t.gates else None
    if t.status == "done":
        subject = f"{t.id}: {t.title}"
        body = [t.results.strip(), ""]
    else:
        subject = f"{t.id} [blocked]: {t.title}"
        why = t.owner_gate.question if t.owner_gate else ""
        body = [f"Blocked on {t.closure.blocked_on if t.closure else '?'}.", why, ""]
    if gate:
        body.append(f"Gate: {gate.log} ({'passed' if gate.passed else 'failed'}, "
                    f"tree {gate.tree})")
    if t.reviews:
        last = t.reviews[-1]
        follow = f", follow-up {last.followup}" if last.followup else ""
        body.append(f"Review: {last.file} ({last.verdict}{follow})")
    full = subject + "\n\n" + "\n".join(b for b in body if b is not None).strip() + "\n"
    if hidden:      # the project history shows the work, not the agentic record
        message = (t.title if t.status == "done" else f"[blocked] {t.title}") + "\n\n" + (
            t.results.strip() if t.status == "done" else "") + "\n"
        message = message.rstrip("\n") + "\n"
    else:
        message = full
    if project.config.git.trailer:
        message += f"\n{project.config.git.trailer}\n"

    sha = ""
    if paths:
        add = _git(root, "add", "-A", "--", *paths)
        if add.returncode != 0:
            return f"{t.id}: {label}, NOT committed: git add failed: {add.stderr.strip()}"
        if _git(root, "diff", "--cached", "--name-only", "--", *paths).stdout.strip():
            done = _git(root, "commit", "-q", "-m", message, "--", *paths)
            if done.returncode != 0:
                return (f"{t.id}: {label}, NOT committed: "
                        f"{done.stderr.strip() or done.stdout.strip()}")
            sha = _git(root, "rev-parse", "--short", "HEAD").stdout.strip()
    side = ""
    side_error = ""
    if hidden:
        vis.ensure_sidecar(root)
        head = sha or _git(root, "rev-parse", "--short", "HEAD").stdout.strip() or "-"
        try:
            side = vis.sidecar_commit(root, hidden, full + f"\nProject: {head}\n")
        except RuntimeError as e:
            side_error = str(e)
    if not sha and not side:
        if side_error:
            return f"{t.id}: {label}, NOT committed: sidecar commit failed: {side_error}"
        return f"{t.id}: {label}, nothing to commit"
    parts = [f"committed {sha} on {branch}"] if sha else ["no project change"]
    if side:
        parts.append(f"sidecar {side}")
    if side_error:
        parts.append(f"sidecar commit FAILED (graph/memory not versioned yet, still on disk): "
                     f"{side_error}")
    result = f"{t.id}: {label}, " + "; ".join(parts)
    if sha and project.config.git.push == "work-branch":
        result += "; " + push_work_branch(project, branch)
    return result


def push_work_branch(project: Project, branch: str) -> str:
    """Push the work branch (with its upstream). A failure is reported, never fatal: the
    commit stays local and the next close pushes it."""
    git = project.config.git
    if branch in git.protected or branch == "HEAD":
        return f"not pushed: {branch} is protected"
    try:
        done = subprocess.run(["git", "push", "-q", "-u", git.remote, branch], cwd=project.root,
                              capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        return "push timed out (commit kept locally)"
    if done.returncode != 0:
        return f"push failed (commit kept locally): {done.stderr.strip().splitlines()[-1:]}"
    return f"pushed to {git.remote}/{branch}"
