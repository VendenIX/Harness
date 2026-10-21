"""Memory notes: schema, loading, lint, digest, creation and index."""

from __future__ import annotations

import datetime as dt
import difflib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

NoteType = Literal["decision", "pitfall", "experiment", "lesson"]
Stage = Literal["wip", "provisional", "established", "canonical", "superseded", "retired"]

# type -> (id prefix, folder)
TYPES: dict[str, tuple[str, str]] = {
    "decision": ("D", "decisions"),
    "pitfall": ("P", "pitfalls"),
    "experiment": ("EXP", "experiments"),
    "lesson": ("L", "lessons"),
}
PREFIX_TYPE = {prefix: t for t, (prefix, _) in TYPES.items()}
ID = re.compile(r"^(D|P|EXP|L)-(\d{3,})$")
STAGES: list[str] = ["wip", "provisional", "established", "canonical", "superseded", "retired"]
WARRANTED = {"established", "canonical"}       # stages that must carry their warrant
TAG = re.compile(r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)+$")
LINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
NAMESPACE = re.compile(r"^\s*[-*]\s+`([a-z0-9][a-z0-9-]*)/`", re.M)
STATE_MAX_LINES = 80
SPECIAL = {"README.md", "state.md", "ontology.md", "INDEX.md"}


class NoteMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    type: NoteType
    title: str
    date: dt.date
    stage: Stage = "wip"
    source: Literal["owner", "observed", "experiment", "inferred", "cross-project"] = "observed"
    confidence: Literal["low", "medium", "high"] = "medium"
    tags: list[str] = Field(default_factory=list)
    warrant: str = ""
    applies_when: str = ""
    supersedes: list[str] = Field(default_factory=list)
    superseded_by: str | None = None

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID.match(v):
            raise ValueError("id must look like D-001, P-001, EXP-001 or L-001")
        return v


@dataclass(frozen=True)
class Note:
    path: Path
    meta: NoteMeta
    body: str

    @property
    def stem(self) -> str:
        return self.path.stem


@dataclass(frozen=True)
class Issue:
    level: Literal["error", "warning"]
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


def split_frontmatter(text: str) -> tuple[dict[str, object] | None, str]:
    if not text.startswith("---\n"):
        return None, text
    end = text.find("\n---", 4)
    if end < 0:
        return None, text
    data = yaml.safe_load(text[4:end]) or {}
    body = text[end + 4:].lstrip("\n")
    return (data if isinstance(data, dict) else None), body


def note_files(memory: Path) -> list[Path]:
    return sorted(p for _, folder in TYPES.values() for p in (memory / folder).glob("*.md"))


