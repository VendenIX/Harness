from __future__ import annotations

import datetime as dt
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness import project as proj
from harness import runner
from harness.tasks.model import load
from tests.conftest import git


def graph(p: proj.Project, tasks: list[dict[str, Any]], status: str = "active") -> None:
    data = {"version": 1, "objectives": [{"id": "o1", "goal": "g", "status": status}],
            "tasks": tasks}
    p.graph.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def t(tid: str, **kw: Any) -> dict[str, Any]:
    return {"id": tid, "objective": "o1", "title": tid, "goal": tid, "agent": "implementer",
            "files": [tid], **kw}


def test_why_stop(project: proj.Project) -> None:
    graph(project, [])
    assert runner.why_stop(load(project.graph), "o1") is None          # to be planned
    graph(project, [t("a")])
    assert runner.why_stop(load(project.graph), "o1") is None          # ready work
    graph(project, [t("a", status="blocked", closure={"blocked_on": "owner"},
                      owner_gate={"kind": "challenge", "question": "q"}), t("b", agent="human")])
    assert "waiting on the owner" in str(runner.why_stop(load(project.graph), "o1"))
    graph(project, [t("a")], status="paused")
    assert runner.why_stop(load(project.graph), "o1") == "objective o1 is paused"


def test_ensure_branch_leaves_protected_branch(project: proj.Project) -> None:
    git(project.root, "switch", "-q", "main")
    branch = runner.ensure_branch(project)
    assert branch == f"harness/demo/{dt.date.today().isoformat()}"
    assert runner.ensure_branch(project) == branch


def test_parse_until_is_in_the_future() -> None:
    until = runner.parse_until("00:00")
    assert until is not None and until > dt.datetime.now()


def fake_claude(bin_dir: Path, script: str) -> None:
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text("#!/usr/bin/env bash\n" + script)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)


def test_run_stops_after_two_idle_sessions(project: proj.Project, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    fake_claude(tmp_path / "bin", 'echo \'{"type":"result","subtype":"success",'
                '"is_error":false,"num_turns":3,"total_cost_usd":0.5}\'\n')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    cfg = runner.RunConfig("o1", None, 5, "auto", None, 60)
    assert runner.run(project, cfg) == 1
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert log.count("session ") == 4 and "two sessions in a row changed nothing" in log
    assert "3 turns, $0.50, 0 commit(s)" in log


def test_run_continues_while_sessions_make_progress(project: proj.Project, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    # each session commits one file; the third closes the objective
    fake_claude(tmp_path / "bin", """
n=$(ls work 2>/dev/null | wc -l)
mkdir -p work && echo $n > work/f$n && git add work && git commit -qm "s$n"
if [ "$n" -ge 2 ]; then sed -i 's/status: active/status: done/' docs/tasks/graph.yaml; fi
echo '{"type":"result","subtype":"success","is_error":false,"num_turns":1}'
""")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    cfg = runner.RunConfig("o1", None, 10, "auto", None, 60)
    assert runner.run(project, cfg) == 0
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert "stop: objective o1 is done" in log and log.count(": start") == 3
