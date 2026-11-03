from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness import project as proj
from harness import scaffold


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                          text=True).stdout


@pytest.fixture(autouse=True)
def _harness_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "harness-home"))


@pytest.fixture
def project(tmp_path: Path) -> proj.Project:
    """A scaffolded project in a git repository with one commit, on a work branch."""
    root = tmp_path / "demo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    scaffold.init(root, "demo", "generic", visibility="tracked")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "scaffold")
    git(root, "switch", "-q", "-c", "harness/demo/2026-10-21")
    return proj.load(root)
