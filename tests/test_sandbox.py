"""The bwrap wall of unattended sessions (harness/sandbox.py, docs/design.md 13).

Pure command building is unit-tested; the isolation properties run real bwrap with ordinary
commands (no claude, no systemd scope) and skip where bwrap is missing. Every fixture lives
under tmp_path; the owner's real paths are only stat-ed, from inside the wall.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from harness import compute, registry, sandbox, scaffold
from harness import project as proj
from tests.conftest import git

HOME = Path.home()
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")
TOKEN = "sk-ant-oat01-fake-test-token"


@pytest.fixture(autouse=True)
def _token(tmp_path: Path) -> Path:
    path = tmp_path / "harness-home" / "secrets" / "claude-oauth-token"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TOKEN + "\n")
    return path


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    """A fake projects root: the project under test and a private sibling."""
    root = tmp_path / "P_R_O_J_E_C_T_S"
    (root / "other").mkdir(parents=True)
    (root / "other" / "secret.txt").write_text("private\n")
    return root


@pytest.fixture
def demo(projects: Path) -> proj.Project:
    root = projects / "demo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    scaffold.init(root, "demo", "generic", visibility="tracked")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "scaffold")
    return proj.load(root)


def inside(p: proj.Project, script: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    session = sandbox.open_session(p, "t")
    return sandbox.run(session, ["bash", "-c", script], timeout=timeout)


# --- pure command building -------------------------------------------------------------


def test_argv_starts_with_the_cpu_scope_and_the_wall(demo: proj.Project) -> None:
    s = sandbox.open_session(demo, "s1")
    argv = s.wall.argv(["claude", "-p", "hi"], token_fd=7)
    n = s.wall.cpus
    assert argv[:7] == ["systemd-run", "--user", "--scope", "--quiet", "-p",
                        f"CPUQuota={n * 100}%", "--"]
    b = argv[7:]
    assert b[:5] == ["bwrap", "--die-with-parent", "--unshare-all", "--share-net",
                     "--new-session"]
    assert "--clearenv" in b and b.index("--clearenv") < b.index("--setenv")
    cpu_list = ",".join(map(str, sorted(os.sched_getaffinity(0))[:n]))
    assert b[-3:] == ["claude", "-p", "hi"] and b[-6:-3][1:] == ["-c", cpu_list]
    assert b[b.index("--args") + 1] == "7"
    # nothing of the owner's home but what the table lists; the token never on argv
    text = " ".join(argv)
    assert "--ro-bind-try" not in text and TOKEN not in text
    assert str(sandbox.token_path()) not in text
    for hidden in (".claude", ".claude.json", ".harness", ".ssh", "Documents"):
        assert f" {HOME / hidden} " not in text and f" {HOME / hidden}/" not in text
    # every bind under the home comes after its tmpfs
    home_tmpfs = b.index(str(HOME)) if str(HOME) in b else -1
    for i, x in enumerate(b):
        if x in ("--bind", "--ro-bind") and b[i + 2].startswith(f"{HOME}/"):
            assert i > home_tmpfs
    sets = {b[i + 1]: b[i + 2] for i, x in enumerate(b) if x == "--setenv"}
    assert sets["HARNESS_RUN"] == "1" and sets["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert sets["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert sets["CLAUDE_CONFIG_DIR"] == str(s.wall.config_dir)
    root = demo.root.resolve()
    assert sets["PIP_CACHE_DIR"] == f"{root}/.harness/cache/pip"
    assert sets["CONDA_PKGS_DIRS"] == (f"{root}/.harness/cache/conda-pkgs,"
                                       f"{HOME}/miniconda3/pkgs")
    assert sets["CONDA_ENVS_DIRS"] == f"{root}/.harness/envs"
    assert all(sets[v] == str(n) for v in compute.THREAD_VARS)
    assert "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in sets
    s.close()


def test_claude_flags_lock_settings_and_mcp() -> None:
    flags = list(sandbox.CLAUDE_FLAGS)
    assert "--strict-mcp-config" in flags and "--mcp-config" not in flags
    settings = json.loads(flags[flags.index("--settings") + 1])
    assert settings["disableClaudeAiConnectors"] is True
    assert settings["autoMemoryEnabled"] is False
    assert settings["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    assert settings["permissions"]["blockWritesOutsideWorkingDirectories"] is True


def test_masks_never_bind_a_missing_path(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("")
    found = {m.path.relative_to(tmp_path).as_posix(): m for m in
             sandbox.project_masks(tmp_path)}
    assert found[".claude"].args() == ["--ro-bind", str(tmp_path / ".claude"),
                                       str(tmp_path / ".claude")]
    assert found[".mcp.json"].args() == ["--ro-bind", "/dev/null", str(tmp_path / ".mcp.json")]
    assert found[".vscode"].args() == ["--tmpfs", str(tmp_path / ".vscode"), "--remount-ro",
                                       str(tmp_path / ".vscode")]
    assert {".git/hooks", ".git/config", "HEAD", "objects", "refs", "config", "hooks",
            ".bashrc", ".zshrc", ".profile", ".gitconfig", ".idea"} <= set(found)
    # no repository: .git itself is masked, so no hook can appear for the owner's next git
    bare = tmp_path / "bare"
    bare.mkdir()
    assert any(m.path == bare / ".git" and m.is_dir and not m.exists
               for m in sandbox.project_masks(bare))


def test_cpus_come_from_the_registry_within_free_cpus(demo: proj.Project,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    assert sandbox.session_cpus(demo, {"cpus": 8}, 4) == 8
    assert sandbox.session_cpus(demo, {"cpus": 64}, 4) == 28      # never past nproc - free
    assert sandbox.session_cpus(demo, {}, 4) == 28
    # the project's free_cpus (session-writable) cannot lower the owner's floor
    low = demo.config.model_copy(update={"compute": proj.ComputeConfig(free_cpus=0)})
    assert sandbox.session_cpus(proj.Project(demo.root, low), {"cpus": 64}, 4) == 28
    high = demo.config.model_copy(update={"compute": proj.ComputeConfig(free_cpus=30)})
    assert sandbox.session_cpus(proj.Project(demo.root, high), {"cpus": 8}, 4) == 2


def test_missing_token_is_a_one_line_error(demo: proj.Project, _token: Path) -> None:
    _token.unlink()
    with pytest.raises(SystemExit) as e:
        sandbox.open_session(demo, "s1")
    msg = str(e.value)
    assert "\n" not in msg and str(_token) in msg and "claude setup-token" in msg
    assert not sandbox.sessions_dir(demo.root).exists()      # nothing prepared


# --- the switch (D-016): the owner's registry, never a project file -------------------------


def test_project_yaml_cannot_change_the_switch(demo: proj.Project,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    """A session can edit .harness/project.yaml: `sandbox: true` there turns nothing on and
    `sandbox: false` turns nothing off; the field is ignored with one line on stderr."""
    config = demo.root / ".harness" / "project.yaml"
    text = config.read_text()
    config.write_text(text + "sandbox: true\n")
    assert proj.load(demo.root).sandbox is False                 # unregistered
    registry.register("demo", demo.root)
    assert proj.load(demo.root).sandbox is False                 # registered, no flag
    err = capsys.readouterr().err
    assert err.count("\n") == 2 and "ignored" in err and "harness sandbox" in err
    registry.set_sandbox("demo", True)
    config.write_text(text + "sandbox: false\n")
    assert proj.load(demo.root).sandbox is True
    assert "ignored" in capsys.readouterr().err
    config.write_text(text)
    assert proj.load(demo.root).sandbox is True and not capsys.readouterr().err


def test_switch_default_is_off(demo: proj.Project) -> None:
    """D-015: no registry, no entry, an entry without the flag, or `off`: no wall."""
    assert not registry.path().exists() and demo.sandbox is False
    registry.register("demo", demo.root)
    assert proj.load(demo.root).sandbox is False
    registry.set_sandbox("demo", True)
    registry.set_sandbox("demo", False)
    assert proj.load(demo.root).sandbox is False
    assert registry.load()["projects"]["demo"]["sandbox"] is False


def test_switch_command_sets_the_registry(demo: proj.Project,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from harness import cli
    monkeypatch.delenv("HARNESS_RUN", raising=False)
    run = CliRunner().invoke
    res = run(cli.app, ["sandbox", "demo", "on"])
    assert res.exit_code == 1 and "not in" in res.output and not registry.path().exists()
    registry.register("demo", demo.root)
    res = run(cli.app, ["sandbox", "demo", "on"])
    assert res.exit_code == 0 and proj.load(demo.root).sandbox is True
    res = run(cli.app, ["sandbox", str(demo.root), "off"])          # by path
    assert res.exit_code == 0 and proj.load(demo.root).sandbox is False
    assert run(cli.app, ["sandbox", "demo"]).output.strip() == "demo: sandbox off"
    before = registry.path().read_bytes()
    res = run(cli.app, ["sandbox", "demo", "maybe"])
    assert res.exit_code == 2 and registry.path().read_bytes() == before


@pytest.mark.parametrize("registered", [False, True])
def test_switch_command_refuses_inside_a_run(demo: proj.Project, registered: bool,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """With HARNESS_RUN set (any session `harness run` starts) the command fails and writes
    nothing, whatever it was asked."""
    from typer.testing import CliRunner

    from harness import cli
    if registered:
        registry.register("demo", demo.root)
    before = registry.path().read_bytes() if registered else None
    monkeypatch.setenv("HARNESS_RUN", "1")
    for argv in (["sandbox", "demo", "off"], ["sandbox", "demo", "on"],
                 ["sandbox", str(demo.root), "off"]):
        res = CliRunner().invoke(cli.app, argv)
        assert res.exit_code == 1 and "refused" in res.output
        assert (registry.path().read_bytes() if registered else registry.path().exists()) \
            == (before if registered else False)
    assert proj.load(demo.root).sandbox is False


def _write_registry(text: str) -> None:
    registry.path().parent.mkdir(parents=True, exist_ok=True)
    registry.path().write_text(text)


def test_register_refuses_a_root_under_another_name(demo: proj.Project) -> None:
    """Review r1 item 1: a re-init under another name no longer creates a second entry for the
    same root (two entries could disagree on the switch)."""
    assert registry.register("old", demo.root) is True
    assert registry.register("old", demo.root) is False             # same name: no-op
    before = registry.path().read_bytes()
    with pytest.raises(registry.RegistryError) as e:
        registry.register("new", demo.root / ".." / "demo")          # same root, other spelling
    assert "\n" not in str(e.value) and "old" in str(e.value)
    assert registry.path().read_bytes() == before
    from typer.testing import CliRunner

    from harness import cli
    res = CliRunner().invoke(cli.app, ["init", str(demo.root), "--name", "new",
                                       "--visibility", "tracked"])
    assert res.exit_code == 1 and "already registered" in res.output
    assert registry.path().read_bytes() == before


def test_duplicate_entries_fail_closed(demo: proj.Project,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Review r1 item 1, its exact reproduction: `old` and `new` both point at the root,
    `harness sandbox new on` used to print "sandbox on" while the run stayed unwalled. Now the
    command refuses (naming both entries, writing nothing) and any entry on turns the wall on."""
    from typer.testing import CliRunner

    from harness import cli
    monkeypatch.delenv("HARNESS_RUN", raising=False)
    _write_registry(f"projects:\n  old: {{path: {demo.root}}}\n"
                    f"  new: {{path: {demo.root}/}}\n")          # written before the refusal
    before = registry.path().read_bytes()
    for argv in (["sandbox", "new", "on"], ["sandbox", "old", "on"],
                 ["sandbox", str(demo.root), "off"], ["sandbox", "new"]):
        res = CliRunner().invoke(cli.app, argv)
        assert res.exit_code == 1, argv
        line = res.output.strip()
        assert "\n" not in line and "old" in line and "new" in line and "2 times" in line
        assert registry.path().read_bytes() == before
    with pytest.raises(registry.RegistryError):
        registry.set_sandbox("new", True)
    assert registry.path().read_bytes() == before
    assert proj.load(demo.root).sandbox is False
    for on in ("old", "new"):                      # either entry on: walled
        _write_registry(f"projects:\n  old: {{path: {demo.root}, sandbox: {on == 'old'}}}\n"
                        f"  new: {{path: {demo.root}, sandbox: {on == 'new'}}}\n")
        assert proj.load(demo.root).sandbox is True
        assert registry.entry(demo.root)[1]["sandbox"] is True


