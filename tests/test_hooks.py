from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness import hooks, runner, scaffold
from harness import project as proj

SOFT, HARD = 120_000, 200_000


def transcript(path: Path, main: int, sidechain: int | None = None) -> Path:
    """A transcript whose last main-thread call had `main` tokens of context."""
    def call(tokens: int, side: bool) -> str:
        usage = {"input_tokens": 2, "cache_read_input_tokens": tokens - 1002,
                 "cache_creation_input_tokens": 1000, "output_tokens": 500}
        return json.dumps({"type": "assistant", "isSidechain": side,
                           "message": {"role": "assistant", "usage": usage}})
    lines = [call(1000, False), call(main, False), json.dumps({"type": "user"})]
    if sidechain is not None:
        lines.append(call(sidechain, True))
    path.write_text("\n".join(lines) + "\nnot json\n", encoding="utf-8")
    return path


def payload(p: proj.Project, tokens: int, command: str = "ls", **kw: Any) -> dict[str, Any]:
    return {"session_id": "s1", "cwd": str(p.root), "tool_name": "Bash",
            "tool_input": {"command": command},
            "transcript_path": str(transcript(p.root / ".harness" / "t.jsonl", tokens)), **kw}


def write_next(p: proj.Project, status: str = "continue", objective: str = "o1") -> Path:
    path = p.root / hooks.NEXT
    path.write_text(f"---\nobjective: {objective}\nstatus: {status}\n---\n## Summary\nx\n\n"
                    f"## Next\n/objective {objective}\n", encoding="utf-8")
    return path


def graph(p: proj.Project, tasks: list[dict[str, Any]]) -> None:
    data = {"version": 1, "objectives": [{"id": "o1", "goal": "g", "status": "active"}],
            "tasks": tasks}
    p.graph.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.fixture(autouse=True)
def _not_in_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(hooks.RUN_ENV, raising=False)


def test_context_tokens(tmp_path: Path) -> None:
    assert hooks.context_tokens(transcript(tmp_path / "t.jsonl", 150_000)) == 150_000
    # a subagent's calls do not count: they have their own context
    assert hooks.context_tokens(transcript(tmp_path / "t.jsonl", 150_000, 900_000)) == 150_000
    assert hooks.context_tokens(tmp_path / "missing.jsonl") is None


def test_in_window() -> None:
    at = dt.datetime(2026, 10, 31, 23, 0)
    assert hooks.in_window("20:00-07:00", at) == "07:00"
    assert hooks.in_window("20:00-07:00", at.replace(hour=6, minute=59)) == "07:00"
    assert hooks.in_window("20:00-07:00", at.replace(hour=7)) is None
    assert hooks.in_window("09:00-18:00", at) is None
    assert hooks.in_window("09:00-18:00", at.replace(hour=9)) == "18:00"
    assert hooks.in_window("", at) is None


def test_read_next(project: proj.Project) -> None:
    meta, body = hooks.read_next(write_next(project, "reached"))
    assert meta == {"objective": "o1", "status": "reached"}
    assert body.startswith("## Summary")
    (project.root / hooks.NEXT).write_text("no front matter", encoding="utf-8")
    assert hooks.read_next(project.root / hooks.NEXT) == ({}, "no front matter")


def test_post_tool_use_soft_speaks_at_task_close(project: proj.Project) -> None:
    assert hooks.post_tool_use(project, payload(project, SOFT - 1, "harness task close a done")) \
        is None
    assert hooks.post_tool_use(project, payload(project, SOFT + 1)) is None   # mid-task
    out = hooks.post_tool_use(project, payload(project, SOFT + 1500, "harness task close a done"))
    assert out is not None
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "121k" in text and "Start no new task" in text and ".harness/next.md" in text


def test_post_tool_use_hard_speaks_once_then_at_task_close(project: proj.Project) -> None:
    out = hooks.post_tool_use(project, payload(project, HARD + 5000))
    assert out is not None
    assert "without starting new work" in out["hookSpecificOutput"]["additionalContext"]
    assert hooks.post_tool_use(project, payload(project, HARD + 9000)) is None
    assert hooks.post_tool_use(project, payload(project, HARD + 9000, "harness task close a "
                                                "blocked")) is not None


def test_post_tool_use_ignores_subagents(project: proj.Project) -> None:
    assert hooks.post_tool_use(project, payload(project, HARD + 1, agent_id="a1")) is None


def test_stop_without_limit_is_silent(project: proj.Project) -> None:
    assert hooks.stop(project, payload(project, 1000)) is None


def test_stop_asks_for_next_once_then_tells_owner(project: proj.Project) -> None:
    hooks.post_tool_use(project, payload(project, HARD + 1))
    out = hooks.stop(project, payload(project, HARD + 1))
    assert out is not None and out["decision"] == "block"
    assert hooks.stop(project, payload(project, HARD + 1)) is None          # never twice
    write_next(project)
    out = hooks.stop(project, payload(project, HARD + 1))
    assert out is not None and "/clear" in out["systemMessage"]
    assert hooks.stop(project, payload(project, HARD + 1)) is None          # said once


