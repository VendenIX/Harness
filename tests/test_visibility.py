from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from harness import project as proj
from harness import scaffold
from harness import visibility as vis
from harness.memory import notes as mem
from harness.tasks import ops
from harness.tasks.model import load
from tests.conftest import git

RG = os.environ.get("HARNESS_TEST_RG") or shutil.which("rg")


def side(root: Path, *args: str) -> str:
    return git(root, "--git-dir", str(root / vis.SIDECAR), "--work-tree", str(root), *args)


def new_repo(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")


def agentic(files: list[str]) -> list[str]:
    return [f for f in files if any(vis._covers(s, f) for s in vis.AGENTIC)]


@pytest.fixture
def private(tmp_path: Path) -> proj.Project:
    """A new project, private by default, with one commit of its own code on a work branch."""
    root = tmp_path / "demo"
    new_repo(root)
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    scaffold.init(root, "demo", "generic")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    git(root, "switch", "-q", "-c", "harness/demo/2026-11-03")
    return proj.load(root)


def snapshot(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_init_private_keeps_agent_files_out_of_the_project_repo(private: proj.Project) -> None:
    root = private.root
    assert private.config.git.visibility == "private"
    assert agentic(git(root, "ls-files").split()) == []
    assert git(root, "ls-files").split() == ["README.md"]
    assert not (root / ".gitignore").exists()
    exclude = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert vis.BEGIN in exclude and "docs/memory/" in exclude and ".harness/gates/" in exclude
    tracked = side(root, "ls-files").split()
    assert "AGENTS.md" in tracked and "docs/tasks/graph.yaml" in tracked
    assert ".harness/project.yaml" in tracked
    assert not any(f.startswith(".harness/gates") for f in tracked)
    assert git(root, "status", "--porcelain") == ""
    assert "!!" not in vis.status(root, "private")


@pytest.mark.skipif(RG is None, reason="ripgrep not installed")
def test_agent_search_finds_hidden_memory(private: proj.Project) -> None:
    note = mem.new_note(private.memory, "pitfall", "Zanzibar quirk")
    (private.root / "docs" / "tasks" / "graph.yaml.lock").write_text("Zanzibar\n")
    found = subprocess.run([str(RG), "-l", "Zanzibar"], cwd=private.root, capture_output=True,
                           text=True, check=False).stdout.split()
    assert str(note.relative_to(private.root)) in found
    assert "docs/tasks/graph.yaml.lock" not in found         # runtime stays ignored


def test_ignore_file_reincludes_hidden_paths(private: proj.Project) -> None:
    text = (private.root / vis.IGNORE).read_text(encoding="utf-8")
    assert "!docs/memory/" in text and "!.claude/" in text
    assert vis.IGNORE not in git(private.root, "status", "--porcelain")


def test_switch_cycle_is_idempotent_and_keeps_files(private: proj.Project) -> None:
    root = private.root
    mem.new_note(private.memory, "decision", "Keep the sidecar")
    before = set(snapshot(root)) - {".ignore"}
    for mode in ("knowledge", "private", "tracked", "private"):
        out = vis.switch(root, proj.load(root).config.git.visibility, mode, ["main"])
        assert proj.load(root).config.git.visibility == mode
        head = git(root, "rev-parse", "HEAD")
        again = vis.switch(root, mode, mode, ["main"])
        assert git(root, "rev-parse", "HEAD") == head, (mode, again)      # nothing to redo
        assert "!!" not in vis.status(root, mode), (mode, out, vis.status(root, mode))
        files = git(root, "ls-files").split()
        if mode == "knowledge":
            assert "docs/tasks/graph.yaml" in files and "AGENTS.md" not in files
        if mode == "tracked":
            assert "AGENTS.md" in files and ".gitignore" in files
            assert ".harness/gates/" in (root / ".gitignore").read_text()
        if mode == "private":
            assert agentic(files) == [] and ".gitignore" not in files
        current = set(snapshot(root)) - {".ignore", ".gitignore"}
        assert before - current <= {".gitignore"}, before - current     # nothing lost
        assert git(root, "status", "--porcelain") == ""
    log = git(root, "log", "--format=%B")
    assert "harness" not in log.lower()       # project history names no tool


def test_dry_run_changes_nothing(private: proj.Project) -> None:
    root = private.root
    before = snapshot(root)
    heads = git(root, "rev-parse", "HEAD"), side(root, "rev-parse", "HEAD")
    out = vis.switch(root, "private", "tracked", ["main"], dry_run=True)
    assert out[0].startswith("dry run") and any("track" in ln for ln in out)
    assert snapshot(root) == before
    assert (git(root, "rev-parse", "HEAD"), side(root, "rev-parse", "HEAD")) == heads


def test_switch_refuses_protected_branch(private: proj.Project) -> None:
    git(private.root, "switch", "-q", "main")
    with pytest.raises(SystemExit, match="protected"):
        vis.switch(private.root, "private", "tracked", ["main"])


def test_close_in_private_splits_project_and_sidecar(private: proj.Project) -> None:
    root = private.root
    data = {"version": 1, "objectives": [{"id": "o1", "goal": "demo"}],
            "tasks": [{"id": "a", "objective": "o1", "title": "Add a", "goal": "a",
                       "agent": "implementer", "files": ["src/a.py"],
                       "validation": ["test -f src/a.py"]}]}
    private.graph.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    ops.verify(load(private.graph), private, "a")
    mem.new_note(private.memory, "pitfall", "Something learnt")
    message = ops.close(private, "a", "done", results="a is one")
    assert "committed" in message and "sidecar" in message, message
    shown = git(root, "show", "--name-only", "--format=", "HEAD").split()
    assert shown == ["src/a.py"]
    body = git(root, "log", "-1", "--format=%B")
    assert body.startswith("Add a\n\na is one") and "Gate:" not in body
    assert "a:" not in body.splitlines()[0]
    side_body = side(root, "log", "-1", "--format=%B")
    assert side_body.startswith("a: Add a") and "Gate: .harness/gates/" in side_body
    side_shown = side(root, "show", "--name-only", "--format=", "HEAD").split()
    assert "docs/tasks/graph.yaml" in side_shown
    assert any(f.startswith("docs/memory/pitfalls/P-001") for f in side_shown)
    assert git(root, "status", "--porcelain") == ""


def test_hiding_pushed_files_warns(project: proj.Project, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(project.root, "remote", "add", "origin", str(remote))
    git(project.root, "push", "-q", "origin", "main")
    out = vis.switch(project.root, "tracked", "private", ["main"])
    assert out[0].startswith("warning:") and "pushed history" in out[0]
    assert agentic(git(project.root, "ls-files").split()) == []
    assert (project.root / "AGENTS.md").is_file()


def test_project_without_the_key_stays_tracked(project: proj.Project) -> None:
    text = (project.root / proj.CONFIG).read_text(encoding="utf-8")
    (project.root / proj.CONFIG).write_text(
        "\n".join(ln for ln in text.splitlines() if "visibility:" not in ln) + "\n")
    p = proj.load(project.root)
    assert p.config.git.visibility == "tracked"
    report = scaffold.init(project.root, "demo")
    assert ".gitignore" in report.kept and not (project.root / vis.SIDECAR).exists()


def test_set_mode_keeps_comments(tmp_path: Path) -> None:
    config = tmp_path / "project.yaml"
    config.write_text("name: x\ngit:\n  commit: per-task   # keep me\n", encoding="utf-8")
    vis.set_mode(config, "knowledge")
    vis.set_mode(config, "private")
    text = config.read_text(encoding="utf-8")
    assert text.count("visibility:") == 1 and "visibility: private" in text
    assert "# keep me" in text and yaml.safe_load(text)["git"]["visibility"] == "private"