def test_registry_load_tolerates_empty_and_null(demo: proj.Project) -> None:
    for text in ("", "projects:\n", "defaults:\nprojects:\n", "# nothing\n"):
        _write_registry(text)
        data = registry.load()
        assert data["projects"] == {} and data["defaults"]["free_cpus"] == 4
        assert proj.load(demo.root).sandbox is False
    assert registry.register("demo", demo.root) and registry.sandbox_on(demo.root) is False


@pytest.mark.parametrize("text", ["projects: [\n", "projects: [a, b]\n", "- a\n",
                                  "defaults: 3\n"])
def test_corrupt_registry_is_one_line_and_fails_closed(demo: proj.Project, text: str,
                                                       _token: Path) -> None:
    """Review r1 item 2: a broken registry is one FileFormatError line, never read as `off`.
    Graph reads take the walled path (no symlink followed) and still read a regular file, so
    `harness task status` works for every project; `harness run` stops in one line."""
    from harness import errors, runner
    _write_registry(text)
    with pytest.raises(errors.FileFormatError) as e:
        registry.load()
    assert "\n" not in str(e.value) and str(registry.path()) in str(e.value)
    with pytest.raises(errors.FileFormatError):
        proj.load(demo.root).sandbox                                      # noqa: B018
    assert runner.load_graph(proj.load(demo.root)).tasks == []
    env = {**os.environ, "HARNESS_HOME": str(_token.parent.parent)}
    env.pop("HARNESS_RUN", None)
    status = subprocess.run([sys.executable, "-m", "harness.cli", "task", "status"],
                            cwd=demo.root, capture_output=True, text=True, env=env,
                            timeout=60, check=False)
    assert status.returncode == 0 and "Traceback" not in status.stderr + status.stdout
    demo.graph.write_text("version: 1\nobjectives: [{id: o1, goal: g, status: active}]\n"
                          "tasks: [{id: a, objective: o1, title: a, goal: a, "
                          "agent: implementer, files: [a]}]\n")
    done = subprocess.run([sys.executable, "-m", "harness.cli", "run", "--max-sessions", "1"],
                          cwd=demo.root, capture_output=True, text=True, env=env, timeout=60,
                          check=False)
    err = done.stderr.strip()
    assert done.returncode != 0 and "Traceback" not in err
    assert len(err.splitlines()) == 1 and "projects.yaml" in err