def test_stop_ignores_an_old_next_file(project: proj.Project) -> None:
    old = write_next(project)
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    hooks.post_tool_use(project, payload(project, SOFT + 1, "harness task close a done"))
    assert hooks.stop(project, payload(project, SOFT + 1)) is None   # soft: no block either


def _windowed(p: proj.Project, window: str) -> proj.Project:
    session = p.config.session.model_copy(update={"run_window": window})
    return proj.Project(p.root, p.config.model_copy(update={"session": session}))


def test_stop_hands_over_to_the_runner_in_the_window(
        project: proj.Project, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(runner, "detach", lambda p, argv: started.append(argv) or 4242)
    monkeypatch.setattr(hooks, "in_window", lambda window, now: "07:00" if window else None)
    p = _windowed(project, "20:00-07:00")
    graph(p, [{"id": "a", "objective": "o1", "title": "a", "goal": "a",
               "agent": "implementer", "files": ["a"]}])
    hooks.post_tool_use(p, payload(p, HARD + 1))
    write_next(p)
    out = hooks.stop(p, payload(p, HARD + 1))
    assert out is not None and "pid 4242" in out["systemMessage"]
    assert started == [["run", "--objective", "o1", "--until", "07:00", "--quiet"]]


def test_stop_does_not_hand_over_a_reached_objective(
        project: proj.Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "detach", lambda p, argv: pytest.fail("no run expected"))
    monkeypatch.setattr(hooks, "in_window", lambda window, now: "07:00")
    p = _windowed(project, "20:00-07:00")
    graph(p, [])
    hooks.post_tool_use(p, payload(p, HARD + 1))
    write_next(p, status="reached")
    out = hooks.stop(p, payload(p, HARD + 1))
    assert out is not None and "/clear" in out["systemMessage"]


def test_stop_in_a_runner_session_leaves_it_to_the_runner(
        project: proj.Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hooks.RUN_ENV, "1")
    hooks.post_tool_use(project, payload(project, HARD + 1))
    write_next(project)
    assert hooks.stop(project, payload(project, HARD + 1)) is None


def test_session_start(project: proj.Project, monkeypatch: pytest.MonkeyPatch) -> None:
    assert hooks.session_start(project, {"source": "clear"}) is None        # nothing left
    write_next(project)
    for source in ("startup", "clear"):
        out = hooks.session_start(project, {"source": source})
        assert out is not None
        assert "/objective o1" in out["hookSpecificOutput"]["additionalContext"]
    assert hooks.session_start(project, {"source": "resume"}) is None
    out = hooks.session_start(project, {"source": "compact"})
    assert out is not None and "compacted" in out["hookSpecificOutput"]["additionalContext"]
    monkeypatch.setenv(hooks.RUN_ENV, "1")
    assert hooks.session_start(project, {"source": "clear"}) is None


def test_main_is_silent_outside_a_project_and_on_errors(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert hooks.main("stop", json.dumps({"cwd": str(outside)})) == ""
    assert hooks.main("stop", "not json") == ""

    def boom(p: proj.Project, data: dict[str, Any]) -> None:
        raise RuntimeError("boom")
    monkeypatch.setitem(hooks.HANDLERS, "stop", boom)
    assert hooks.main("stop", json.dumps({"cwd": str(project.root)})) == ""
    assert "boom" in (project.root / hooks.STATE / "hooks.log").read_text(encoding="utf-8")
    out = hooks.main("post-tool-use", json.dumps(payload(project, HARD + 1)))
    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_settings_merge_keeps_the_project_and_adds_the_hooks(tmp_path: Path) -> None:
    root = tmp_path / "old"
    (root / ".claude").mkdir(parents=True)
    own = {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500000"},
           "permissions": {"allow": ["Bash(make:*)"]},
           "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify"}]}]}}
    (root / ".claude" / "settings.json").write_text(json.dumps(own), encoding="utf-8")
    report = scaffold.init(root, "old")
    assert ".claude/settings.json" in report.updated
    merged = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert merged["permissions"]["allow"][0] == "Bash(make:*)"                 # the project's
    assert "Edit(.harness/next.md)" in merged["permissions"]["allow"]
    assert "Bash(git push:*)" in merged["permissions"]["deny"]
    assert merged["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "500000"      # the project's
    stop_commands = [h["command"] for grp in merged["hooks"]["Stop"] for h in grp["hooks"]]
    assert stop_commands == ["notify", "harness hook stop"]
    assert {"PostToolUse", "SessionStart"} <= set(merged["hooks"])
    assert not scaffold.upgrade(root).diffs                                 # idempotent
