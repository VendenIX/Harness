from __future__ import annotations

import json
from pathlib import Path

import yaml

from harness import project as proj
from harness import registry, scaffold


def test_init_creates_structure(tmp_path: Path) -> None:
    root = tmp_path / "toy"
    report = scaffold.init(root, "toy", "python", ["~/miniconda3/envs/toy/bin"])
    for rel in ["AGENTS.md", ".claude/agents/implementer.md", ".claude/agents/judge.md",
                ".claude/skills/objective/SKILL.md", ".claude/settings.json",
                ".harness/project.yaml", "docs/tasks/graph.yaml", "docs/memory/state.md",
                "docs/memory/ontology.md", "docs/memory/decisions/.gitkeep",
                "docs/agents/orchestration.md"]:
        assert (root / rel).exists(), rel
    assert not (root / ".gitignore").exists()       # private by default: nothing to ignore
    assert (root / "CLAUDE.md").is_symlink() and (root / "CLAUDE.md").read_text().startswith(
        "# AGENTS.md: common rules of toy")
    p = proj.load(root)
    assert p.config.name == "toy" and p.config.profile == "python"
    assert p.config.path_prepend == ["~/miniconda3/envs/toy/bin"]
    assert p.config.git.visibility == "private"
    assert "pytest -q" in (root / "AGENTS.md").read_text()
    assert "{{" not in (root / ".claude/agents/reviewer.md").read_text()
    json.loads((root / ".claude/settings.json").read_text())
    assert "CLAUDE.md -> AGENTS.md" in report.created


def test_init_never_overwrites_and_merges_gitignore(tmp_path: Path) -> None:
    root = tmp_path / "toy"
    root.mkdir()
    (root / "AGENTS.md").write_text("mine\n")
    (root / ".gitignore").write_text("node_modules/\n")
    report = scaffold.init(root, "toy", visibility="tracked")
    assert (root / "AGENTS.md").read_text() == "mine\n"
    assert "AGENTS.md" in report.kept
    ignore = (root / ".gitignore").read_text().splitlines()
    assert ignore[0] == "node_modules/" and ".harness/gates/" in ignore
    again = scaffold.init(root, "toy")
    assert again.created == [] and again.updated == []


def test_upgrade_rewrites_only_managed_blocks(tmp_path: Path) -> None:
    root = tmp_path / "toy"
    scaffold.init(root, "toy")
    agents = root / "AGENTS.md"
    text = agents.read_text()
    edited = text.replace("**Git**", "**Git (edited)**").replace(
        "## Project rules\n", "## Project rules\n\nOur own rule.\n")
    agents.write_text(edited)
    (root / ".claude/agents/worker.md").unlink()

    dry = scaffold.upgrade(root)
    assert "AGENTS.md" in dry.updated and ".claude/agents/worker.md" in dry.created
    assert agents.read_text() == edited                         # dry run writes nothing

    scaffold.upgrade(root, apply=True)
    after = agents.read_text()
    assert "**Git (edited)**" not in after and "**Git**" in after
    assert "Our own rule." in after
    assert (root / ".claude/agents/worker.md").exists()
    assert scaffold.upgrade(root).updated == []


def test_registry_records_project_once(tmp_path: Path) -> None:
    assert registry.register("toy", tmp_path)
    assert not registry.register("toy", tmp_path)
    data = yaml.safe_load(registry.path().read_text())
    assert data["projects"]["toy"]["windows"] == []
    assert data["defaults"]["free_cpus"] == 4