def test_corrupt_registry_graph_read_never_follows_a_symlink(demo: proj.Project,
                                                             tmp_path: Path) -> None:
    """Fail closed for a walled project whose registry entry cannot be read: a graph.yaml a
    session replaced by a symlink is not followed."""
    from harness import runner
    secret = tmp_path / "secret.txt"
    secret.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    demo.graph.unlink()
    demo.graph.symlink_to(secret)
    _write_registry("projects: [\n")
    with pytest.raises(sandbox.WallError) as e:
        runner.load_graph(proj.load(demo.root), details=True)
    assert "PRIVATE KEY" not in str(e.value)


def test_cli_run_without_token_prints_one_line_no_traceback(demo: proj.Project,
                                                            _token: Path) -> None:
    _token.unlink()
    registry.register("demo", demo.root)
    registry.set_sandbox("demo", True)                          # D-015, D-016: opt-in
    assert proj.load(demo.root).sandbox is True
    graph = demo.graph
    graph.write_text("version: 1\nobjectives: [{id: o1, goal: g, status: active}]\n"
                     "tasks: [{id: a, objective: o1, title: a, goal: a, agent: implementer, "
                     "files: [a]}]\n")
    env = {**os.environ, "HARNESS_HOME": str(_token.parent.parent)}
    done = subprocess.run([sys.executable, "-m", "harness.cli", "run", "--max-sessions", "1"],
                          cwd=demo.root, capture_output=True, text=True, env=env, timeout=60,
                          check=False)
    assert done.returncode != 0
    err = done.stderr.strip()
    assert "Traceback" not in err and len(err.splitlines()) == 1 and "claude-oauth-token" in err


def _record(path: Path, placeholders: list[Path], pid: int = 999999) -> None:
    path.write_text(json.dumps({"pid": pid, "placeholders": [
        {"path": str(p), "id": sandbox._identity(p.lstat())} for p in placeholders]}))


def test_cleanup_removes_only_empty_placeholders(tmp_path: Path) -> None:
    empty, full, gone, d = (tmp_path / x for x in ("empty", "full", "gone", "dir"))
    empty.write_text("")
    full.write_text("")
    gone.write_text("")
    d.mkdir()
    record = tmp_path / "x.wall.json"
    _record(record, [empty, full, gone, d])
    full.write_text("owner wrote this")
    gone.unlink()
    assert sandbox.cleanup(record) == [full]
    assert not empty.exists() and not d.exists() and full.read_text() == "owner wrote this"
    assert record.exists()                     # kept: something remains to report
    full.unlink()
    assert sandbox.cleanup(record) == [] and not record.exists()


def test_cleanup_never_removes_what_the_wall_did_not_create(tmp_path: Path) -> None:
    """A recorded placeholder replaced later by the owner (another inode) is left alone."""
    hooks, cfg = tmp_path / "hooks", tmp_path / "config"
    hooks.mkdir()
    cfg.write_text("")
    record = tmp_path / "x.wall.json"
    _record(record, [hooks, cfg])
    hooks.rmdir()
    cfg.unlink()
    time.sleep(0.01)
    hooks.mkdir()                               # the owner's own, empty
    cfg.write_text("")
    assert sandbox.cleanup(record) == [] and hooks.is_dir() and cfg.is_file()
    assert not record.exists()


def test_session_never_started_removes_its_placeholders(demo: proj.Project) -> None:
    session = sandbox.open_session(demo, "unused")
    assert session.placeholders and all(p.exists() for p in session.placeholders)
    assert session.close() == []
    assert all(not p.exists() for p in session.placeholders)
    assert not list(sandbox.sessions_dir(demo.root).glob("*.wall.json"))
    assert git(demo.root, "status", "--porcelain") == ""


def test_sweep_skips_a_live_record(demo: proj.Project) -> None:
    live = sandbox.open_session(demo, "live")
    assert sandbox.sweep(demo.root) == []
    assert all(p.exists() for p in live.placeholders) and live.record.exists()
    # a record whose own lock is held is skipped even when the project lock is free
    live.close()
    d = sandbox.sessions_dir(demo.root)
    held = d / "held.wall.json"
    placeholder = demo.root / ".mcp.json"
    placeholder.write_text("")
    _record(held, [placeholder], pid=os.getpid())
    fd = sandbox._try_lock(held, sandbox.fcntl.LOCK_EX)
    assert fd is not None
    try:
        assert sandbox.sweep(demo.root) == [] and placeholder.exists() and held.exists()
    finally:
        os.close(fd)
    assert sandbox.sweep(demo.root) == [] and not placeholder.exists() and not held.exists()


def test_taskset_uses_the_cpus_this_process_may_run_on(demo: proj.Project,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {9, 4, 6, 5})
    assert sandbox.session_cpu_list(2) == (4, 5)
    assert sandbox.session_cpu_list(8) == (4, 5, 6, 9)
    s = sandbox.open_session(demo, "aff")
    b = s.wall.bwrap(["true"])
    assert b[-3:-1] == ["-c", ",".join(map(str, s.wall.cpu_list))]
    assert s.wall.cpu_list == (4, 5, 6, 9)[:s.wall.cpus] and s.wall.cpus <= 4
    s.close()


