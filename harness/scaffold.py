"""Project scaffolding: `harness init` creates what is missing from the templates, never
overwriting; `harness upgrade` rewrites only the managed blocks of existing files.

Template paths use `dot-` for a leading dot (`dot-claude/` -> `.claude/`) so packaging keeps
them. Text between `<!-- harness:managed begin NAME -->` and `<!-- harness:managed end NAME -->`
belongs to Harness; everything else belongs to the project.
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from harness import __version__
from harness import visibility as vis

BLOCK = re.compile(
    r"(?P<begin><!-- harness:managed begin (?P<name>[a-z0-9-]+)[^>]*-->\n)"
    r"(?P<body>.*?)"
    r"(?P<end><!-- harness:managed end (?P=name) -->)", re.S)
MERGE_LINES = {".gitignore"}      # files completed line by line instead of created whole
MERGE_JSON = {".claude/settings.json"}   # Harness hooks and env keys added, the rest kept

PROFILES: dict[str, dict[str, str]] = {
    "generic": {"commands": "# project commands: to be written"},
    "python": {"commands": "ruff check .\nmypy src\npytest -q"},
    "node": {"commands": "npm ci\nnpm run lint\nnpm test"},
}


@dataclass
class Report:
    created: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)


def _templates() -> Path:
    return Path(str(resources.files("harness") / "templates" / "project"))


def _target(rel: Path) -> Path:
    return Path(*[("." + p[4:]) if p.startswith("dot-") else p for p in rel.parts])


def render(text: str, values: dict[str, str]) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m.group(1), m.group(0)), text)


def template_files(values: dict[str, str]) -> dict[Path, str]:
    """Rendered templates by path relative to the project root."""
    base = _templates()
    out: dict[Path, str] = {}
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[_target(path.relative_to(base))] = render(path.read_text(encoding="utf-8"),
                                                          values)
    return out


def _values(root: Path, name: str, profile: str, path_prepend: list[str],
            visibility: str = "private") -> dict[str, str]:
    if profile not in PROFILES:
        raise SystemExit(f"unknown profile {profile!r} (profiles: {', '.join(PROFILES)})")
    return {"name": name, "date": dt.date.today().isoformat(), "version": __version__,
            "profile": profile, "commands": PROFILES[profile]["commands"],
            "path_prepend": yaml.safe_dump(path_prepend, default_flow_style=True).strip(),
            "visibility": visibility}


def merge_settings(current: dict[str, Any], wanted: dict[str, Any]) -> dict[str, Any]:
    """`current` with the env keys, permission rules and hook commands of `wanted` it lacks;
    everything else, and every value the project set, stays the project's."""
    out: dict[str, Any] = json.loads(json.dumps(current))
    perms = out.setdefault("permissions", {})
    for kind, rules in (wanted.get("permissions") or {}).items():
        have_rules = perms.setdefault(kind, [])
        have_rules += [r for r in rules if r not in have_rules]
    if not perms:
        del out["permissions"]
    env = out.setdefault("env", {})
    for key, value in (wanted.get("env") or {}).items():
        env.setdefault(key, value)
    if not env:
        del out["env"]
    hooks = out.setdefault("hooks", {})
    for event, groups in (wanted.get("hooks") or {}).items():
        have = hooks.setdefault(event, [])
        commands = {h.get("command") for grp in have for h in grp.get("hooks", [])}
        for grp in groups:
            if not any(h.get("command") in commands for h in grp.get("hooks", [])):
                have.append(grp)
    if not hooks:
        del out["hooks"]
    return out


