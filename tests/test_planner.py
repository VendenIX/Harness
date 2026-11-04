from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from harness import planner
from harness import project as proj
from harness.tasks.model import load
from tests.conftest import git
from tests.test_runner import fake_claude

PROPOSAL = {
    "objective": {"id": "sorts", "goal": "More sorts", "success": ["heap sort replays"]},
    "tasks": [{"id": "heap", "objective": "sorts", "title": "Heap sort", "goal": "heap",
               "agent": "implementer", "files": ["src/heap.ts"], "validation": ["true"]}],
    "questions": [],
    "summary": "One task.",
}


def writer(proposal: dict[str, object], extra: str = "") -> str:
    text = yaml.safe_dump(proposal).replace("'", "'\"'\"'")
    return (f"mkdir -p .harness/proposals && printf '%s' '{text}' > "
            f".harness/proposals/sorts.yaml\n{extra}"
            "echo '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false}'\n")


@pytest.fixture
def path_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    def install(script: str) -> None:
        fake_claude(tmp_path / "bin", script)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return install


def test_plan_show_approve(project: proj.Project, path_with) -> None:  # type: ignore[no-untyped-def]
    path_with(writer(PROPOSAL))
    path, errors = planner.plan(project, "add heap sort", "sorts")
    assert errors == [] and path.name == "sorts.yaml"
    assert "heap                     implementer  Heap sort" in planner.show(path)
    assert load(project.graph).objectives == []            # nothing merged before approval
    out = planner.approve(project, "sorts")
    assert "objective sorts added (1 tasks)" in out
    graph = load(project.graph)
    assert [o.id for o in graph.objectives] == ["sorts"] and graph.task("heap").status == "todo"
    assert git(project.root, "log", "-1", "--format=%s").startswith("plan sorts: More sorts")
    assert (path.parent / "sorts.approved.yaml").is_file()


def test_bad_proposal_gets_one_retry_with_errors(project: proj.Project,
                                                 path_with) -> None:  # type: ignore[no-untyped-def]
    bad = {**PROPOSAL, "tasks": [{**PROPOSAL["tasks"][0], "objective": "other"}]}  # type: ignore[index]
    path_with(writer(bad))
    _, errors = planner.plan(project, "add heap sort", "sorts")
    assert errors == ["heap: objective must be 'sorts'"]
    sessions = list((project.root / ".harness" / "runs").glob("*plan-sorts-*.jsonl"))
    assert len(sessions) == 2
    with pytest.raises(SystemExit, match="does not pass the checks"):
        planner.approve(project, "sorts")


def test_planning_that_edits_code_is_flagged(project: proj.Project,
                                             path_with) -> None:  # type: ignore[no-untyped-def]
    path_with(writer(PROPOSAL, extra="echo oops > stray.txt\n"))
    _, errors = planner.plan(project, "add heap sort", "sorts")
    assert any("stray.txt" in e for e in errors)
