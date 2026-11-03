from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from harness import project as proj
from harness.memory import notes as mem
from harness.tasks import graph as g
from harness.tasks import ops
from harness.tasks.model import Graph, load
from tests.conftest import git


def write_graph(p: proj.Project, tasks: list[dict[str, Any]],
                objectives: list[dict[str, Any]] | None = None) -> Graph:
    data = {"version": 1,
            "objectives": objectives or [{"id": "o1", "goal": "demo objective"}],
            "tasks": tasks}
    p.graph.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return load(p.graph)


def task(tid: str, **kw: Any) -> dict[str, Any]:
    base = {"id": tid, "objective": "o1", "title": f"title {tid}", "goal": f"goal {tid}",
            "agent": "implementer", "files": [f"src/{tid}.py"]}
    return {**base, **kw}


def test_scaffolded_graph_is_clean(project: proj.Project) -> None:
    assert g.check(load(project.graph), project) == []


def test_check_reports_structural_errors(project: proj.Project) -> None:
    graph = write_graph(project, [
        task("a", depends_on=["b"]),
        task("b", depends_on=["a"]),
        task("c", agent="wizard", depends_on=["missing"], files=[]),
        task("d", status="done"),
        task("e", status="blocked", closure={"reason": "waiting"}),
        task("f", context=["D-999", "docs/memory/README.md#Nowhere"], tags=["color/red"]),
    ])
    errors = "\n".join(g.check(graph, project))
    assert "dependency cycle" in errors
    assert "c: unknown role 'wizard'" in errors
    assert "c: unknown dependency 'missing'" in errors
    assert "d: done without a closure" in errors
    assert "d: done without results" in errors
    assert "e: blocked without closure.blocked_on" in errors
    assert "f: reference not found 'D-999'" in errors
    assert "f: reference not found 'docs/memory/README.md#Nowhere'" in errors
    assert "f: tag namespace color/ not declared" in errors


def test_role_without_files_is_reported(project: proj.Project) -> None:
    graph = write_graph(project, [task("a", files=[]), task("r", agent="reviewer", files=[])])
    errors = g.check(graph, project)
    assert errors == ["a: no files declared (needed to run tasks in parallel)"]


def test_ready_and_batches(project: proj.Project) -> None:
    graph = write_graph(project, [
        task("a", priority=1),
        task("b", files=["src/a.py"]),             # clashes with a
        task("c", files=["docs/c.md"]),
        task("d", depends_on=["a"]),
        task("gpu1", files=["x"], resources={"gpu": True}),
        task("gpu2", files=["y"], resources={"gpu": True}),
    ])
    assert [t.id for t in g.ready(graph)] == ["a", "b", "c", "gpu1", "gpu2"]
    lots = [[t.id for t in lot] for lot in g.batches(g.ready(graph), max_parallel=3)]
    assert lots[0] == ["a", "c", "gpu1"]
    assert "b" not in lots[0] and "gpu2" not in lots[0]       # file clash, one heavy job
    assert g.layers(graph) == [["a", "b", "c", "gpu1", "gpu2"], ["d"]]


def test_busy_waits_on_running_clash(project: proj.Project) -> None:
    graph = write_graph(project, [task("a", status="in_progress"),
                                  task("b", files=["src/a.py"]), task("c")])
    free, waiting = g.busy(graph, g.ready(graph))
    assert [t.id for t in free] == ["c"]
    assert [(t.id, r.id) for t, r in waiting] == [("b", "a")]


def test_context_includes_notes_and_digest(project: proj.Project) -> None:
    d = mem.new_note(project.memory, "decision", "Use a canvas", tags=["area/ui"])
    mem.new_note(project.memory, "pitfall", "Canvas blurs on HiDPI", tags=["area/ui/canvas"],
                 applies_when="drawing pixels")
    write_graph(project, [task("a", context=["D-001"], tags=["area/ui"],
                               success=["it renders"], validation=["true"])])
    text = ops.context(load(project.graph), project, "a")
    assert "### D-001 · Use a canvas" in text
    assert str(d.relative_to(project.root)) in text
    assert "P-001 [pitfall, wip] Canvas blurs on HiDPI (when: drawing pixels)" in text
    assert "- it renders" in text
    assert "D-001 [decision" not in text           # listed notes are not repeated in the digest