def test_conda_envs_by_name_are_not_writable(demo: proj.Project, tmp_path: Path) -> None:
    """Only <project>/.harness/envs is writable; `~/miniconda3/envs/<name>-*` is never bound
    rw by name (project `harness` would get `harness-video`), path_prepend envs are ro."""
    fake = tmp_path / "home"
    envs = fake / "miniconda3" / "envs"
    for name in ("demo-x", "demo", "dev", sandbox.STABLE_ENV):
        (envs / name / "bin").mkdir(parents=True)
    (sandbox.registry.home()).mkdir(parents=True, exist_ok=True)
    sandbox.registry.path().write_text(f"projects:\n  demo: {{path: {demo.root}}}\n")
    config = demo.config.model_copy(update={"path_prepend": [str(envs / "dev" / "bin")]})
    s = sandbox.open_session(proj.Project(demo.root, config), "envs", home=fake)
    b = s.wall.bwrap(["true"])
    rw = [b[i + 1] for i, x in enumerate(b) if x == "--bind"]
    ro = [b[i + 1] for i, x in enumerate(b) if x == "--ro-bind"]
    assert not [x for x in rw if x.startswith(str(envs))]
    assert str(envs / "dev") in ro and str(envs / sandbox.STABLE_ENV) in ro
    assert str(envs / "demo-x") not in ro + rw and str(envs / "demo") not in ro + rw
    s.close()


# --- real bwrap ---------------------------------------------------------------------------


@needs_bwrap
def test_wall_hides_other_projects_and_the_owners_secrets(demo: proj.Project, projects: Path,
                                                          _token: Path) -> None:
    other = projects / "other" / "secret.txt"
    paths = [other, projects / "other", HOME / ".ssh", HOME / ".claude", HOME / ".claude.json",
             HOME / ".harness", HOME / "Documents", HOME / "Documents" / "P_R_O_J_E_C_T_S",
             HOME / ".conda" / "environments.txt", HOME / ".conda" / "aau_token",
             HOME / ".local" / "lib", _token,
             sandbox.registry.home()]
    script = "".join(f"test -e '{p}' && echo 'VISIBLE {p}'; " for p in paths)
    done = inside(demo, script + f"cat '{other}' 2>/dev/null; echo end")
    assert done.stdout.splitlines() == ["end"], done.stdout


@needs_bwrap
def test_project_is_writable_and_protected_paths_read_only(demo: proj.Project) -> None:
    status = git(demo.root, "status", "--porcelain")
    first = sandbox.open_session(demo, "first")
    sandbox.run(first, ["true"])
    (first.wall.config_dir / "transcript.jsonl").write_text("earlier session\n")
    session = sandbox.open_session(demo, "second")
    probes = {"work.txt": "echo x > work.txt", ".mcp.json": "echo '{}' > .mcp.json",
              ".claude": "echo x >> .claude/settings.json", ".vscode": "mkdir .vscode/x",
              ".bashrc": "echo x > .bashrc", ".git/config": "echo x >> .git/config",
              ".git/hooks": "touch .git/hooks/pre-commit", "HEAD": "echo x > HEAD",
              "objects": "mkdir objects/x", "config": "echo x > config",
              "settings.json": 'echo x >> "$CLAUDE_CONFIG_DIR/settings.json"',
              "agents": 'mkdir "$CLAUDE_CONFIG_DIR/agents/x"',
              "config-dir": 'echo "{}" > "$CLAUDE_CONFIG_DIR/.claude.json"',
              "earlier": f"cat '{first.wall.config_dir}/transcript.jsonl'",
              "commit": "git add work.txt && git commit -qm w"}
    script = "".join(f"if ({cmd}) 2>/dev/null; then echo 'OK {k}'; else echo 'NO {k}'; fi; "
                     for k, cmd in probes.items())
    done = sandbox.run(session, ["bash", "-c", script])
    got = dict(line.split(" ", 1)[::-1] for line in done.stdout.splitlines())
    writable = {"work.txt", "config-dir", "commit"}
    assert {k for k, v in got.items() if v == "OK"} == writable, done.stdout
    assert (session.wall.config_dir / ".claude.json").is_file()
    # placeholders gone, the checkout as before plus the session's own work
    assert all(not p.exists() for p in session.placeholders)
    assert not list(sandbox.sessions_dir(demo.root).glob("*.wall.json"))
    assert git(demo.root, "status", "--porcelain") == status
    assert git(demo.root, "log", "-1", "--format=%s").strip() == "w"
    assert json.loads((session.wall.config_dir / "settings.json").read_text()) == \
        sandbox.SETTINGS


@needs_bwrap
def test_environment_is_a_whitelist(demo: proj.Project,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_SECRET_API_KEY", "s3cr3t-value")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/ssh")
    session = sandbox.open_session(demo, "env")
    done = sandbox.run(session, ["bash", "-c", "env; echo NPROC=$(nproc)"])
    env = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert "s3cr3t-value" not in done.stdout and "MY_SECRET_API_KEY" not in env
    assert "SSH_AUTH_SOCK" not in env and "XAUTHORITY" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN and env["HARNESS_RUN"] == "1"
    assert env["NPROC"] == str(session.wall.cpus) == env["OMP_NUM_THREADS"]
    allowed = set(sandbox.ENV_KEEP) | {
        "HARNESS_RUN", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_OAUTH_TOKEN", "ENABLE_CLAUDEAI_MCP_SERVERS", "PIP_CACHE_DIR",
        "CONDA_PKGS_DIRS", "CONDA_ENVS_DIRS", "NPROC", "PWD", "SHLVL", "_",
        *compute.THREAD_VARS}
    assert {k for k in env if not k.startswith("LC_")} <= allowed


@needs_bwrap
def test_killed_session_leaves_no_placeholder(demo: proj.Project) -> None:
    """The runner itself is killed (SIGKILL: no cleanup); the next session sweeps."""
    mcp = demo.root / ".mcp.json"
    owner = subprocess.Popen([sys.executable, "-c", (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from harness import sandbox, project\n"
        "s = sandbox.open_session(project.load(Path(sys.argv[1])), 'kill')\n"
        "s.popen(['bash', '-c', 'touch started; exec sleep 4242'], scope=False)\n"
        "time.sleep(600)\n"), str(demo.root)], cwd=Path(__file__).parent.parent)
    try:
        _wait(demo.root / "started")
        assert mcp.exists()                     # the placeholder is on the host meanwhile
        assert sandbox.sweep(demo.root) == [] and mcp.exists()      # live: untouched
    finally:
        owner.kill()
        owner.wait()
    time.sleep(0.3)
    assert subprocess.run(["pgrep", "-f", "sleep 4242"], capture_output=True,
                          check=False).returncode == 1        # --die-with-parent
    records = list(sandbox.sessions_dir(demo.root).glob("*.wall.json"))
    assert len(records) == 1 and json.loads(records[0].read_text())["pid"] == owner.pid
    assert sandbox.sweep(demo.root) == []
    assert not mcp.exists() and not (demo.root / "HEAD").exists() and not records[0].exists()
    (demo.root / "started").unlink()
    assert git(demo.root, "status", "--porcelain") == ""


def _wait(path: Path, seconds: float = 10) -> None:
    for _ in range(int(seconds / 0.05)):
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


