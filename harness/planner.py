"""`harness objective`: plan a new objective without opening Claude Code, keeping the owner's
approval. A planning session writes a proposal file (objective + tasks + questions); Harness
checks it against the graph; it enters the graph only when the owner approves it.

Proposals live in `.harness/proposals/<id>.yaml` (local, not committed).
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from harness import runner, visibility
from harness.project import Project
from harness.tasks import graph as g
from harness.tasks.model import Graph, Objective, Task, update

MAX_TRIES = 2       # a proposal that fails the checks gets one retry with the errors


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: Objective
    tasks: list[Task]
    questions: list[str] = Field(default_factory=list)     # each with the recommended default
    summary: str = ""


def proposals_dir(project: Project) -> Path:
    return project.root / ".harness" / "proposals"


def slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:4]) or "objective"


def planning_prompt(project: Project, goal: str, objective_id: str, path: Path,
                    previous: str = "", feedback: str = "", errors: str = "") -> str:
    rel = project.rel(path)
    parts = [
        f"You are the planner of this project. The owner wants a new objective (id "
        f"`{objective_id}`):\n\n{goal}\n",
        "This is a PLANNING-ONLY, unattended session: nobody answers questions.",
        "1. Read `AGENTS.md`, `docs/memory/state.md`, `docs/agents/orchestration.md` (sections "
        "Orchestrator protocol, step 2, and Graph format), `docs/tasks/graph.yaml`, the README, "
        "and what the code looks like (`git ls-files`, key files only). "
        "`harness mem digest` lists the memory notes.",
        "2. Design the breakdown: tasks that fit one agent session each, with checkable "
        "success criteria, failure criteria, the files each task writes (no two parallel tasks "
        "share a file), dependencies, context references, tags and validation commands that "
        "really exist in this project. Reuse what exists; keep it as small as the goal allows.",
        f"3. Write ONLY the file `{rel}` (YAML) with this shape, and modify nothing else:\n"
        "```yaml\n"
        f"objective: {{id: {objective_id}, goal: <one sentence>, success: [...], stop: [...]}}\n"
        "tasks: [<tasks in the graph format, status omitted>]\n"
        "questions: [<a decision that belongs to the owner, each ending with "
        "'(default: <your recommendation>)'>]\n"
        "summary: <5 lines for the owner: approach, main risks, rough size>\n"
        "```",
        "Task ids must not collide with existing ones; each task's `objective` is "
        f"`{objective_id}`. Do not start any task, do not commit, do not edit the graph.",
        "4. End with a 3-line summary.",
    ]
    if previous:
        parts.append(f"Your previous proposal is in `{rel}`; revise it.")
    if feedback:
        parts.append(f"The owner's feedback on it:\n\n{feedback}\n")
    if errors:
        parts.append("YOUR PREVIOUS PROPOSAL WAS REJECTED by the checks; fix exactly these:\n"
                     + errors)
    return "\n\n".join(parts)


def load(path: Path) -> Proposal:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Proposal.model_validate(data)


def check(project: Project, proposal: Proposal) -> list[str]:
    """Errors of the graph once the proposal is merged in (only those it causes)."""
    graph = g.load_graph(project)
    errors: list[str] = []
    if proposal.objective.id in {o.id for o in graph.objectives}:
        errors.append(f"objective id {proposal.objective.id!r} already exists")
    known = {t.id for t in graph.tasks}
    errors += [f"task id {t.id!r} already exists" for t in proposal.tasks if t.id in known]
    errors += [f"{t.id}: objective must be {proposal.objective.id!r}"
               for t in proposal.tasks if t.objective != proposal.objective.id]
    errors += [f"{t.id}: a new task starts as todo" for t in proposal.tasks
               if t.status != "todo" or t.attempts or t.gates or t.reviews]
    if errors:
        return errors
    before = set(g.check(graph, project))
    merged = merge(graph, proposal)
    return [e for e in g.check(merged, project) if e not in before]


def merge(graph: Graph, proposal: Proposal) -> Graph:
    merged = graph.model_copy(deep=True)
    merged.objectives.append(proposal.objective.model_copy(update={"status": "active"}))
    merged.tasks.extend(proposal.tasks)
    return merged


def plan(project: Project, goal: str, objective_id: str | None = None, feedback: str = "",
         permission_mode: str = "auto", model: str | None = None) -> tuple[Path, list[str]]:
    """Run the planning session (one retry when the checks fail); returns the proposal path
    and the remaining errors (empty: ready for approval)."""
    d = proposals_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    objective_id = objective_id or slug(goal)
    path = d / f"{objective_id}.yaml"
    goal_file = d / f"{objective_id}.goal.md"
    if feedback and goal_file.is_file():
        goal = goal_file.read_text(encoding="utf-8")
    goal_file.write_text(goal, encoding="utf-8")
    previous = path.read_text(encoding="utf-8") if path.is_file() and feedback else ""
    before = _changes(project)
    errors: list[str] = []
    for attempt in range(1, MAX_TRIES + 1):
        text = planning_prompt(project, goal, objective_id, path, previous, feedback,
                               "\n".join(f"- {e}" for e in errors))
        result = runner.claude_session(project, text, f"plan-{objective_id}-{attempt}",
                                       permission_mode, model, 30 * 60)
        if not path.is_file():
            errors = [f"the session ended ({result.get('subtype')}) without writing "
                      f"{project.rel(path)}"]
        else:
            try:
                errors = check(project, load(path))
            except (ValidationError, yaml.YAMLError) as e:
                errors = [f"invalid proposal: {e}"]
        if not errors:
            break
        previous = path.read_text(encoding="utf-8") if path.is_file() else ""
    stray = sorted(_changes(project) - before)
    if stray:
        errors.append("the planning session modified files it should not have: "
                      + ", ".join(stray) + " (check with git diff)")
    return path, errors


def _changes(project: Project) -> set[str]:
    out = subprocess.run(["git", "status", "--porcelain"], cwd=project.root,
                         capture_output=True, text=True, check=False).stdout
    side = visibility.sidecar_mark(project.root).partition("\n")[2]    # hidden paths
    return {ln[3:] for ln in (out + side).splitlines() if not ln[3:].startswith(".harness/")}


def show(path: Path) -> str:
    p = load(path)
    o = p.objective
    lines = [f"Objective {o.id}: {o.goal}", ""]
    if p.summary:
        lines += [p.summary.strip(), ""]
    lines += ["Success:", *[f"  - {s}" for s in o.success]]
    if o.stop:
        lines += ["Stop if:", *[f"  - {s}" for s in o.stop]]
    lines += ["", f"Tasks ({len(p.tasks)}):"]
    for t in p.tasks:
        deps = f"  <- {', '.join(t.depends_on)}" if t.depends_on else ""
        extra = " [review]" if t.review_required else ""
        extra += " [gpu]" if t.resources.gpu else ""
        lines.append(f"  {t.id:<24} {t.agent:<12} {t.title}{deps}{extra}")
        for s in t.success:
            lines.append(f"      ✓ {s}")
    if p.questions:
        lines += ["", "Questions for you (answer with `harness objective revise`, or approve to "
                  "take the defaults):", *[f"  ? {q}" for q in p.questions]]
    return "\n".join(lines)


def approve(project: Project, objective_id: str) -> str:
    """Merge the proposal into the graph and commit the plan on the work branch."""
    path = proposals_dir(project) / f"{objective_id}.yaml"
    if not path.is_file():
        raise SystemExit(f"no proposal {objective_id}: `harness objective new` first")
    proposal = load(path)
    errors = check(project, proposal)
    if errors:
        raise SystemExit("the proposal does not pass the checks:\n- " + "\n- ".join(errors))
    branch = runner.ensure_branch(project)

    def change(graph: Graph) -> None:
        merged = merge(graph, proposal)
        graph.objectives[:] = merged.objectives
        graph.tasks[:] = merged.tasks

    update(project.graph, change)
    if proposal.questions:
        note = ("\n\nOwner approved the defaults of: " + "; ".join(proposal.questions))
    else:
        note = ""
    message = (f"plan {objective_id}: {proposal.objective.goal}\n\n"
               f"{len(proposal.tasks)} tasks, approved by the owner on "
               f"{dt.date.today().isoformat()}.{note}\n")
    if project.config.git.trailer:
        message += f"\n{project.config.git.trailer}\n"
    rel = project.rel(project.graph)
    done = subprocess.run(["git", "commit", "-q", "-m", message, "--", rel], cwd=project.root,
                          capture_output=True, text=True, check=False)
    out = f"objective {objective_id} added ({len(proposal.tasks)} tasks) on {branch}"
    if done.returncode != 0:
        return out + f"; NOT committed: {done.stderr.strip() or done.stdout.strip()}"
    path.rename(path.with_suffix(".approved.yaml"))
    if project.config.git.push == "work-branch":
        from harness.tasks.ops import push_work_branch
        out += "; " + push_work_branch(project, branch)
    return out + f"; run it: harness run --objective {objective_id} --until HH:MM"

