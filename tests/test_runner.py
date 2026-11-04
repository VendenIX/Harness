from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness import project as proj
from harness import registry, runner, sandbox
from harness.tasks.model import load
from tests.conftest import git


@pytest.fixture(autouse=True)
def _wall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fake token; walled sessions (`walled`) run in the real bwrap wall without the
    systemd scope."""
    token = tmp_path / "harness-home" / "secrets" / "claude-oauth-token"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("test-token\n")
    monkeypatch.setattr(sandbox, "scope_prefix", lambda cpus: [])
    # sandbox.harden_host_git writes these into os.environ: restored after each test (setenv
    # first: monkeypatch records nothing for a delenv of an unset variable)
    for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
              *(f"GIT_CONFIG_{x}_{i}" for x in ("KEY", "VALUE") for i in range(4))):
        monkeypatch.setenv(k, os.environ.get(k, ""))
        if not os.environ[k]:
            monkeypatch.delenv(k)
    if not shutil.which("bwrap"):
        monkeypatch.setattr(sandbox, "require_tools", lambda: None)
        monkeypatch.setattr(sandbox.Wall, "argv", lambda self, inner, fd=None: inner)


def walled(p: proj.Project) -> proj.Project:
    """The project with its sandbox switch on in the owner's registry (D-015, D-016)."""
    registry.register(p.config.name, p.root)
    registry.set_sandbox(p.config.name, True)
    return proj.load(p.root)


needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")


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


@pytest.mark.parametrize("wall", [False, pytest.param(True, marks=needs_bwrap)])
def test_run_continues_while_sessions_make_progress(project: proj.Project, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch,
                                                    wall: bool) -> None:
    project = walled(project) if wall else project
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


REAL_SCOPE = sandbox.scope_prefix


def test_every_session_starts_in_the_cpu_scope_and_the_wall(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graph(project, [t("a")])
    fake_claude(tmp_path / "bin", "true\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "scope_prefix", REAL_SCOPE)
    monkeypatch.setattr(sandbox, "require_tools", lambda: None)
    started: list[tuple[list[str], tuple[int, ...]]] = []

    class Proc:
        pid = 0
        stdout = iter(['{"type":"result","subtype":"success","is_error":false,'
                       '"num_turns":1,"session_id":"abc-123"}\n'])

        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], pass_fds: tuple[int, ...] = (), **kw: Any) -> Proc:
        started.append((argv, pass_fds))
        return Proc()

    fake = type(sandbox.subprocess)("subprocess")
    fake.__dict__.update(vars(sandbox.subprocess))
    fake.Popen = popen  # type: ignore[attr-defined]
    monkeypatch.setattr(sandbox, "subprocess", fake)
    project = walled(project)
    assert runner.run(project, runner.RunConfig("o1", None, 2, "auto", None, 60)) == 1
    assert len(started) == 2
    for argv, fds in started:
        assert argv[:5] == ["systemd-run", "--user", "--scope", "--quiet", "-p"]
        assert argv[5].startswith("CPUQuota=") and argv[5].endswith("00%")
        b = argv[argv.index("bwrap"):]
        for flag in ("--clearenv", "--unshare-all", "--share-net", "--die-with-parent",
                     "--new-session"):
            assert flag in b
        assert b[b.index("--args") + 1] == str(fds[0]) and "test-token" not in argv
        claude = argv.index("-p", argv.index("--chdir")) - 1       # after the wall
        assert argv[claude] == str(tmp_path / "bin" / "claude")
        assert argv[claude - 3].endswith("taskset") and argv[claude - 2] == "-c"
        assert {"--strict-mcp-config", "--settings", "-p"} <= set(argv[claude:])
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert "claude --resume abc-123" in log and "CLAUDE_CONFIG_DIR=" in log


def test_run_without_token_stops_before_any_session(project: proj.Project,
                                                    tmp_path: Path) -> None:
    graph(project, [t("a")])
    (tmp_path / "harness-home" / "secrets" / "claude-oauth-token").unlink()
    with pytest.raises(SystemExit, match="no token for unattended sessions"):
        runner.run(walled(project), runner.RunConfig("o1", None, 2, "auto", None, 60))
    assert not (project.root / ".harness" / "sessions").exists()