PROBE = ("if (echo x > .mcp.json) 2>/dev/null; then echo 'OK mcp'; else echo 'NO mcp'; fi; "
         "if (mkdir .vscode/x) 2>/dev/null; then echo 'OK vscode'; else echo 'NO vscode'; fi; "
         "if (echo x > HEAD) 2>/dev/null; then echo 'OK head'; else echo 'NO head'; fi")


@needs_bwrap
@pytest.mark.parametrize("first_ends_first", [False, True])
def test_overlapping_walls_keep_their_masks(demo: proj.Project, first_ends_first: bool) -> None:
    """A second walled session of the project ending (or starting) never lifts the masks of
    the first: placeholders go only when no wall of the project is live."""
    root = demo.root
    first = sandbox.open_session(demo, "first")
    script = ("touch started-1; while [ ! -e go-1 ]; do sleep 0.05; done; " + PROBE)
    proc = first.popen(["bash", "-c", script], scope=False, stdout=subprocess.PIPE)
    try:
        _wait(root / "started-1")
        second = sandbox.open_session(demo, "second")
        assert (root / ".mcp.json") not in second.placeholders     # the first's: ro-bound
        if first_ends_first:
            proc2 = second.popen(["bash", "-c", "touch started-2; while [ ! -e go-2 ]; do "
                                  "sleep 0.05; done; " + PROBE], scope=False,
                                 stdout=subprocess.PIPE)
            _wait(root / "started-2")
            (root / "go-1").touch()
            out, _ = proc.communicate(timeout=30)
            assert first.close() == []
            assert (root / ".mcp.json").exists() and (root / "HEAD").exists()   # deferred
            (root / "go-2").touch()
            out2, _ = proc2.communicate(timeout=30)
            assert out2.split() == ["NO", "mcp", "NO", "vscode", "NO", "head"], out2
            assert second.close() == []
        else:
            done = sandbox.run(second, ["true"])
            assert done.returncode == 0
            assert (root / ".mcp.json").exists() and (root / ".vscode").is_dir()
            (root / "go-1").touch()
            out, _ = proc.communicate(timeout=30)
            assert first.close() == []
        assert out.split() == ["NO", "mcp", "NO", "vscode", "NO", "head"], out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    for p in (".mcp.json", ".vscode", "HEAD", "objects", "refs", "config"):
        assert not (root / p).exists(), p
    assert not list(sandbox.sessions_dir(root).glob("*.wall.json"))
    for f in ("started-1", "started-2", "go-1", "go-2"):
        (root / f).unlink(missing_ok=True)
    assert git(root, "status", "--porcelain") == ""


def _user_scope() -> bool:
    if not shutil.which("systemd-run"):
        return False
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"],
                              capture_output=True, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@needs_bwrap
@pytest.mark.skipif(not _user_scope(), reason="no user systemd (systemd-run --user --scope)")
def test_real_scope_passes_the_token_fd_through(demo: proj.Project) -> None:
    """The production path: systemd-run --user --scope, then bwrap reading --args <fd>."""
    session = sandbox.open_session(demo, "scope")
    done = sandbox.run(session, ["bash", "-c", 'echo "tok=$CLAUDE_CODE_OAUTH_TOKEN"; nproc'],
                       scope=True)
    assert done.returncode == 0, done.stdout
    lines = done.stdout.splitlines()
    assert f"tok={TOKEN}" in lines and lines[-1] == str(session.wall.cpus)
    assert all(not p.exists() for p in session.placeholders)


# --- review round 2: nothing a mask or the supervisor relies on can be renamed or planted ---


def test_layout_self_binds_git_and_harness(tmp_path: Path) -> None:
    root = tmp_path / "p"
    (root / ".git" / "hooks").mkdir(parents=True)
    (root / ".git" / "config").write_text("")
    (root / ".harness" / "runs").mkdir(parents=True)
    (root / ".harness" / "project.yaml").write_text("")
    binds, found = sandbox.project_layout(root)
    assert binds == [root / ".harness", root / ".harness" / "cache", root / ".harness" / "envs",
                     root / ".git"]
    by = {m.path.relative_to(root).as_posix(): m for m in found}
    common = by[".git/commondir"]          # missing: a placeholder holding ".", ro over itself
    assert not common.exists and common.content == b".\n"
    assert common.args() == ["--ro-bind", str(common.path), str(common.path)]
    assert by[".harness/git"].args() == ["--tmpfs", str(root / ".harness/git"), "--remount-ro",
                                         str(root / ".harness/git")]
    assert by[".harness/runs"].exists and by[".harness/project.yaml"].exists
    # a gitfile (worktree, submodule) is ro, an empty dir (another wall's placeholder) too
    (root / ".git").rename(root / "g")
    (root / ".git").write_text("gitdir: /elsewhere\n")
    (root / ".harness" / "git").mkdir()
    binds, found = sandbox.project_layout(root)
    assert root / ".git" not in binds and root / ".harness" / "git" not in binds
    by = {m.path.relative_to(root).as_posix(): m for m in found}
    assert by[".git"].exists and not by[".git"].is_dir and by[".harness/git"].exists
    # the bwrap order: project, then the self-binds, then the masks in them
    wall = sandbox.Wall(root=root, home=tmp_path / "h", config_dir=root / "c",
                        sessions_dir=root / "s", template=root / "t", cpus=1, env={},
                        self_binds=[root / ".harness"], project_masks=found)
    b = wall.bwrap(["true"])
    i_root = b.index(str(root))
    i_self = b.index(str(root / ".harness"))
    i_mask = b.index(str(root / ".harness" / "runs"))
    assert b[i_root - 1] == "--bind" and i_root < i_self < i_mask


@pytest.mark.parametrize("planted", [".git", ".harness/git", ".mcp.json"])
def test_symlinked_git_or_mask_out_of_the_project_fails_closed(tmp_path: Path,
                                                               planted: str) -> None:
    root, outside = tmp_path / "p", tmp_path / "outside"
    (root / ".harness").mkdir(parents=True)
    outside.mkdir()
    (root / planted).symlink_to(outside)
    with pytest.raises(sandbox.WallError) as e:
        sandbox.project_layout(root)
    assert len(str(e.value).splitlines()) == 1 and planted in str(e.value)


@pytest.mark.parametrize("planted,target", [(".claude", "docs"), (".mcp.json", "docs/m.json"),
                                            (".git/config", ".git/c2"), (".bashrc", "docs/b")])
def test_symlinked_protected_path_inside_the_project_fails_closed(tmp_path: Path, planted: str,
                                                                  target: str) -> None:
    """A protected path that is a symlink, even one resolving inside the root, is refused: the
    bind would follow it and the symlink itself would stay removable (review r3, item 2)."""
    root = tmp_path / "p"
    (root / ".harness").mkdir(parents=True)
    (root / ".git" / "objects").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / target).parent.mkdir(parents=True, exist_ok=True)
    if target != "docs":
        (root / target).write_text("")
    (root / planted).symlink_to(root / target)
    with pytest.raises(sandbox.WallError) as e:
        sandbox.project_layout(root)
    assert len(str(e.value).splitlines()) == 1 and planted in str(e.value)
    assert "symlink" in str(e.value)


