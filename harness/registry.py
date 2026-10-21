"""Machine-wide registry of projects (`~/.harness/projects.yaml`, or `$HARNESS_HOME`).

Milestone M1 only records projects; windows, priorities and resources (docs/design.md,
section 6) are written by the owner and used by the supervisor from M4 on.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml


def home() -> Path:
    return Path(os.environ.get("HARNESS_HOME", Path.home() / ".harness"))


def path() -> Path:
    return home() / "projects.yaml"


def load() -> dict[str, Any]:
    p = path()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None
    data = data or {}
    data.setdefault("defaults", {"free_cpus": 4, "max_sessions": 2})
    data.setdefault("projects", {})
    return data


def register(name: str, root: Path) -> bool:
    """Add a project with no window (the supervisor never starts it until the owner adds
    one). Returns False when it was already registered."""
    data = load()
    if name in data["projects"]:
        return False
    data["projects"][name] = {"path": str(root), "windows": [], "gpu": False, "cpus": 8}
    path().parent.mkdir(parents=True, exist_ok=True)
    path().write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                      encoding="utf-8")
    return True
