from __future__ import annotations

import datetime as dt
from pathlib import Path

from harness import project as proj
from harness.memory import notes as mem


def messages(memory: Path) -> str:
    return "\n".join(str(i) for i in mem.lint(memory))


def test_new_notes_get_increasing_ids_and_lint_clean(project: proj.Project) -> None:
    a = mem.new_note(project.memory, "decision", "Use a canvas for pixels!", tags=["area/ui"],
                     today=dt.date(2026, 10, 21))
    b = mem.new_note(project.memory, "decision", "Second one")
    p = mem.new_note(project.memory, "pitfall", "A trap")
    assert a.name == "D-001-use-a-canvas-for-pixels.md"
    assert b.name.startswith("D-002-") and p.name.startswith("P-001-")
    assert mem.lint(project.memory) == []
    note = mem.find(project.memory, "D-001")
    assert note and note.meta.date == dt.date(2026, 10, 21) and note.meta.stage == "wip"


def test_ids_are_never_reused(project: proj.Project) -> None:
    mem.new_note(project.memory, "decision", "one")
    two = mem.new_note(project.memory, "decision", "two")
    three = two.rename(two.with_name("D-003-two.md"))
    three.write_text(three.read_text().replace("id: D-002", "id: D-003"))
    assert mem.next_id(project.memory, "decision") == "D-004"


def test_lint_rules(project: proj.Project) -> None:
    folder = project.memory / "decisions"
    (folder / "D-001-a.md").write_text(
        "---\nid: D-001\ntype: decision\ntitle: A\ndate: 2026-10-21\nstage: established\n"
        "tags: [area/render, area/rendering, colour/red, Bad_Tag]\n---\n"
        "See [[D-002]] and [[D-00-b]] and [[README]].\n")
    (folder / "D-002-b.md").write_text(
        "---\nid: D-002\ntype: decision\ntitle: B\ndate: 2026-10-21\nstage: superseded\n---\n")
    (folder / "P-001-misplaced.md").write_text(
        "---\nid: P-001\ntype: pitfall\ntitle: C\ndate: 2026-10-21\n---\n")
    (folder / "D-009-broken.md").write_text("no frontmatter\n")
    out = messages(project.memory)
    assert "stage established requires a warrant" in out
    assert "area/render and area/rendering look like the same tag" in out
    assert "tag namespace colour/ is not declared" in out
    assert "tag 'Bad_Tag' must be namespace/value" in out
    assert "unresolved link [[D-002]] (Obsidian links by file name: use [[D-002-b]])" in out
    assert "unresolved link [[D-00-b]] (did you mean [[D-002-b]]?)" in out
    assert "[[README]]" not in out                      # any vault file is a valid target
    assert "superseded without superseded_by" in out
    assert "decisions/P-001-misplaced.md: a pitfall lives in pitfalls/" in out
    assert "D-009-broken.md: no frontmatter" in out


def test_supersede_chain(project: proj.Project) -> None:
    folder = project.memory / "decisions"
    (folder / "D-001-old.md").write_text(
        "---\nid: D-001\ntype: decision\ntitle: Old\ndate: 2026-10-01\nstage: superseded\n"
        "superseded_by: D-002\n---\n")
    (folder / "D-002-new.md").write_text(
        "---\nid: D-002\ntype: decision\ntitle: New\ndate: 2026-10-02\n---\n")
    assert "D-002 does not list D-001 in supersedes" in messages(project.memory)
    notes, _ = mem.load_notes(project.memory)
    assert [n.meta.id for n in mem.select(notes)] == ["D-002"]
    assert [n.meta.id for n in mem.select(notes, include_retired=True)] == ["D-001", "D-002"]


def test_select_by_tag_prefix_type_and_stage(project: proj.Project) -> None:
    mem.new_note(project.memory, "decision", "ui", tags=["area/ui"])
    mem.new_note(project.memory, "pitfall", "canvas", tags=["area/ui/canvas"])
    mem.new_note(project.memory, "pitfall", "data", tags=["area/data"])
    notes, _ = mem.load_notes(project.memory)
    assert [n.meta.id for n in mem.select(notes, tags=["area/ui"])] == ["D-001", "P-001"]
    assert [n.meta.id for n in mem.select(notes, types=["pitfall"])] == ["P-001", "P-002"]
    assert mem.select(notes, min_stage="established") == []


def test_index_lists_notes_as_wikilinks(project: proj.Project) -> None:
    mem.new_note(project.memory, "decision", "Use a canvas", tags=["area/ui"])
    text = mem.index(project.memory)
    assert "- [[D-001-use-a-canvas]] Use a canvas · wip · #area/ui" in text


def test_state_too_long_is_a_warning(project: proj.Project) -> None:
    (project.memory / "state.md").write_text("line\n" * 81)
    issues = mem.lint(project.memory)
    assert [i.level for i in issues] == ["warning"]