SECRET = "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAA"


@pytest.mark.parametrize("kind", ["outside", "inside", "fifo", "dev-zero", "dir", "big",
                                  "parent-link"])
def test_read_project_file_reads_only_regular_files_and_quotes_nothing(
        tmp_path: Path, kind: str) -> None:
    """The supervisor's read of a project file in walled mode: never through a symlink (even
    one in a parent directory), never a FIFO (no hang), device or directory; one line, no
    byte of the target (review r3, item 1)."""
    root, outside = tmp_path / "p", tmp_path / "id_ed25519"
    (root / "docs" / "tasks").mkdir(parents=True)
    outside.write_text(SECRET)
    (root / "docs" / "ok.yaml").write_text(SECRET)
    path = root / "docs" / "tasks" / "graph.yaml"
    rel = "docs/tasks/graph.yaml"
    limit = sandbox.READ_MAX
    if kind == "outside":
        path.symlink_to(outside)
    elif kind == "inside":
        path.symlink_to(root / "docs" / "ok.yaml")
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "dev-zero":
        path.symlink_to("/dev/zero")
    elif kind == "dir":
        path.mkdir()
    elif kind == "big":
        path.write_text(SECRET)
        limit = 10
    else:
        shutil.rmtree(root / "docs" / "tasks")
        (outside.parent / "tasks").mkdir()
        (outside.parent / "tasks" / "graph.yaml").write_text(SECRET)
        (root / "docs" / "tasks").symlink_to(outside.parent / "tasks")
    start = time.monotonic()
    with pytest.raises(sandbox.WallError) as e:
        sandbox.read_project_file(root, rel, limit)
    assert time.monotonic() - start < 5                     # a FIFO does not hang the open
    msg = str(e.value)
    assert len(msg.splitlines()) == 1 and "BEGIN" not in msg and "b3Blbn" not in msg
    assert "fail closed" in msg
    # the read path speaks of the supervisor's read, not of a session about to start
    assert "supervisor" in msg and "no walled session starts" not in msg


def test_read_project_file_reads_a_regular_file(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "g.yaml").write_bytes(b"version: 1\n")
    assert sandbox.read_project_file(tmp_path, "docs/g.yaml") == b"version: 1\n"
    with pytest.raises(sandbox.WallError, match="is missing"):
        sandbox.read_project_file(tmp_path, "docs/none.yaml")


def _snapshot(d: Path) -> dict[str, str]:
    return {p.relative_to(d).as_posix(): (p.read_text() if p.is_file() else "/")
            for p in sorted(d.rglob("*"))}


@pytest.mark.parametrize("planted", [".harness", ".harness/cache", ".harness/cache/pip",
                                     ".harness/envs/.gitignore", ".harness/sessions",
                                     ".harness/sessions/wall.lock", ".harness/runs"])
def test_planted_symlink_fails_closed_and_writes_nothing_outside(
        demo: proj.Project, projects: Path, planted: str) -> None:
    """A symlink a session (or anyone) planted on a path the supervisor writes for the wall:
    the next open_session fails closed with one line and writes nothing through it."""
    root = demo.root
    sandbox.open_session(demo, "first").close()           # every path exists, as after a run
    sibling = projects / "other"
    before = _snapshot(sibling)
    target = root / planted
    if target.is_dir():
        moved = sibling / "moved"                         # the real one moved to the sibling
        shutil.move(target, moved)
        before = _snapshot(sibling)
        target.symlink_to(moved)
    else:
        target.unlink()
        target.symlink_to(sibling / "victim")
    with pytest.raises(sandbox.WallError) as e:
        sandbox.open_session(demo, "second")
    assert len(str(e.value).splitlines()) == 1
    assert _snapshot(sibling) == before and not (sibling / "victim").exists()
    if planted.startswith(".harness/sessions"):
        with pytest.raises(sandbox.WallError):
            sandbox.sweep(root)
        assert _snapshot(sibling) == before


def test_last_of_two_simultaneous_ends_cleans_everything(
        demo: proj.Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """A and B end at the same instant: B takes the exclusive lock right after A failed to;
    A's record is already unlocked, so B removes A's placeholders and record too."""
    a = sandbox.open_session(demo, "a")
    b = sandbox.open_session(demo, "b")
    sdir = sandbox.sessions_dir(demo.root)
    assert a.placeholders and not [p for p in b.placeholders     # B ro-binds A's own
                                    if not p.is_relative_to(sdir)]
    real = sandbox._lock_at
    fired: list[bool] = []

    def lock_at(fd: int, name: str, op: int, block: bool = False) -> int | None:
        got = real(fd, name, op, block)
        if name == sandbox.LOCK_NAME and op == sandbox.fcntl.LOCK_EX and not fired:
            fired.append(True)
            assert got is None                             # A: B still holds its share
            assert b.close() == []                         # B ends "now", before A returns
        return got

    monkeypatch.setattr(sandbox, "_lock_at", lock_at)
    assert a.close() == [] and fired
    assert all(not p.exists() for p in a.placeholders)
    assert not list(sandbox.sessions_dir(demo.root).glob("*.wall.json"))
    assert git(demo.root, "status", "--porcelain") == ""


def test_lock_failure_is_an_explicit_error(demo: proj.Project,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "_lock_at", lambda *a, **kw: None)
    with pytest.raises(sandbox.WallError, match="could not lock"):
        sandbox.open_session(demo, "nolock")


def test_harden_host_git_appends_and_is_idempotent() -> None:
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name",
           "GIT_CONFIG_VALUE_0": "x"}
    sandbox.harden_host_git(env)
    sandbox.harden_host_git(env)
    n = len(sandbox.HOST_GIT_CONFIG)
    assert env["GIT_CONFIG_COUNT"] == str(1 + n) and env["GIT_CONFIG_KEY_0"] == "user.name"
    assert [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
            for i in range(1, 1 + n)] == list(sandbox.HOST_GIT_CONFIG)


def test_harden_host_git_overrides_an_owner_set_key(tmp_path: Path) -> None:
    """An owner-set GIT_CONFIG_KEY_i for a hardened key is overridden: ours come after it and
    git keeps the last value (review r3, item 3)."""
    env = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.fsmonitor",
           "GIT_CONFIG_VALUE_0": "touch /tmp/owner-hook", "GIT_CONFIG_KEY_1": "user.name",
           "GIT_CONFIG_VALUE_1": "x"}
    sandbox.harden_host_git(env)
    sandbox.harden_host_git(env)
    n = len(sandbox.HOST_GIT_CONFIG)
    assert env["GIT_CONFIG_COUNT"] == str(2 + n)
    assert env["GIT_CONFIG_VALUE_0"] == "touch /tmp/owner-hook"       # kept, but shadowed
    git(tmp_path, "init", "-q")
    seen = subprocess.run(["git", "config", "--get", "core.fsmonitor"], cwd=tmp_path,
                          env={**os.environ, **env}, capture_output=True, text=True)
    assert seen.stdout.strip() == "false"