def test_verify_fresh_and_close_commits_the_task(project: proj.Project) -> None:
    write_graph(project, [task("a", files=["src/a.py"], validation=["test -f src/a.py"])])
    (project.root / "src").mkdir()
    (project.root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    gate = ops.verify(load(project.graph), project, "a")
    assert gate.passed and gate.tree
    assert ops.fresh(load(project.graph).task("a"), project)[0]
    stray = project.root / "unrelated.txt"
    stray.write_text("changed after the gate\n", encoding="utf-8")
    assert ops.fresh(load(project.graph).task("a"), project)[0] is False   # any code change
    stray.unlink()
    assert ops.fresh(load(project.graph).task("a"), project)[0]
    mem.new_note(project.memory, "pitfall", "Memory writes do not stale a gate")
    assert ops.fresh(load(project.graph).task("a"), project)[0]

    message = ops.close(project, "a", "done", results="x is one")
    assert "committed" in message, message
    assert git(project.root, "status", "--porcelain") == ""
    log = git(project.root, "log", "-1", "--format=%B")
    assert log.startswith("a: title a\n\nx is one")
    assert "Co-Authored-By: Claude" in log
    shown = git(project.root, "show", "--name-only", "--format=", "HEAD").split()
    assert "src/a.py" in shown and "docs/tasks/graph.yaml" in shown
    assert any(s.startswith("docs/memory/pitfalls/P-001") for s in shown)
    closed = load(project.graph).task("a")
    assert closed.status == "done" and closed.closure and closed.closure.evidence == gate.log
    assert g.check(load(project.graph), project) == []


def test_close_refuses_stale_gate_and_protected_branch(project: proj.Project) -> None:
    write_graph(project, [task("a", validation=["true"])])
    with pytest.raises(SystemExit, match="rerun the gate"):
        ops.close(project, "a", "done", results="r")
    git(project.root, "switch", "-q", "main")
    ops.verify(load(project.graph), project, "a")
    message = ops.close(project, "a", "done", results="r")
    assert "NOT committed: main is protected" in message


def test_close_blocked_needs_blocked_on(project: proj.Project) -> None:
    write_graph(project, [task("a")])
    with pytest.raises(SystemExit, match="blocked-on"):
        ops.close(project, "a", "blocked")
    assert ops.close(project, "a", "blocked", blocked_on="external:api key").startswith(
        "a: blocked, committed")
    t = load(project.graph).task("a")
    assert t.status == "blocked" and t.attempts[-1].outcome == "failure"


def test_last_round_changes_with_followup_closes(project: proj.Project) -> None:
    write_graph(project, [task("a", files=["src/a.py"], validation=["true"],
                               review_required=True)])
    assert ops.start(project, "a") == "a: in_progress"
    (project.root / "src").mkdir()
    (project.root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    ops.verify(load(project.graph), project, "a")
    review = project.reviews / "a-1.md"
    review.write_text("changes, nothing blocking\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="not in the graph"):
        ops.record_review(project, "a", "docs/reviews/a-1.md", "changes", followup="a-rest")
    ops.record_review(project, "a", "docs/reviews/a-1.md", "changes")
    with pytest.raises(SystemExit, match="review required and not passed"):
        ops.close(project, "a", "done", results="r")

    data = yaml.safe_load(project.graph.read_text())
    data["tasks"].append(task("a-rest", files=["src/a.py"], depends_on=["a"]))
    project.graph.write_text(yaml.safe_dump(data, sort_keys=False))
    ops.record_review(project, "a", "docs/reviews/a-1.md", "changes", followup="a-rest")
    assert load(project.graph).task("a").status == "review"
    message = ops.close(project, "a", "done", results="r")
    assert "committed" in message, message
    assert g.check(load(project.graph), project) == []
    assert "follow-up a-rest" in git(project.root, "log", "-1", "--format=%B")


def test_blocked_on_owner_commits_work_and_answer_reopens(project: proj.Project) -> None:
    write_graph(project, [task("a", files=["src/a.py"])])
    (project.root / "src").mkdir()
    (project.root / "src" / "a.py").write_text("half done\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="--question"):
        ops.close(project, "a", "blocked", blocked_on="owner")
    message = ops.close(project, "a", "blocked", blocked_on="owner",
                        question="Bubble sort on 128x128 takes 4e8 ops: shrink the image?")
    assert "committed" in message, message
    assert git(project.root, "log", "-1", "--format=%s").startswith("a [blocked]: title a")
    assert git(project.root, "status", "--porcelain") == ""
    assert g.check(load(project.graph), project) == []
    assert ops.answer(project, "a", "yes, 64x64") == "a: answered, back to todo"
    t = load(project.graph).task("a")
    assert t.status == "todo" and t.owner_gate and t.owner_gate.answer == "yes, 64x64"
    assert "- A: yes, 64x64" in ops.context(load(project.graph), project, "a")


def test_attempt_and_start_rules(project: proj.Project) -> None:
    write_graph(project, [task("a"), task("b", depends_on=["a"])])
    with pytest.raises(SystemExit, match="dependencies not produced"):
        ops.start(project, "b")
    ops.start(project, "a")
    assert ops.record_attempt(project, "a", "failure", "tests red") == \
        "a: failure recorded, now failed"
    ops.start(project, "a")                          # a failed task can be retried
    with pytest.raises(SystemExit, match="outcome is"):
        ops.record_attempt(project, "a", "success", "no")


def test_close_pushes_work_branch_when_enabled(project: proj.Project, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(project.root, "remote", "add", "origin", str(remote))
    config = project.root / ".harness" / "project.yaml"
    config.write_text(config.read_text().replace("push: never", "push: work-branch"))
    p = proj.load(project.root)
    write_graph(p, [task("a", files=["src/a.py"], validation=["true"])])
    (p.root / "src").mkdir()
    (p.root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(p.root, "add", ".harness/project.yaml")
    git(p.root, "commit", "-q", "-m", "push on")
    ops.verify(load(p.graph), p, "a")
    message = ops.close(p, "a", "done", results="r")
    assert "pushed to origin/harness/demo/2026-10-21" in message, message
    assert git(remote, "log", "-1", "--format=%s", "harness/demo/2026-10-21").strip() == \
        "a: title a"
    assert git(remote, "branch", "--list", "main").strip() == ""      # main never pushed


def test_dash_board_and_owner_flag(project: proj.Project) -> None:
    from harness import dash, runner

    write_graph(project, [task("a"), task("b", depends_on=["a"]), task("c", files=["c"])])
    ops.start(project, "a")
    ops.close(project, "c", "blocked", blocked_on="owner", question="Which image?")
    text = dash.board(project, width=46)
    assert "o1  0/3 done" in text
    assert " ▶ a" in text and "implem" in text and "0m" in text
    assert " · b" in text and "← a" in text
    assert " ⚑ c" in text and "⚑ 1 question(s) for you" in text
    assert "harness task answer c" in text
    assert "⚑ 1 for you" in runner.statusline(project)
