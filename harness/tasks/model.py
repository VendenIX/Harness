"""Schema of `docs/tasks/graph.yaml`, and safe reading and writing of the file."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from harness import errors

Status = Literal["todo", "in_progress", "review", "done", "failed", "blocked", "dropped"]
OPEN: set[str] = {"todo", "in_progress", "review", "failed", "blocked"}
CLOSED: set[str] = {"done", "dropped"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Attempt(_Model):
    """One attempt: who, when, how it ended and why (observability)."""
    date: dt.date
    agent: str
    outcome: Literal["success", "failure", "replan", "abandoned"]
    summary: str


class Review(_Model):
    file: str                                   # report under docs/reviews/
    verdict: Literal["accept", "changes", "reject"]
    # last round `changes` without blocking defects: the remaining items go to this task
    followup: str = ""


class Gate(_Model):
    """A verification run recorded by `harness task verify`. `commands` (hash of the commands)
    makes a gate stale when the commands change; `tree` (hash of the working tree) says which
    state of the code it covered."""
    date: dt.datetime
    passed: bool
    log: str
    failed: list[str] = Field(default_factory=list)
    commands: str = ""
    tree: str = ""
    host: str = ""


class Resources(_Model):
    gpu: bool = False
    cpus: int = Field(default=0, ge=0)                  # 0 = light work, no heavy compute


class Closure(_Model):
    """Why a task left the open states: a task never just goes quiet (openrig's hot potato)."""
    evidence: str = ""          # done: gate log, review file, numbers
    blocked_on: str = ""        # blocked: owner:<pending id> | external:<thing>
    handed_off_to: str = ""     # dropped or blocked: the task that carries the work on
    reason: str = ""

    @model_validator(mode="after")
    def _something(self) -> Closure:
        if not (self.evidence or self.blocked_on or self.handed_off_to or self.reason):
            raise ValueError("a closure needs evidence, blocked_on, handed_off_to or reason")
        return self


class OwnerGate(_Model):
    """A question only the owner decides (docs/design.md, section 8)."""
    kind: Literal["taste", "challenge", "consent"]
    question: str
    answer: str = ""


class Task(_Model):
    id: str
    objective: str
    title: str
    goal: str
    description: str = ""
    agent: str
    priority: int = Field(2, ge=1, le=3)        # 1 = high
    status: Status = "todo"
    depends_on: list[str] = Field(default_factory=list)
    success: list[str] = Field(default_factory=list)
    failure: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)       # paths the task writes
    context: list[str] = Field(default_factory=list)     # note ids, path or path#heading
    tags: list[str] = Field(default_factory=list)        # memory tags: their digest is included
    validation: list[str] = Field(default_factory=list)  # shell commands, from the root
    resources: Resources = Field(default_factory=Resources)
    review_required: bool = False
    max_attempts: int = Field(2, ge=1, le=5)
    attempts: list[Attempt] = Field(default_factory=list)
    reviews: list[Review] = Field(default_factory=list)
    gates: list[Gate] = Field(default_factory=list)
    owner_gate: OwnerGate | None = None
    closure: Closure | None = None
    results: str = ""
    handoff: str = ""                           # what later tasks must know
    started: dt.datetime | None = None          # set by `harness task start`
    closed: dt.datetime | None = None           # set by `harness task close`

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", v):
            raise ValueError("id in lowercase letters, digits and dashes")
        return v


class Objective(_Model):
    id: str
    goal: str
    status: Literal["active", "done", "paused", "dropped"] = "active"
    success: list[str] = Field(default_factory=list)
    stop: list[str] = Field(default_factory=list)   # stop conditions without success


class Graph(_Model):
    version: Literal[1] = 1
    objectives: list[Objective] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)

    def task(self, task_id: str) -> Task:
        for t in self.tasks:
            if t.id == task_id:
                return t
        raise KeyError(f"unknown task: {task_id}")

    def objective(self, objective_id: str) -> Objective:
        for o in self.objectives:
            if o.id == objective_id:
                return o
        raise KeyError(f"unknown objective: {objective_id}")


def load(path: Path) -> Graph:
    """The graph; an invalid file raises errors.FileFormatError (file, location, cause)."""
    label = _label(path)
    data = errors.load_yaml(path, label) or {}
    try:
        return Graph.model_validate(data)
    except ValidationError as e:
        raise errors.from_validation(label, e, data) from e


def _label(path: Path) -> str:
    """`docs/tasks/graph.yaml` when the path is inside a project, the path otherwise."""
    parts = path.resolve().parts
    return "/".join(parts[-3:]) if parts[-3:-1] == ("docs", "tasks") else str(path)


def dump(graph: Graph) -> str:
    data = graph.model_dump(mode="json", exclude_defaults=True)
    data = {"version": 1, "objectives": data.get("objectives", []), "tasks": data.get("tasks", [])}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    with path.with_suffix(path.suffix + ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def update(path: Path, change: Callable[[Graph], None]) -> Graph:
    """Re-read the graph under a lock, apply `change`, write atomically: a write made during a
    long verification (another `verify`, the orchestrator) is not lost."""
    with _locked(path):
        graph = load(path)
        change(graph)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        os.close(fd)
        Path(tmp).write_text(dump(graph), encoding="utf-8")
        os.chmod(tmp, path.stat().st_mode & 0o777)      # mkstemp creates 0600
        os.replace(tmp, path)
    return graph
