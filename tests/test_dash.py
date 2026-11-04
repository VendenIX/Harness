"""harness dash: the board of the tmux side column, run on the host every 5 s by a `--tmux`
run, beside a walled session that can write docs/."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from harness import cli, dash, sandbox
from harness import project as proj

SECRET = "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAA"


def walled(p: proj.Project) -> proj.Project:
    config = p.root / ".harness" / "project.yaml"
    config.write_text(config.read_text() + "sandbox: true\n")
    return proj.load(p.root)


def write_graph(p: proj.Project) -> None:
    data = {"version": 1, "objectives": [{"id": "o1", "goal": "g", "status": "active"}],
            "tasks": [{"id": "a", "objective": "o1", "title": "a", "goal": "a",
                       "agent": "implementer", "files": ["a"]}]}
    p.graph.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def plant(p: proj.Project, tmp_path: Path, kind: str) -> None:
    secret = tmp_path / "id_ed25519"
    secret.write_text(SECRET + "\n")
    p.graph.unlink()
    if kind == "outside":
        p.graph.symlink_to(secret)
    elif kind == "fifo":
        os.mkfifo(p.graph)
    else:
        p.graph.symlink_to("/dev/zero")


def in_thread(call: Any) -> list[Any]:
    """Run `call` in a daemon thread; fail if it is still running after 10 s (a hang)."""
    box: list[Any] = []

    def target() -> None:
        try:
            box.append(call())
        except BaseException as e:      # the thread reports what it saw
            box.append(e)

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(10)
    assert not th.is_alive(), "harness dash hung on the graph"
    return box


@pytest.mark.parametrize("kind", ["outside", "fifo", "dev-zero"])
def test_walled_dash_never_reads_a_planted_graph(project: proj.Project, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch,
                                                 kind: str) -> None:
    """A session replaced docs/tasks/graph.yaml by a symlink to a secret, a FIFO or
    /dev/zero: `harness dash` fails closed in one line, prints no byte of the target and does
    not hang (review sandbox-wall-r3-1, item 1)."""
    project = walled(project)
    write_graph(project)
    plant(project, tmp_path, kind)
    [err] = in_thread(lambda: dash.board(project, 60))
    assert isinstance(err, sandbox.WallError)
    msg = str(err)
    assert len(msg.splitlines()) == 1 and "graph.yaml" in msg
    assert "BEGIN" not in msg and "b3Blbn" not in msg
    monkeypatch.chdir(project.root)
    [res] = in_thread(lambda: CliRunner().invoke(cli.app, ["dash"]))
    assert res.exit_code != 0 and isinstance(res.exception, sandbox.WallError)
    assert "BEGIN" not in res.output and "b3Blbn" not in res.output


def test_walled_dash_shows_a_regular_graph(project: proj.Project) -> None:
    write_graph(project)
    assert "o1  0/1 done" in dash.board(walled(project), 60)


def test_default_dash_unchanged(project: proj.Project, tmp_path: Path) -> None:
    """Sandbox off: the board as before (the graph loader of harness/tasks, symlinks
    followed as they always were)."""
    write_graph(project)
    assert project.config.sandbox is False
    assert "o1  0/1 done" in dash.board(project, 60)
    target = tmp_path / "graph.yaml"
    target.write_text(project.graph.read_text())
    project.graph.unlink()
    project.graph.symlink_to(target)
    assert "o1  0/1 done" in dash.board(project, 60)