def load_notes(memory: Path) -> tuple[list[Note], list[Issue]]:
    notes: list[Note] = []
    issues: list[Issue] = []
    for path in note_files(memory):
        where = str(path.relative_to(memory))
        try:
            data, body = split_frontmatter(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            issues.append(Issue("error", where, f"invalid YAML frontmatter: {e}"))
            continue
        if data is None:
            issues.append(Issue("error", where, "no frontmatter (--- … ---) at the top"))
            continue
        try:
            notes.append(Note(path, NoteMeta.model_validate(data), body))
        except ValidationError as e:
            for err in e.errors():
                field = ".".join(str(x) for x in err["loc"])
                issues.append(Issue("error", where, f"{field}: {err['msg']}"))
    return notes, issues


def namespaces(memory: Path) -> set[str]:
    ontology = memory / "ontology.md"
    if not ontology.is_file():
        return set()
    return set(NAMESPACE.findall(ontology.read_text(encoding="utf-8")))


def find(memory: Path, ref: str) -> Note | None:
    """The note with this id (`D-001`) or file stem (`D-001-some-title`)."""
    notes, _ = load_notes(memory)
    return next((n for n in notes if ref in (n.meta.id, n.stem)), None)


def lint(memory: Path) -> list[Issue]:
    notes, issues = load_notes(memory)
    by_id: dict[str, list[Note]] = {}
    for n in notes:
        by_id.setdefault(n.meta.id, []).append(n)
    stems = {n.stem: n for n in notes}
    # any Markdown file of the vault can be a link target
    files = {p.stem for p in memory.rglob("*.md")}
    declared = namespaces(memory)

    for note_id, same in sorted(by_id.items()):
        if len(same) > 1:
            paths = ", ".join(str(n.path.relative_to(memory)) for n in same)
            issues.append(Issue("error", note_id, f"id used by several notes: {paths}"))

    values: dict[str, set[str]] = {}
    for n in notes:
        m, where = n.meta, str(n.path.relative_to(memory))
        prefix, folder = TYPES[m.type]
        if not m.id.startswith(prefix + "-"):
            issues.append(Issue("error", where, f"a {m.type} id starts with {prefix}-"))
        if n.path.parent.name != folder:
            issues.append(Issue("error", where, f"a {m.type} lives in {folder}/"))
        if not (n.stem == m.id or n.stem.startswith(m.id + "-")):
            issues.append(Issue("error", where, f"file name must start with its id {m.id}"))
        if m.stage in WARRANTED and not m.warrant.strip():
            issues.append(Issue("error", where, f"stage {m.stage} requires a warrant "
                                "(the evidence, compressed)"))
        if m.stage == "superseded" and not m.superseded_by:
            issues.append(Issue("error", where, "superseded without superseded_by"))
        for ref in [*m.supersedes, *([m.superseded_by] if m.superseded_by else [])]:
            if ref not in by_id:
                issues.append(Issue("error", where, f"unknown note {ref}"))
        if m.superseded_by in by_id and m.id not in by_id[m.superseded_by][0].meta.supersedes:
            issues.append(Issue("warning", where, f"{m.superseded_by} does not list {m.id} in "
                                "supersedes"))
        for tag in m.tags:
            if not TAG.match(tag):
                issues.append(Issue("error", where, f"tag {tag!r} must be namespace/value "
                                    "in lowercase kebab-case"))
                continue
            ns, _, value = tag.partition("/")
            if ns not in declared:
                issues.append(Issue("error", where, f"tag namespace {ns}/ is not declared in "
                                    "ontology.md"))
            values.setdefault(ns, set()).add(value)
        for target in LINK.findall(n.body):
            target = target.strip()
            if target in files:
                continue
            hint = ""
            if ID.match(target) and target in by_id:
                hint = f" (Obsidian links by file name: use [[{by_id[target][0].stem}]])"
            elif close := difflib.get_close_matches(target, list(stems), n=1):
                hint = f" (did you mean [[{close[0]}]]?)"
            issues.append(Issue("error", where, f"unresolved link [[{target}]]{hint}"))

    # drift guard: two values of one namespace that differ by a few letters
    for ns, vals in sorted(values.items()):
        seen: list[str] = []
        for v in sorted(vals):
            for w in seen:
                if _alike(v, w):
                    issues.append(Issue("warning", f"tags {ns}/", f"{ns}/{w} and {ns}/{v} look "
                                        "like the same tag: keep one"))
            seen.append(v)

    state = memory / "state.md"
    if state.is_file() and len(state.read_text(encoding="utf-8").splitlines()) > STATE_MAX_LINES:
        issues.append(Issue("warning", "state.md", f"longer than {STATE_MAX_LINES} lines: "
                            "move details to notes and link them"))
    return issues


def _alike(a: str, b: str) -> bool:
    """Same tag spelled twice: a few letters apart, or one is the other plus a short suffix
    (`render` / `rendering`, `test` / `tests`)."""
    short, long_ = sorted((a, b), key=len)
    return (difflib.SequenceMatcher(None, a, b).ratio() >= 0.85
            or (long_.startswith(short) and len(long_) - len(short) <= 3 and len(short) >= 4))


def _stage_rank(stage: str) -> int:
    return STAGES.index(stage)


def select(notes: list[Note], tags: list[str] | None = None, types: list[str] | None = None,
           min_stage: str | None = None, include_retired: bool = False) -> list[Note]:
    """Notes matching any of `tags` (a tag also matches its sub-tags), of the given types, at
    or above `min_stage`. Superseded and retired notes are left out unless asked for."""
    out: list[Note] = []
    for n in notes:
        m = n.meta
        if not include_retired and m.stage in ("superseded", "retired"):
            continue
        if types and m.type not in types:
            continue
        if min_stage and _stage_rank(m.stage) < _stage_rank(min_stage):
            continue
        if tags and not any(t == w or t.startswith(w + "/") for t in m.tags for w in tags):
            continue
        out.append(n)
    return sorted(out, key=lambda n: (list(TYPES).index(n.meta.type), n.meta.id))


def digest(notes: list[Note]) -> str:
    """One line per note: what an agent needs to decide whether to read it."""
    lines = []
    for n in notes:
        m = n.meta
        when = f" (when: {m.applies_when})" if m.applies_when else ""
        lines.append(f"- {m.id} [{m.type}, {m.stage}] {m.title}{when}")
    return "\n".join(lines)


STEM_ID = re.compile(r"^(D|P|EXP|L)-(\d{3,})(?:-|$)")


def next_id(memory: Path, note_type: str) -> str:
    """Next free id of a type; ids are never reused, so the maximum counts, not the gaps."""
    prefix, _ = TYPES[note_type]
    used = [int(m.group(2)) for p in note_files(memory)
            if (m := STEM_ID.match(p.stem)) and m.group(1) == prefix]
    return f"{prefix}-{(max(used) + 1 if used else 1):03d}"


def slugify(title: str, max_words: int = 6) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return "-".join(words[:max_words]) or "note"


BODY_TEMPLATES = {
    "decision": "## Context\n\n\n## Decision\n\n\n## Consequences\n\n",
    "pitfall": "## Symptom\n\n\n## Cause\n\n\n## Fix\n\n",
    "experiment": ("## Hypothesis\n\n\n## Setup\n\n\n## Results\n\n\n## Conclusion\n\n"),
    "lesson": "## Cue\n\n\n## Lesson\n\n\n## Evidence\n\n",
}


def new_note(memory: Path, note_type: str, title: str, tags: list[str] | None = None,
             source: str = "observed", applies_when: str = "",
             today: dt.date | None = None) -> Path:
    note_id = next_id(memory, note_type)
    _, folder = TYPES[note_type]
    meta = NoteMeta(id=note_id, type=note_type,  # type: ignore[arg-type]
                    title=title, date=today or dt.date.today(), tags=tags or [],
                    source=source, applies_when=applies_when)  # type: ignore[arg-type]
    data = meta.model_dump(mode="json")
    if not data["superseded_by"]:
        del data["superseded_by"]
    front = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    path = memory / folder / f"{note_id}-{slugify(title)}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{front}---\n# {title}\n\n{BODY_TEMPLATES[note_type]}",
                    encoding="utf-8")
    return path


def index(memory: Path) -> str:
    """INDEX.md: every note as a wikilink, grouped by type, in id order."""
    notes, _ = load_notes(memory)
    lines = ["# Memory index", "",
             "Generated by `harness mem index`; do not edit by hand.", ""]
    for note_type, (_, folder) in TYPES.items():
        group = sorted((n for n in notes if n.meta.type == note_type), key=lambda n: n.meta.id)
        if not group:
            continue
        lines += [f"## {folder.capitalize()}", ""]
        for n in group:
            m = n.meta
            tags = " ".join(f"#{t}" for t in m.tags)
            lines.append(f"- [[{n.stem}]] {m.title} · {m.stage}" + (f" · {tags}" if tags else ""))
        lines.append("")
    return "\n".join(lines)