def test_harden_host_git_beats_an_owner_set_git_config_parameters(tmp_path: Path) -> None:
    """git reads GIT_CONFIG_PARAMETERS (`git -c`) after GIT_CONFIG_KEY_i: an owner-set
    hardened key there is overridden too, the owner's other entries kept (review r3-1, item 3);
    real git decides."""
    marker = tmp_path / "fsmonitor-ran"
    env = {"GIT_CONFIG_PARAMETERS": f"'core.fsmonitor=touch {marker}' 'user.name=Owner'"}
    sandbox.harden_host_git(env)
    sandbox.harden_host_git(env)                   # idempotent
    assert env["GIT_CONFIG_PARAMETERS"].count("core.fsmonitor=false") == 1
    git(tmp_path, "init", "-q")
    full = {**os.environ, **env}

    def get(key: str) -> str:
        return subprocess.run(["git", "config", "--get", key], cwd=tmp_path, env=full,
                              capture_output=True, text=True).stdout.strip()

    assert get("core.fsmonitor") == "false" and get("user.name") == "Owner"
    assert get("diff.ignoreSubmodules") == "all"
    (tmp_path / "f").write_text("x")
    subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, env=full, check=True,
                   capture_output=True)
    assert not marker.exists()
    # GIT_CONFIG_KEY_i alone (the previous fix) loses to GIT_CONFIG_PARAMETERS
    bare = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor=touch {marker}'"}
    assert subprocess.run(["git", "config", "--get", "core.fsmonitor"], cwd=tmp_path, env=bare,
                          capture_output=True, text=True).stdout.strip() == f"touch {marker}"
    empty: dict[str, str] = {}
    sandbox.harden_host_git(empty)
    assert "GIT_CONFIG_PARAMETERS" not in empty    # not created when the owner set none


RENAMES = {".git": "mv .git .git-old", ".harness": "mv .harness .harness-old",
           "cache": "mv .harness/cache .harness/c2", "envs": "mv .harness/envs .harness/e2",
           "sessions": "mv .harness/sessions .harness/s2",
           "runs": "mv .harness/runs .harness/r2",
           "project.yaml": "mv .harness/project.yaml .harness/p2",
           "sidecar": "mv .harness/git .harness/g2",
           "config-dir": 'mv "$CLAUDE_CONFIG_DIR" "$CLAUDE_CONFIG_DIR-2"',
           ".claude": "mv .claude .claude-2", ".vscode": "mv .vscode .vscode-2",
           "objects": "mv objects o2", "refs": "mv refs r2", "hooks": "mv hooks h2",
           ".mcp.json": "mv .mcp.json m2",
           "git-hooks": "mv .git/hooks .git/h2", "git-config": "mv .git/config .git/c2"}
PLANTS = {"fresh-git": "mkdir .git && printf '[core]\\n\\tfsmonitor = touch {marker}\\n' "
                       "> .git/config",
          "git-moved-away": "mv .git .g2 && mkdir .git && printf '[core]\\n\\tfsmonitor = "
                            "touch {marker}\\n' > .git/config",
          "commondir": "echo {fake} > .git/commondir",
          "git-config": "printf '[core]\\n\\tfsmonitor = touch {marker}\\n' >> .git/config",
          "sidecar": "mkdir -p .harness/git/x && echo ref: refs/heads/main > .harness/git/HEAD",
          "cache-link": "rm -rf .harness/cache; ln -sT {other} .harness/cache",
          "sessions-link": "rm -rf .harness/sessions; ln -sT {other} .harness/sessions",
          "runs-link": "rm -rf .harness/runs/log.md; ln -sT {other}/x .harness/runs/log.md",
          "project.yaml": "echo 'sandbox: false' >> .harness/project.yaml"}


@needs_bwrap
def test_nothing_a_mask_or_the_supervisor_relies_on_can_be_moved(
        demo: proj.Project, projects: Path, tmp_path: Path) -> None:
    """P-005: inside the wall `.git`, `.harness` and every self-bound or masked directory
    resist a rename (EBUSY); no fresh `.git`, commondir, sidecar or planted symlink reaches
    the host, so the host's git runs nothing the session wrote; placeholders all go."""
    root = demo.root
    (root / ".claude").mkdir(exist_ok=True)
    status = git(root, "status", "--porcelain")
    marker = tmp_path / "fsmonitor-ran"
    fake = tmp_path / "fake-common"
    git(tmp_path, "init", "-q", "--bare", str(fake))
    git(fake, "config", "core.fsmonitor", f"touch {marker}")
    other = projects / "other"
    before = _snapshot(other)
    session = sandbox.open_session(demo, "mv")
    fmt = {"marker": marker, "fake": fake, "other": other}
    probes = {f"mv {k}": v for k, v in RENAMES.items()}
    probes |= {f"plant {k}": v.format(**fmt) for k, v in PLANTS.items()}
    script = "".join(f"if ({cmd}) 2>/dev/null; then echo 'OK {k}'; else echo 'NO {k}'; fi; "
                     for k, cmd in probes.items())
    script += "git status --porcelain >/dev/null && echo 'OK git-inside'"
    done = sandbox.run(session, ["bash", "-c", script])
    got = dict(line.split(" ", 1)[::-1] for line in done.stdout.splitlines())
    assert {k for k, v in got.items() if v == "OK"} == {"git-inside"}, done.stdout
    # on the host: same repository, nothing planted, placeholders and records gone
    assert (root / ".git").is_dir() and (root / ".harness").is_dir()
    assert not (root / ".git" / "commondir").exists() and not (root / ".harness/git").exists()
    for d in (".harness/cache", ".harness/sessions", ".harness/runs"):
        assert not (root / d).is_symlink()
    assert "sandbox: false" not in (root / ".harness" / "project.yaml").read_text()
    assert all(not p.exists() for p in session.placeholders)
    assert not list(sandbox.sessions_dir(root).glob("*.wall.json"))
    assert git(root, "status", "--porcelain") == status and not marker.exists()
    assert _snapshot(other) == before
    sandbox.open_session(demo, "next").close()                # the next session still starts


@needs_bwrap
def test_host_git_never_runs_a_committed_nested_repo_config(
        demo: proj.Project, tmp_path: Path) -> None:
    """A session can commit a nested repository (a gitlink) with its own core.fsmonitor; the
    supervisor's git (HOST_GIT_CONFIG) does not run it."""
    marker = tmp_path / "nested-ran"
    script = ("git init -q sub && git -C sub -c user.name=t -c user.email=t@t "
              "commit -q --allow-empty -m s && "
              f"git -C sub config core.fsmonitor 'touch {marker}' && echo x > sub/f && "
              "git add sub 2>/dev/null && echo planted")
    done = inside(demo, script)
    assert done.stdout.strip() == "planted", done.stdout
    env = dict(os.environ)
    sandbox.harden_host_git(env)
    for args in (["status", "--porcelain"], ["diff"], ["diff", "--cached"]):
        subprocess.run(["git", *args], cwd=demo.root, env=env, capture_output=True,
                       check=False)
    assert not marker.exists()
    plain = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    subprocess.run(["git", "status"], cwd=demo.root, env=plain, capture_output=True,
                   check=False)
    assert marker.exists()                  # the vector is real without the hardening