def _merged_json(dest: Path, text: str) -> str | None:
    """New text of an existing settings file, or None when it already has everything (or is
    not valid JSON: then it is left to the owner)."""
    try:
        current = json.loads(dest.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    merged = merge_settings(current, json.loads(text))
    return None if merged == current else json.dumps(merged, indent=2) + "\n"


def init(root: Path, name: str | None = None, profile: str = "generic",
         path_prepend: list[str] | None = None, visibility: str = "private") -> Report:
    """Create what is missing. `visibility` applies to a new project; an existing
    project.yaml keeps its own (absent: tracked, the behaviour it was created with)."""
    from harness import project as proj

    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if visibility not in vis.MODES:
        raise SystemExit(f"unknown visibility {visibility!r} ({', '.join(vis.MODES)})")
    config = root / proj.CONFIG
    if config.is_file():
        visibility = proj.load(root).config.git.visibility
    values = _values(root, name or root.name, profile, path_prepend or [], visibility)
    report = Report()
    for rel, text in template_files(values).items():
        dest = root / rel
        if str(rel) in MERGE_LINES and visibility == "private":
            continue                    # the ignore lines go to .git/info/exclude
        if str(rel) in MERGE_LINES and dest.exists():
            have = dest.read_text(encoding="utf-8").splitlines()
            missing = [ln for ln in text.splitlines() if ln and ln not in have]
            if missing:
                sep = "" if not have or have[-1] == "" else "\n"
                dest.write_text(dest.read_text(encoding="utf-8") + sep + "\n".join(missing)
                                + "\n", encoding="utf-8")
                report.updated.append(str(rel))
            else:
                report.kept.append(str(rel))
            continue
        if str(rel) in MERGE_JSON and dest.is_file():
            if (merged := _merged_json(dest, text)) is not None:
                dest.write_text(merged, encoding="utf-8")
                report.updated.append(str(rel))
            else:
                report.kept.append(str(rel))
            continue
        if dest.exists() or dest.is_symlink():
            report.kept.append(str(rel))
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        report.created.append(str(rel))
    claude = root / "CLAUDE.md"
    if not claude.exists() and not claude.is_symlink():
        os.symlink("AGENTS.md", claude)
        report.created.append("CLAUDE.md -> AGENTS.md")
    elif not claude.is_symlink():
        report.notes.append("CLAUDE.md exists as a file: merge it into AGENTS.md and replace it "
                            "with a symlink (`ln -sf AGENTS.md CLAUDE.md`) when ready")
    report.notes += vis.setup(root, visibility)
    return report


def _blocks(text: str) -> dict[str, str]:
    return {m.group("name"): m.group("body") for m in BLOCK.finditer(text)}


def upgrade(root: Path, apply: bool = False) -> Report:
    """Rewrite managed blocks from the current templates; create missing template files.
    Without `apply`, only report the diff."""
    from harness import project as proj

    p = proj.load(root)
    cfg = p.config
    values = _values(p.root, cfg.name, cfg.profile, cfg.path_prepend, cfg.git.visibility)
    report = Report()
    for rel, text in template_files(values).items():
        dest = p.root / rel
        wanted = _blocks(text)
        if str(rel) in MERGE_LINES and cfg.git.visibility == "private":
            continue                    # private: ignore lines live in .git/info/exclude
        if str(rel) in MERGE_LINES and dest.exists():
            lines = dest.read_text(encoding="utf-8").splitlines()
            missing = [ln for ln in text.splitlines() if ln and ln not in lines]
            if missing:
                report.updated.append(str(rel))
                report.diffs.append(f"{rel}: add lines\n" + "\n".join(f"+{m}" for m in missing))
                if apply:
                    sep = "" if not lines or lines[-1] == "" else "\n"
                    dest.write_text(dest.read_text(encoding="utf-8") + sep + "\n".join(missing)
                                    + "\n", encoding="utf-8")
            continue
        if str(rel) in MERGE_JSON and dest.is_file():
            if (merged := _merged_json(dest, text)) is not None:
                current = dest.read_text(encoding="utf-8")
                report.updated.append(str(rel))
                report.diffs.append("".join(difflib.unified_diff(
                    current.splitlines(keepends=True), merged.splitlines(keepends=True),
                    f"a/{rel}", f"b/{rel}")))
                if apply:
                    dest.write_text(merged, encoding="utf-8")
            continue
        if not dest.exists():
            if str(rel) not in MERGE_LINES:
                report.created.append(str(rel))
                if apply:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(text, encoding="utf-8")
            continue
        if not wanted:
            continue
        current = dest.read_text(encoding="utf-8")
        have = _blocks(current)
        new = current
        for block, body in wanted.items():
            if block not in have:
                report.notes.append(f"{rel}: managed block {block!r} missing (removed by hand?): "
                                    "not reinserted")
                continue
            if have[block] != body:
                new = BLOCK.sub(lambda m, b=block, body=body: (  # type: ignore[misc]
                    m.group("begin") + body + m.group("end")) if m.group("name") == b
                    else m.group(0), new)
        if new != current:
            report.updated.append(str(rel))
            report.diffs.append("".join(difflib.unified_diff(
                current.splitlines(keepends=True), new.splitlines(keepends=True),
                f"a/{rel}", f"b/{rel}")))
            if apply:
                dest.write_text(new, encoding="utf-8")
    if apply and cfg.harness_version != __version__:
        config = p.root / proj.CONFIG
        config.write_text(re.sub(r"^harness_version: .*$", f"harness_version: {__version__}",
                                 config.read_text(encoding="utf-8"), flags=re.M),
                          encoding="utf-8")
    return report