@pytest.mark.parametrize("yaml_says", ["true", "false"])
def test_project_yaml_does_not_decide_the_wall(project: proj.Project, tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch,
                                               yaml_says: str) -> None:
    """D-016: whatever .harness/project.yaml says, the run is walled exactly when the owner's
    registry says so (here: no token, so a walled run stops before any session)."""
    graph(project, [t("a")])
    config = project.root / ".harness" / "project.yaml"
    config.write_text(config.read_text() + f"sandbox: {yaml_says}\n")
    (tmp_path / "harness-home" / "secrets" / "claude-oauth-token").unlink()
    fake_claude(tmp_path / "bin", "echo '{\"type\":\"result\",\"subtype\":\"success\"}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    plain = proj.load(project.root)
    assert plain.sandbox is False
    runner.run(plain, runner.RunConfig("o1", None, 1, "auto", None, 60))   # plain child
    assert "s1" in (runner.runs_dir(plain) / "log.md").read_text()
    with pytest.raises(SystemExit, match="no token for unattended sessions"):
        runner.run(walled(project), runner.RunConfig("o1", None, 1, "auto", None, 60))


def test_planted_harness_symlink_stops_a_walled_run_before_any_write(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`.harness` replaced by a symlink to a sibling project: the run and the session fail
    closed with one line; nothing is written through it (no runs/, log, sessions there)."""
    project = walled(project)
    graph(project, [t("a")])
    fake_claude(tmp_path / "bin", "echo '{}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    sibling = tmp_path / "other"
    sibling.mkdir()
    shutil.move(project.root / ".harness", sibling / "moved")
    (project.root / ".harness").symlink_to(sibling / "moved")
    before = sorted(str(p) for p in sibling.rglob("*"))
    with pytest.raises(sandbox.WallError) as e:
        runner.run(project, runner.RunConfig("o1", None, 2, "auto", None, 60))
    assert len(str(e.value).splitlines()) == 1 and ".harness" in str(e.value)
    with pytest.raises(sandbox.WallError):
        runner.claude_session(project, "x", "s", "auto", None, timeout_s=5, narrate=False)
    assert sorted(str(p) for p in sibling.rglob("*")) == before


def test_walled_preflight_hardens_the_supervisors_git(project: proj.Project) -> None:
    runner._walled_preflight(walled(project))
    n = int(os.environ["GIT_CONFIG_COUNT"])
    keys = {os.environ[f"GIT_CONFIG_KEY_{i}"]: os.environ[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(n)}
    assert keys == dict(sandbox.HOST_GIT_CONFIG)


@needs_bwrap
def test_session_killed_by_the_runner_leaves_no_placeholder(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = walled(project)
    status = git(project.root, "status", "--porcelain")
    fake_claude(tmp_path / "bin", "echo '{}'; sleep 1.5; echo '{}'; sleep 4243\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    result = runner.claude_session(project, "x", "k", "auto", None, timeout_s=1,
                                   narrate=False)
    assert result["subtype"] == "timeout"
    assert not (project.root / ".mcp.json").exists() and not (project.root / "HEAD").exists()
    assert not list((project.root / ".harness" / "sessions").glob("*.wall.json"))
    assert git(project.root, "status", "--porcelain") == status
    import subprocess
    assert subprocess.run(["pgrep", "-f", "sleep 4243"], capture_output=True,
                          check=False).returncode == 1


SECRET = "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAA"


def _no_secret(e: BaseException) -> str:
    msg = str(e)
    assert len(msg.splitlines()) == 1 and "BEGIN" not in msg and "b3Blbn" not in msg
    return msg


@pytest.mark.parametrize("kind", ["outside", "fifo", "dev-zero"])
def test_walled_supervisor_never_reads_a_planted_graph(project: proj.Project, tmp_path: Path,
                                                       kind: str) -> None:
    """docs/tasks/graph.yaml replaced by a symlink to a file outside the project, a FIFO or
    /dev/zero: every read of the walled supervisor fails closed in one line, quotes no byte of
    the target and does not hang (review r3, item 1)."""
    project = walled(project)
    graph(project, [t("a")])
    secret = tmp_path / "id_ed25519"
    secret.write_text(SECRET + "\n")
    project.graph.unlink()
    if kind == "outside":
        project.graph.symlink_to(secret)
    elif kind == "fifo":
        os.mkfifo(project.graph)
    else:
        project.graph.symlink_to("/dev/zero")
    calls: list[Any] = [lambda: runner.load_graph(project), lambda: runner.progress_mark(project),
                        lambda: runner.statusline(project),
                        lambda: runner.run(project, runner.RunConfig("o1", None, 1, "auto",
                                                                     None, 60))]
    for call in calls:
        box: list[BaseException] = []

        def target(call: Any = call, box: list[BaseException] = box) -> None:
            try:
                call()
            except BaseException as e:     # the thread reports what it saw
                box.append(e)

        th = threading.Thread(target=target, daemon=True)
        th.start()
        th.join(10)
        assert not th.is_alive(), "the supervisor hung on the graph"
        assert box and isinstance(box[0], sandbox.WallError), box
        assert "graph.yaml" in _no_secret(box[0])


def test_session_planting_a_graph_symlink_stops_the_run_without_leaking(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The proved attack of review r3: the session links the graph to a secret; the run's
    next read stops it with one line, no content."""
    project = walled(project)
    graph(project, [t("a")])
    git(project.root, "add", "-A")
    git(project.root, "commit", "-q", "-m", "graph")
    secret = tmp_path / "id_ed25519"
    secret.write_text(SECRET + "\n")
    fake_claude(tmp_path / "bin", f"ln -sf {secret} docs/tasks/graph.yaml\n"
                "echo '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(sandbox.WallError) as e:
        runner.run(project, runner.RunConfig("o1", None, 3, "auto", None, 60))
    assert "graph.yaml" in _no_secret(e.value)
    assert project.graph.is_symlink()           # the session did plant it
    log = (runner.runs_dir(project) / "log.md").read_text()
    assert "session 1: start" in log and "BEGIN" not in log
    assert "stop: sandbox: " in log and "graph.yaml" in log.splitlines()[-1]   # review r3-1, 4


@pytest.mark.parametrize("text", [f"version: 1\nobjectives: [{{id: '{SECRET}', goal: 1}}]\n",
                                  f"version: 1\ntasks: [{{id: x, oops: '{SECRET}'}}]\n",
                                  f"version: 1\nobjectives: [\n  '{SECRET}\n: : ]\n"])
def test_walled_graph_errors_quote_no_content(project: proj.Project, text: str) -> None:
    """A schema or YAML error of the walled supervisor quotes nothing of the file; the default
    path keeps its detailed error (FileFormatError)."""
    project.graph.write_text(text)
    with pytest.raises(ValueError) as plain:
        runner.load_graph(project)
    assert not isinstance(plain.value, sandbox.WallError)
    project = walled(project)
    for call in (runner.load_graph, runner.statusline):
        with pytest.raises(sandbox.WallError) as e:
            call(project)
        assert "not a valid task graph" in _no_secret(e.value)


def test_cli_run_with_a_planted_graph_prints_one_line(project: proj.Project, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """`harness run` itself (cli.py) reads the graph the walled way before any session."""
    from typer.testing import CliRunner

    from harness import cli
    project = walled(project)
    secret = tmp_path / "id_ed25519"
    secret.write_text(SECRET + "\n")
    project.graph.unlink()
    project.graph.symlink_to(secret)
    monkeypatch.chdir(project.root)
    res = CliRunner().invoke(cli.app, ["run", "--max-sessions", "1", "--quiet"])
    assert res.exit_code != 0 and isinstance(res.exception, sandbox.WallError)
    assert "graph.yaml" in _no_secret(res.exception) and "BEGIN" not in res.output


@pytest.mark.parametrize("kind", ["outside", "fifo", "dev-zero"])
@pytest.mark.parametrize("argv", [["task", "status"], ["task", "check"], ["objective", "list"]])
def test_owner_commands_never_read_a_planted_graph(project: proj.Project, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch,
                                                    kind: str, argv: list[str]) -> None:
    """`harness task ...` and `objective list` in a walled project read the graph without
    following a symlink: one line, no byte of the target, no hang (review r3-1, item 2)."""
    from typer.testing import CliRunner

    from harness import cli
    project = walled(project)
    secret = tmp_path / "id_ed25519"
    secret.write_text(SECRET + "\n")
    project.graph.unlink()
    if kind == "outside":
        project.graph.symlink_to(secret)
    elif kind == "fifo":
        os.mkfifo(project.graph)
    else:
        project.graph.symlink_to("/dev/zero")
    monkeypatch.chdir(project.root)
    box: list[Any] = []
    th = threading.Thread(target=lambda: box.append(CliRunner().invoke(cli.app, argv)),
                          daemon=True)
    th.start()
    th.join(10)
    assert not th.is_alive(), "the command hung on the graph"
    res = box[0]
    assert res.exit_code != 0 and isinstance(res.exception, sandbox.WallError)
    assert "graph.yaml" in _no_secret(res.exception) and "BEGIN" not in res.output


def test_owner_commands_keep_details_on_a_regular_graph(project: proj.Project,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """On the project's own regular file, `harness task check` keeps its detailed error in a
    walled project (it is what the supervisor's content-free line points to); the default
    path is unchanged."""
    from typer.testing import CliRunner

    from harness import cli, errors
    monkeypatch.chdir(project.root)
    project.graph.write_text("version: 1\ntasks: [{id: x, oops: 1}]\n")
    plain = CliRunner().invoke(cli.app, ["task", "check"])
    assert isinstance(plain.exception, errors.FileFormatError)
    project = walled(project)
    res = CliRunner().invoke(cli.app, ["task", "check"])
    assert isinstance(res.exception, errors.FileFormatError)
    assert str(res.exception).startswith("docs/tasks/graph.yaml") and "oops" in str(res.exception)
    project.graph.write_text("version: 1\nobjectives: [\n  'x\n: : ]\n")
    res = CliRunner().invoke(cli.app, ["objective", "list"])
    assert isinstance(res.exception, errors.FileFormatError) and "YAML" in str(res.exception)
    graph(project, [t("a")])
    res = CliRunner().invoke(cli.app, ["objective", "list"])
    assert res.exit_code == 0 and "o1" in res.output


def test_default_run_leaves_the_environment_unchanged(project: proj.Project, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """With the sandbox off, harden_host_git is never called: os.environ stays as it was
    (review r3, item 3)."""
    assert project.sandbox is False
    graph(project, [t("a")])
    fake_claude(tmp_path / "bin", "echo '{\"type\":\"result\",\"subtype\":\"success\"}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    called: list[object] = []
    monkeypatch.setattr(sandbox, "harden_host_git", lambda env: called.append(env))
    before = dict(os.environ)
    runner.run(project, runner.RunConfig("o1", None, 1, "auto", None, 60))
    runner.claude_session(project, "x", "s", "auto", None, timeout_s=5, narrate=False)
    assert dict(os.environ) == before and not called


def test_default_session_is_a_plain_claude_child(project: proj.Project, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """D-015: with the switch off, no wall, no token: the session as before."""
    assert project.sandbox is False
    (tmp_path / "harness-home" / "secrets" / "claude-oauth-token").unlink()
    graph(project, [t("a")])
    out = tmp_path / "seen"
    fake_claude(tmp_path / "bin", f'echo "$0 $*" > {out}.argv; env > {out}.env; '
                "echo '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OWNER_ONLY_VAR", "kept")
    started: list[list[str]] = []
    real = runner.subprocess.Popen

    def popen(argv: list[str], *a: Any, **kw: Any) -> Any:
        if argv and "claude" in argv[0]:
            started.append(argv)
        return real(argv, *a, **kw)

    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    runner.run(project, runner.RunConfig("o1", None, 1, "auto", None, 60))
    assert started and started[0][:2] == ["claude", "-p"]
    assert "--strict-mcp-config" not in started[0] and "bwrap" not in started[0]
    env = (tmp_path / "seen.env").read_text()
    assert "HARNESS_RUN=1" in env and "OWNER_ONLY_VAR=kept" in env
    assert "CLAUDE_CONFIG_DIR=" not in env.replace("CLAUDE_CONFIG_DIR=" + os.environ.get(
        "CLAUDE_CONFIG_DIR", "\0"), "")
    assert not (project.root / ".harness" / "sessions").exists()
    assert "resume:" not in (runner.runs_dir(project) / "log.md").read_text()


def test_default_session_installs_no_signal_handler(project: proj.Project, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """D-015: the switch off is exactly the previous path: no SIGTERM handler, no wall."""
    import signal

    fake_claude(tmp_path / "bin", "kill -0 $PPID; echo '{\"type\":\"result\","
                "\"subtype\":\"success\",\"is_error\":false}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    calls: list[str] = []

    def forbidden(*a: Any, **kw: Any) -> Any:
        calls.append("called")
        raise AssertionError("not on the default path")

    for name in ("open_session", "sweep", "require_tools", "read_token"):
        monkeypatch.setattr(sandbox, name, forbidden)
    monkeypatch.setattr(runner, "_exit_on_sigterm", forbidden)
    seen: list[Any] = []
    real = signal.signal

    def spy(signum: int, handler: Any) -> Any:
        seen.append((signum, handler))
        return real(signum, handler)

    monkeypatch.setattr(runner.signal, "signal", spy)
    before = signal.getsignal(signal.SIGTERM)
    result = runner.claude_session(project, "x", "d", "auto", None, timeout_s=30,
                                   narrate=False)
    assert result["subtype"] == "success" and "resume" not in result
    assert calls == [] and seen == [] and signal.getsignal(signal.SIGTERM) is before


@needs_bwrap
def test_sigterm_during_wall_cleanup_is_held_until_it_ends(
        project: proj.Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    project = walled(project)
    fake_claude(tmp_path / "bin", "echo '{\"type\":\"result\",\"subtype\":\"success\","
                "\"is_error\":false}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    real_close = sandbox.Session.close
    order: list[str] = []

    def close(self: sandbox.Session) -> list[Path]:
        os.kill(os.getpid(), signal.SIGTERM)      # `harness stop` again, mid-cleanup
        order.append("signal sent")
        left = real_close(self)
        order.append("closed")
        return left

    monkeypatch.setattr(sandbox.Session, "close", close)
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: order.append("delivered"))
    try:
        runner.claude_session(project, "x", "c", "auto", None, timeout_s=30, narrate=False)
        assert signal.getsignal(signal.SIGTERM) is not None
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert order == ["signal sent", "closed", "delivered"]
    assert not (project.root / ".mcp.json").exists()
    assert not list((project.root / ".harness" / "sessions").glob("*.wall.json"))
