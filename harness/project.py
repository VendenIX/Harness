"""A project managed by Harness: its root, its configuration (`.harness/project.yaml`) and the
paths every command agrees on."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

CONFIG = Path(".harness") / "project.yaml"

# Roles every project has; `roles` in the configuration adds the delegated ones.
BUILTIN_ROLES = ("orchestrator", "human")
DEFAULT_ROLES = ["implementer", "reviewer", "researcher", "experimenter", "worker",
                 "doc-reviewer", "judge"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GitConfig(_Model):
    # owner: agents never commit; per-task: `harness task close` commits each done task
    commit: Literal["owner", "per-task"] = "per-task"
    protected: list[str] = Field(default_factory=lambda: ["main", "master"])
    trailer: str = "Co-Authored-By: Claude <noreply@anthropic.com>"


class ComputeConfig(_Model):
    free_cpus: int = Field(default=4, ge=0)      # cores never used by validation commands


class ProjectConfig(_Model):
    name: str
    harness_version: str = "0.1.0"
    profile: str = "generic"
    roles: list[str] = Field(default_factory=lambda: list(DEFAULT_ROLES))
    # roles whose tasks must declare the files they write (the parallelism guarantee)
    roles_with_files: list[str] = Field(
        default_factory=lambda: ["implementer", "researcher", "experimenter"])
    path_prepend: list[str] = Field(default_factory=list)   # e.g. a conda env's bin/
    max_parallel: int = Field(2, ge=1, le=8)
    git: GitConfig = Field(default_factory=GitConfig)
    compute: ComputeConfig = Field(default_factory=ComputeConfig)


@dataclass(frozen=True)
class Project:
    root: Path
    config: ProjectConfig

    @property
    def graph(self) -> Path:
        return self.root / "docs" / "tasks" / "graph.yaml"

    @property
    def memory(self) -> Path:
        return self.root / "docs" / "memory"

    @property
    def reviews(self) -> Path:
        return self.root / "docs" / "reviews"

    @property
    def gates(self) -> Path:
        return self.root / ".harness" / "gates"

    @property
    def roles(self) -> set[str]:
        return set(BUILTIN_ROLES) | set(self.config.roles)

    def rel(self, path: Path) -> str:
        return str(path.relative_to(self.root)) if path.is_relative_to(self.root) else str(path)


def find_root(start: Path | None = None) -> Path:
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        if (d / CONFIG).is_file():
            return d
    raise SystemExit(f"not a Harness project (no {CONFIG} in {here} or its parents); "
                     "run `harness init` first")


def load(start: Path | None = None) -> Project:
    root = find_root(start)
    data = yaml.safe_load((root / CONFIG).read_text(encoding="utf-8")) or {}
    return Project(root, ProjectConfig.model_validate(data))
