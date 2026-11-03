"""Readable errors for the YAML files Harness reads (graph, project configuration): the file,
the location and the cause in a few lines, instead of a traceback an agent has to decode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError


class FileFormatError(ValueError):
    """A Harness file that is not valid YAML or does not match its schema. A ValueError, as
    the pydantic error it replaces was: callers that catch ValueError (the hooks) still do."""

    def __init__(self, path: Path | str, problems: list[str]) -> None:
        self.path = str(path)
        self.problems = problems
        super().__init__(str(self))

    def __str__(self) -> str:
        if len(self.problems) == 1:
            return f"{self.path}: {self.problems[0]}"
        return f"{self.path}: {len(self.problems)} problems\n" + "\n".join(
            f"  - {p}" for p in self.problems)


def _where(loc: tuple[int | str, ...], data: Any) -> str:
    """`tasks[0] (an-id).context[1]` from a pydantic location and the raw data."""
    out = ""
    node = data
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
            node = node[part] if isinstance(node, list) and part < len(node) else None
            if isinstance(node, dict) and isinstance(node.get("id"), str):
                out += f" ({node['id']})"
        else:
            out += ("." if out else "") + part
            node = node.get(part) if isinstance(node, dict) else None
    return out or "(top level)"


def _short(value: Any, limit: int = 80) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def from_validation(path: Path | str, error: ValidationError, data: Any) -> FileFormatError:
    problems = []
    for e in error.errors():
        line = f"{_where(tuple(e['loc']), data)}: {e['msg']}"
        if "input" in e and e["type"] not in ("missing",):
            line += f" (got {_short(e['input'])})"
        if e["type"] == "string_type" and isinstance(e.get("input"), dict):
            line += ("; hint: YAML read 'a: b' as a mapping: quote a string that contains "
                     "': ' or ' #'")
        problems.append(line)
    return FileFormatError(path, problems)


def from_yaml(path: Path | str, error: yaml.YAMLError) -> FileFormatError:
    mark = getattr(error, "problem_mark", None)
    problem = getattr(error, "problem", None) or str(error).splitlines()[0]
    where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
    return FileFormatError(path, [f"not valid YAML: {where}{problem}"])


def load_yaml(path: Path, label: str | None = None) -> Any:
    """Parse a YAML file, raising FileFormatError (named `label`, default the path)."""
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise from_yaml(label or path, e) from e
