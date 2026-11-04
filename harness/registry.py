"""Machine-wide registry of projects (`~/.harness/projects.yaml`, or `$HARNESS_HOME`).

Milestone M1 only records projects; windows, priorities and resources (docs/design.md,
section 6) are written by the owner and used by the supervisor from M4 on. The sandbox switch
of a project (`sandbox: true`, D-016) lives here, set by `harness sandbox <project> on|off`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from harness import errors


def home() -> Path:
    return Path(os.environ.get("HARNESS_HOME", Path.home() / ".harness"))


def path() -> Path:
    return home() / "projects.yaml"


class RegistryError(ValueError):
    """A registry operation the owner must resolve by hand (a root under two names): one
    line, naming the entries involved."""


def load() -> dict[str, Any]:
    """The registry, `defaults` and `projects` always mappings (a missing file, an empty file
    or `projects:` with no value read as none). Invalid YAML or a wrong shape is a one-line
    errors.FileFormatError (no traceback; it quotes nothing of the file)."""
    p = path()
    data = errors.load_yaml(p) if p.is_file() else None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise errors.FileFormatError(p, [f"top level must be a mapping, got {type(data).__name__}"])
    for key in ("defaults", "projects"):
        if data.get(key) is None:
            data[key] = {"free_cpus": 4, "max_sessions": 2} if key == "defaults" else {}
        elif not isinstance(data[key], dict):
            raise errors.FileFormatError(
                p, [f"{key}: must be a mapping, got {type(data[key]).__name__}"])
    return data


def _resolved(item: Any) -> Path | None:
    if not isinstance(item, dict) or not item.get("path"):
        return None
    return Path(str(item["path"])).expanduser().resolve()


def _matching(data: dict[str, Any], root: Path) -> list[tuple[str, dict[str, Any]]]:
    root = root.expanduser().resolve()
    return [(str(name), item) for name, item in data["projects"].items()
            if _resolved(item) == root]


def resolve(project: str | Path, data: dict[str, Any] | None = None
            ) -> tuple[Path | None, list[tuple[str, dict[str, Any]]]]:
    """The single place a project, given by its registry name or its path, is looked up:
    (its resolved root, every registry entry whose path is that root, in file order). A name
    is turned into its entry's path first, so every entry sharing the root comes back too.
    (None, []) when nothing matches."""
    data = load() if data is None else data
    item = data["projects"].get(str(project)) if isinstance(project, str) else None
    root = _resolved(item) if isinstance(item, dict) else Path(project).expanduser().resolve()
    if root is None:
        return None, []
    found = _matching(data, root)
    return (root, found) if found else (None, [])


def register(name: str, root: Path) -> bool:
    """Add a project with no window (the supervisor never starts it until the owner adds
    one). Returns False when it was already registered under this name. Raises RegistryError
    when its root is registered under another name: two entries for one root could disagree on
    the sandbox switch (D-016)."""
    data = load()
    if name in data["projects"]:
        return False
    others = [n for n, _ in _matching(data, root)]
    if others:
        raise RegistryError(f"{root} is already registered in {path()} as "
                            f"{', '.join(others)}; not adding it as {name}")
    data["projects"][name] = {"path": str(root), "windows": [], "gpu": False, "cpus": 8}
    _save(data)
    return True


def _save(data: dict[str, Any]) -> None:
    path().parent.mkdir(parents=True, exist_ok=True)
    path().write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                      encoding="utf-8")


def entry(root: Path) -> tuple[str | None, dict[str, Any], int]:
    """(name, entry, free_cpus floor) of the project whose registered path is `root`;
    (None, {}, floor) when it is not registered. Several entries for the root (a registry
    written before register() refused it) merge to the safer values: the smallest `cpus`, and
    `sandbox` on if any entry has it on."""
    data = load()
    free = int(data["defaults"].get("free_cpus", 4))
    _root, found = resolve(root, data)
    if not found:
        return None, {}, free
    name, first = found[0]
    merged = dict(first)
    cpus = [item["cpus"] for _, item in found if isinstance(item.get("cpus"), int)]
    if cpus:
        merged["cpus"] = min(cpus)
    merged["sandbox"] = any(item.get("sandbox") is True for _, item in found)
    return name, merged, free


def sandbox_on(root: Path) -> bool:
    """D-016: whether the project at `root` runs its unattended sessions in the bwrap wall.
    Read only here, in the owner's registry (never bound in a wall), never from the project's
    own files, so a session cannot turn the wall off. Absent or unregistered: off (D-015).
    Fails closed: on when any entry for the root is on. A broken registry raises
    errors.FileFormatError (callers decide; nothing reads it as off)."""
    return entry(root)[1].get("sandbox") is True


def single(project: str | Path, data: dict[str, Any] | None = None
           ) -> tuple[str, dict[str, Any], Path]:
    """(name, entry, resolved root) of the one registry entry for `project` (name or path,
    looked up by resolve). Raises KeyError when none matches, RegistryError (one line naming
    every entry) when its root is registered more than once."""
    root, found = resolve(project, data)
    if root is None:
        raise KeyError(str(project))
    if len(found) > 1:
        raise RegistryError(
            f"{root} is registered {len(found)} times in {path()} "
            f"({', '.join(n for n, _ in found)}); keep one entry, then rerun")
    return found[0][0], found[0][1], root


def set_sandbox(project: str | Path, on: bool) -> tuple[str, Path]:
    """Set the sandbox switch of a registered project, given by its registry name or its path.
    Returns (name, root). Raises like single(), writing nothing then."""
    data = load()
    name, item, root = single(project, data)
    item["sandbox"] = on
    _save(data)
    return name, root
