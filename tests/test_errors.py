from __future__ import annotations

import subprocess
import sys

import pytest
import yaml

from harness import errors
from harness import project as proj
from harness.tasks.model import load


def cli(p: proj.Project, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "harness.cli", *args], cwd=p.root,
                          capture_output=True, text=True, check=False)


def write_task(p: proj.Project, context: str) -> None:
    p.graph.write_text(
        "version: 1\nobjectives:\n- id: o1\n  goal: demo\ntasks:\n"
        "- id: first-task\n  objective: o1\n  title: t\n  goal: g\n  agent: implementer\n"
        f"  files: [src/a.py]\n  context:\n  - {context}\n", encoding="utf-8")


def test_unquoted_colon_gives_one_readable_line(project: proj.Project) -> None:
    write_task(project, "docs/design.md#13. Safety: sandbox")
    done = cli(project, "task", "check")
    assert done.returncode == 1
    assert "Traceback" not in done.stderr and "Traceback" not in done.stdout
    line = done.stderr.strip()
    assert len(line.splitlines()) == 1, line
    assert line.startswith("error: docs/tasks/graph.yaml: tasks[0] (first-task).context[0]:")
    assert "quote" in line


def test_yaml_syntax_error_gives_line_and_column(project: proj.Project) -> None:
    project.graph.write_text("version: 1\ntasks: [a, b\n", encoding="utf-8")
    done = cli(project, "task", "status")
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert "docs/tasks/graph.yaml: not valid YAML: line" in done.stderr
    assert "column" in done.stderr


def test_invalid_project_yaml_is_named(project: proj.Project) -> None:
    config = project.root / proj.CONFIG
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["max_parallel"] = 99
    data["colour"] = "blue"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    done = cli(project, "task", "status")
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert ".harness/project.yaml: 2 problems" in done.stderr
    assert "max_parallel" in done.stderr and "colour" in done.stderr


def test_valid_graph_loads_as_before(project: proj.Project) -> None:
    write_task(project, '"docs/design.md#13. Safety: sandbox"')
    t = load(project.graph).task("first-task")
    assert t.context == ["docs/design.md#13. Safety: sandbox"]


def test_loader_raises_file_format_error(project: proj.Project) -> None:
    write_task(project, "a: b")
    with pytest.raises(errors.FileFormatError) as e:
        load(project.graph)
    assert e.value.path == "docs/tasks/graph.yaml" and len(e.value.problems) == 1


def test_hook_stays_silent_on_an_invalid_project_yaml(project: proj.Project) -> None:
    config = project.root / proj.CONFIG
    config.write_text(config.read_text(encoding="utf-8") + "compute: {free_cpus: -1}\n",
                      encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "harness.cli", "hook", "stop"], cwd=project.root,
                          input='{"session_id": "s"}', capture_output=True, text=True,
                          check=False)
    assert done.returncode == 0 and done.stdout.strip() == "", (done.stdout, done.stderr)
