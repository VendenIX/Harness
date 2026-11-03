from __future__ import annotations

import datetime as dt
import json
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


def test_no_session_in_a_too_short_window(project: proj.Project) -> None:
    graph(project, [t("a")])
    soon = dt.datetime.now() + dt.timedelta(minutes=10)
    assert runner.run(project, runner.RunConfig("o1", soon, 5, "auto", None, 60)) == 0
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert "less than 20 min left" in log and ": start" not in log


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
    assert log.count(": start") == 2 and "two sessions in a row changed nothing" in log
    assert "3 turns, $0.50, 0 out, 0 in, 0 cache read, 0 commit(s)" in log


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


def test_narrator_labels_subagents_and_surfaces_commits() -> None:
    from harness.watch import Narrator

    n = Narrator(color=False)
    out = n.lines({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Starting ops-core.\nSecond line."},
        {"type": "tool_use", "id": "t1", "name": "Agent",
         "input": {"subagent_type": "implementer", "description": "Implement ops-core"}}]}})
    assert out[0].endswith("Starting ops-core.") and out[2].endswith(
        "▶ implementer: Implement ops-core")
    sub = n.lines({"type": "assistant", "parent_tool_use_id": "t1", "message": {"content": [
        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "npm test"}}]}})
    assert "[implementer] " in sub[0] and sub[0].endswith("$ npm test")
    res = n.lines({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "noise\nops-core: done, committed 5cba189 on b"}]}})
    assert len(res) == 1 and "committed 5cba189" in res[0]
    done = n.lines({"type": "system", "subtype": "task_notification", "tool_use_id": "t1",
                    "summary": "## Report\nok"})
    assert "■ implementer done: ## Report" in done[0]
    end = n.lines({"type": "result", "subtype": "success", "num_turns": 12,
                   "total_cost_usd": 1.5})
    assert end[0].endswith("session end: success, 12 turns, $1.50 eq., 0 out, 0 in, "
                           "0 cache read")
    quota = n.lines({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed",
                     "unifiedWindows": {"five_hour": {"utilization": 0.39},
                                        "seven_day": {"utilization": 0.56}}}})
    assert quota[0].endswith("quota 5h 39% · 7d 56%")
    assert n.lines({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.391}, "seven_day": {"utilization": 0.56}}}}) == []


def rate_event(five: float) -> str:
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed",
             "unifiedWindows": {"five_hour": {"utilization": five},
                                "seven_day": {"utilization": 0.5}}}}
    return f"echo '{json.dumps(event)}'\n"


def committing_session(five: float) -> str:
    return rate_event(five) + """
n=$(ls work 2>/dev/null | wc -l)
mkdir -p work && echo $n > work/f$n && git add work && git commit -qm "s$n"
echo '{"type":"result","subtype":"success","is_error":false,"num_turns":1,"total_cost_usd":1}'
"""


def test_run_stops_at_quota_threshold(project: proj.Project, tmp_path: Path,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    fake_claude(tmp_path / "bin", committing_session(0.85))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert runner.run(project, runner.RunConfig("o1", None, 5, "auto", None, 60)) == 2
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert log.count(": start") == 1
    assert "stop: subscription quota: 5-hour window at 85% (limit 80%)" in log
    # the next run on this machine knows the quota before starting
    assert runner.run(project, runner.RunConfig("o1", None, 5, "auto", None, 60)) == 2
    assert (runner.runs_dir(project) / "log.md").read_text().count(": start") == 1


def test_run_hard_stop_and_run_budget(project: proj.Project, tmp_path: Path,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    fake_claude(tmp_path / "bin", rate_event(0.97) + "sleep 5\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert runner.run(project, runner.RunConfig("o1", None, 5, "auto", None, 60)) == 2
    assert "hard quota threshold 95%" in (runner.runs_dir(project) / "log.md").read_text()

    (tmp_path / "harness-home" / "quota.json").unlink()
    (tmp_path / "bin" / "claude").write_text("#!/usr/bin/env bash\n" + committing_session(0.1))
    config = project.root / ".harness" / "project.yaml"
    config.write_text(config.read_text().replace("run_usd_max: 30", "run_usd_max: 2"))
    p = proj.load(project.root)
    assert runner.run(p, runner.RunConfig("o1", None, 9, "auto", None, 60)) == 2
    log = (runner.runs_dir(p) / "log.md").read_text()
    assert "stop: run budget spent ($2.00 of $2)" in log


def test_ignore_quota_runs_past_thresholds(project: proj.Project, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    fake_claude(tmp_path / "bin", committing_session(0.97))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    cfg = runner.RunConfig("o1", None, 3, "auto", None, 60, ignore_quota=True, run_usd_max=100)
    assert runner.run(project, cfg) == 0
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert log.count(": start") == 3 and "quota limits ignored" in log and "$100/run" in log
    assert "stop: 3 sessions done" in log
