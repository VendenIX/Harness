"""A project managed by Harness: its root, its configuration (`.harness/project.yaml`) and the
paths every command agrees on."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from harness import errors, registry

CONFIG = Path(".harness") / "project.yaml"

# Roles every project has; `roles` in the configuration adds the delegated ones.
BUILTIN_ROLES = ("orchestrator", "human")
DEFAULT_ROLES = ["implementer", "reviewer", "researcher", "experimenter", "worker",
                 "doc-reviewer", "judge"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GitConfig(_Model):
    # where agentic files are versioned (harness/visibility.py); a project.yaml without the
    # key keeps the behaviour it was created with: everything tracked
    visibility: Literal["private", "knowledge", "tracked"] = "tracked"
    # owner: agents never commit; per-task: `harness task close` commits each done task
    commit: Literal["owner", "per-task"] = "per-task"
    protected: list[str] = Field(default_factory=lambda: ["main", "master"])
    # never: only the owner pushes; work-branch: `harness task close` pushes the work branch
    # after each task commit (never a protected branch; agents themselves still cannot push)
    push: Literal["never", "work-branch"] = "never"
    remote: str = "origin"
    trailer: str = "Co-Authored-By: Claude <noreply@anthropic.com>"


class ComputeConfig(_Model):
    free_cpus: int = Field(default=4, ge=0)      # cores never used by validation commands


class BudgetConfig(_Model):
    """Limits of unattended runs. Quota thresholds are fractions of the subscription windows
    Claude Code reports (`rate_limit_event`); dollar amounts are Claude Code's API-equivalent
    cost (`total_cost_usd`), a proxy for tokens."""
    five_hour_max: float = Field(default=0.80, gt=0, le=1)   # no new session above this
    seven_day_max: float = Field(default=0.85, gt=0, le=1)
    hard_stop: float = Field(default=0.95, gt=0, le=1)       # kill the session above this
    session_usd_max: float = Field(default=8.0, gt=0)        # claude -p --max-budget-usd
    run_usd_max: float = Field(default=30.0, gt=0)           # whole `harness run`
    min_minutes_left: int = Field(default=20, ge=0)          # no session in a shorter rest


class SessionConfig(_Model):
    """Length of an orchestrator session, measured by the hooks from its transcript (the model
    cannot estimate its own context). Past `soft_tokens` it stops at the next task close; past
    `hard_tokens` it hands its current task off and stops. It then writes `.harness/next.md`
    (summary, next prompt), which a new session reads (`/clear`, then `/objective`)."""
    soft_tokens: int = Field(default=120_000, ge=10_000)
    hard_tokens: int = Field(default=200_000, ge=10_000)
    # "HH:MM-HH:MM": inside this window, an interactive session that stopped for its length
    # hands the objective over to `harness run --until <end> --detach` instead of waiting
    run_window: str = Field(default="", pattern=r"^(\d{1,2}:\d{2}-\d{1,2}:\d{2})?$")


class TmuxConfig(_Model):
    # command of the lower right pane of `harness run --tmux` (default: the live diff);
    # e.g. a dev server, or the tail of a metrics file
    side_pane: str = ""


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
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    tmux: TmuxConfig = Field(default_factory=TmuxConfig)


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

    @cached_property
    def sandbox(self) -> bool:
        """D-016: whether unattended sessions run inside the bwrap wall (harness/sandbox.py),
        from the owner's registry only (`harness sandbox <project> on|off`), never from a
        project file a session could edit. Read once per Project (a run decides at its start);
        off or unregistered: `harness run` starts `claude -p` as a plain child (D-015).
        Several entries for the root: on if any is on. A registry that cannot be read raises
        errors.FileFormatError (one line), never reads as off."""
        return registry.sandbox_on(self.root)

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
    data = errors.load_yaml(root / CONFIG, str(CONFIG)) or {}
    if isinstance(data, dict) and "sandbox" in data:
        # D-016: the switch moved to the owner's registry; the old field changes nothing
        del data["sandbox"]
        print(f"harness: `sandbox` in {CONFIG} is ignored; the owner sets it with "
              "`harness sandbox <project> on|off` (D-016)", file=sys.stderr)
    try:
        return Project(root, ProjectConfig.model_validate(data))
    except ValidationError as e:
        raise errors.from_validation(str(CONFIG), e, data) from e