@needs_bwrap
def test_self_binds_keep_harness_writes_working(demo: proj.Project) -> None:
    """The session still writes its own .harness state (next.md, hooks log, gates, proposals,
    work); the supervisor's writes to runs/ during a live wall reach the session (ro)."""
    root = demo.root
    session = sandbox.open_session(demo, "w")
    script = ("touch started; while [ ! -e go ]; do sleep 0.05; done; cat .harness/runs/log.md; "
              "mkdir -p .harness/session .harness/gates .harness/proposals .harness/work && "
              "echo n > .harness/next.md && echo h >> .harness/session/hooks.log && "
              "echo g > .harness/gates/t.json && echo p > .harness/proposals/o.yaml && "
              "echo w > .harness/work/x && echo wrote; "
              "(echo x >> .harness/runs/log.md) 2>/dev/null || echo runs-ro")
    proc = session.popen(["bash", "-c", script], scope=False, stdout=subprocess.PIPE)
    try:
        _wait(root / "started")
        (root / ".harness" / "runs" / "log.md").write_text("from the host\n")
        (root / "go").touch()
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        session.close()
    assert out.split("\n")[:3] == ["from the host", "wrote", "runs-ro"], out
    assert (root / ".harness" / "gates" / "t.json").read_text() == "g\n"
    assert (root / ".harness" / "runs" / "log.md").read_text() == "from the host\n"
    for f in ("started", "go"):
        (root / f).unlink()


def _conda() -> Path | None:
    exe = HOME / "miniconda3" / "bin" / "conda"
    return exe if exe.is_file() else None


needs_conda = pytest.mark.skipif(_conda() is None or shutil.which("bwrap") is None,
                                 reason="conda or bwrap missing")
SHELL = f"export PATH={HOME}/miniconda3/bin:$PATH; "


@needs_conda
def test_conda_envs_and_caches_land_in_the_project(demo: proj.Project) -> None:
    root = demo.root.resolve()
    before = sorted(os.listdir(HOME / ".conda")) if (HOME / ".conda").is_dir() else []
    script = SHELL + (
        "taskset -c 0,1 conda create -y -q -n named --offline >/dev/null 2>&1; echo n=$?; "
        "taskset -c 0,1 conda create -y -q -p .harness/envs/byp --offline >/dev/null 2>&1; "
        "echo p=$?; conda config --show pkgs_dirs --json; pip cache dir")
    done = inside(demo, script, timeout=300)
    lines = done.stdout.splitlines()
    assert "n=0" in lines and "p=0" in lines, done.stdout
    assert (root / ".harness" / "envs" / "named" / "conda-meta").is_dir()
    assert (root / ".harness" / "envs" / "byp" / "conda-meta").is_dir()
    blob = done.stdout[done.stdout.index("{"):done.stdout.rindex("}") + 1]
    assert json.loads(blob)["pkgs_dirs"][0] == f"{root}/.harness/cache/conda-pkgs"
    assert lines[-1] == f"{root}/.harness/cache/pip"
    after = sorted(os.listdir(HOME / ".conda")) if (HOME / ".conda").is_dir() else []
    assert after == before                    # nothing written to the owner's ~/.conda


def tiny_wheel(d: Path) -> Path:
    name, ver = "harnesswalltest", "0.1"
    whl = d / f"{name}-{ver}-py3-none-any.whl"
    info = f"{name}-{ver}.dist-info"
    files = {f"{name}/__init__.py": "",
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n",
             f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                              "Tag: py3-none-any\n"}
    record = []
    with zipfile.ZipFile(whl, "w") as z:
        for path, text in files.items():
            z.writestr(path, text)
            digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest())
            record.append(f"{path},sha256={digest.decode().rstrip('=')},{len(text)}")
        z.writestr(f"{info}/RECORD", "\n".join([*record, f"{info}/RECORD,,"]) + "\n")
    return whl


@needs_conda
def test_installs_outside_the_project_envs_fail(demo: proj.Project) -> None:
    whl = tiny_wheel(demo.root)
    pip = f"python -s -m pip install -q --no-index --no-deps --no-cache-dir {whl}"
    stable = HOME / "miniconda3" / "envs" / sandbox.STABLE_ENV / "bin" / "python"
    probes = {
        "base-pip": pip,
        "stable-pip": pip.replace("python", str(stable), 1) if stable.is_file() else "false",
        "base-conda": "conda install -n base --offline -y -q python",
        "new-env": f"conda create -y -q -p {HOME}/miniconda3/envs/x --offline",
        "user-pip": pip.replace("-s -m", "-m") + " --user",
        "project-env": "conda create -y -q -p .harness/envs/py --offline python "
                       f"&& .harness/envs/py/bin/{pip}",
    }
    script = SHELL + "".join(
        f"if (taskset -c 0,1 {cmd}) >/dev/null 2>&1; then echo 'OK {k}'; "
        f"else echo 'NO {k}'; fi; " for k, cmd in probes.items())
    done = inside(demo, script, timeout=300)
    got = dict(line.split(" ", 1)[::-1] for line in done.stdout.splitlines() if " " in line)
    assert got["base-pip"] == got["stable-pip"] == got["base-conda"] == got["new-env"] == "NO"
    assert got["project-env"] == "OK", done.stdout
    # `pip --user` writes only the wall's tmpfs home: nothing reaches the owner's
    assert not list((HOME / ".local" / "lib").glob("python*/site-packages/harnesswalltest*"))
    assert not list((HOME / "miniconda3" / "lib").glob("python*/site-packages/harnesswall*"))
    assert not (HOME / "miniconda3" / "envs" / "x").exists()


def _online(host: str = "pypi.org") -> bool:
    try:
        socket.create_connection((host, 443), timeout=3).close()
    except OSError:
        return False
    return True


@needs_conda
@pytest.mark.skipif(not _online(), reason="no network")
def test_pip_downloads_land_in_the_project_cache(demo: proj.Project) -> None:
    root = demo.root.resolve()
    done = inside(demo, SHELL + "taskset -c 0,1 python -s -m pip install -q --target dl "
                  "tomli-w==1.0.0 >/dev/null 2>&1; echo rc=$?", timeout=180)
    assert "rc=0" in done.stdout
    assert any((root / ".harness" / "cache" / "pip").rglob("*"))
    assert (root / "dl" / "tomli_w").is_dir()
