"""The wall around unattended `claude -p` sessions (docs/design.md, section 13).

Every session `harness run` starts is

    systemd-run --user --scope -p CPUQuota=<n*100>% -- \\
      bwrap --die-with-parent --unshare-all --share-net --new-session <binds> \\
        --clearenv --setenv ... --chdir <project> taskset -c <first n allowed cpus> claude -p ...

The home directory is an empty tmpfs; only the project (rw, with read-only overlays and
placeholders on the paths Claude Code itself protects; its own envs are `.harness/envs`), the
conda base and the envs of `path_prepend` (ro), the binaries the session runs and a
per-session `CLAUDE_CONFIG_DIR` are bound into it.
The token (D-011) enters as an environment variable read from a pipe (`--args <fd>`), never as
a bind nor on a command line another process could read.

Building the command is pure (`Wall.argv`); `open_session` prepares the directories and
creates the placeholders on disk, and `Session.close` (or `sweep`, after a crash) removes them
again. A placeholder is the mount point of a live wall's mask: removing it on the host while a
wall uses it detaches the mask. So every walled session holds a shared lock on
`.harness/sessions/wall.lock` for its lifetime (from before it looks at the project), and
placeholders are removed only under the exclusive lock, that is when no walled session of the
project is live; the last one to end removes them all. Each record also holds its own lock
while its session is live, so a sweep skips it.
"""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from harness import compute, registry
from harness.project import Project

# --settings of every unattended launch (13.2); also the template's settings.json
SETTINGS: dict[str, Any] = {
    "permissions": {"blockReadsOutsideWorkingDirectories": True,
                    "blockWritesOutsideWorkingDirectories": True},
    "disableClaudeAiConnectors": True,
    "autoMemoryEnabled": False,
}
CLAUDE_FLAGS = ("--strict-mcp-config", "--settings", json.dumps(SETTINGS, separators=(",", ":")))

# paths Claude Code protects, relative to the project root (13.3): (path, is a directory)
SHELL_FILES = (".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile",
               ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout")
PROTECTED: tuple[tuple[str, bool], ...] = (
    (".claude", True), (".mcp.json", False), *((f, False) for f in SHELL_FILES),
    (".gitconfig", False), (".vscode", True), (".idea", True),
    # a bare repository at the root
    ("HEAD", False), ("objects", True), ("refs", True), ("config", False), ("hooks", True),
)
GIT_PROTECTED: tuple[tuple[str, bool], ...] = (("hooks", True), ("config", False))
# settings inside the per-session CLAUDE_CONFIG_DIR, read-only for the session (13.5)
CONFIG_PROTECTED: tuple[tuple[str, bool], ...] = (
    ("settings.json", False), ("CLAUDE.md", False), ("agents", True), ("skills", True),
    ("commands", True), ("hooks", True), ("output-styles", True))

# environment kept from the supervisor (D-012); everything else is cleared
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ")
TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
STABLE_ENV = "harness-stable"


def token_path() -> Path:
    return registry.home() / "secrets" / "claude-oauth-token"


def read_token(path: Path | None = None) -> str:
    """The dedicated setup-token (D-002, D-011); a one-line error when it is missing."""
    path = path or token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if not token:
        raise SystemExit(f"no token for unattended sessions in {path}: run `claude setup-token` "
                         f"and save it there (chmod 600)")
    return token


@dataclass(frozen=True)
class Mask:
    """A protected path: ro-bound when it exists, masked by an empty placeholder otherwise."""
    path: Path
    is_dir: bool
    exists: bool

    def args(self) -> list[str]:
        p = str(self.path)
        if self.exists:
            return ["--ro-bind", p, p]
        if self.is_dir:
            return ["--tmpfs", p, "--remount-ro", p]
        return ["--ro-bind", "/dev/null", p]     # never --ro-bind-try (P-003)


def masks(base: Path, entries: tuple[tuple[str, bool], ...]) -> list[Mask]:
    return [Mask(base / rel, is_dir, (base / rel).exists() or (base / rel).is_symlink())
            for rel, is_dir in entries]


def project_masks(root: Path) -> list[Mask]:
    found = masks(root, PROTECTED)
    git = root / ".git"
    if git.is_dir() and not git.is_symlink():
        found += masks(git, GIT_PROTECTED)
    else:      # a gitfile is ro; no .git at all: a placeholder, so no repo with hooks appears
        found.append(Mask(git, True, git.exists() or git.is_symlink()))
    return found


@dataclass
class Wall:
    """Everything the bwrap command depends on; `argv` is pure."""
    root: Path
    home: Path
    config_dir: Path                     # CLAUDE_CONFIG_DIR of this session (rw)
    sessions_dir: Path                   # parent of every session's config dir (masked)
    template: Path                       # supervisor-owned settings.json, outside the wall
    cpus: int
    env: dict[str, str]
    gpu: bool = False
    conda: Path | None = None            # ~/miniconda3, bound ro
    ro: list[Path] = field(default_factory=list)          # extra ro binds (binaries, envs)
    rw: list[Path] = field(default_factory=list)          # extra rw binds (grants, later)
    cpu_list: tuple[int, ...] = ()       # taskset; default: 0..cpus-1
    symlinks: list[tuple[str, Path]] = field(default_factory=list)   # (target, link)
    project_masks: list[Mask] = field(default_factory=list)
    config_masks: list[Mask] = field(default_factory=list)

    def bwrap(self, inner: list[str], token_fd: int | None = None) -> list[str]:
        a = ["bwrap", "--die-with-parent", "--unshare-all", "--share-net", "--new-session",
             "--ro-bind", "/usr", "/usr"]
        for name in ("bin", "lib", "lib64", "sbin"):
            p = Path("/") / name
            if p.is_symlink():
                a += ["--symlink", os.readlink(p), str(p)]
            elif p.is_dir():
                a += ["--ro-bind", str(p), str(p)]
        a += ["--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev"]
        if self.gpu:
            a += [x for dev in sorted(Path("/dev").glob("nvidia*"))
                  for x in ("--dev-bind", str(dev), str(dev))]
        a += ["--tmpfs", "/tmp", "--tmpfs", "/run"]
        if Path("/run/systemd/resolve").is_dir():
            a += ["--ro-bind", "/run/systemd/resolve", "/run/systemd/resolve"]   # DNS
        a += ["--tmpfs", str(self.home)]
        if self.conda is not None:
            c = str(self.conda)
            a += ["--ro-bind", c, c, "--tmpfs", f"{c}/envs"]
            if (self.conda / "pkgs").is_dir():
                a += ["--ro-bind", f"{c}/pkgs", f"{c}/pkgs"]
            for name in (".condarc", ".conda/tos"):      # channels, ToS acceptance (EXP-001)
                if (self.home / name).exists():
                    a += ["--ro-bind", str(self.home / name), str(self.home / name)]
        for p in self.rw:
            a += ["--bind", str(p), str(p)]
        for p in self.ro:
            a += ["--ro-bind", str(p), str(p)]
        if self.conda is not None:     # no new env there either (non-recursive: rw binds stay)
            a += ["--remount-ro", f"{self.conda}/envs"]
        for target, link in self.symlinks:
            a += ["--symlink", target, str(link)]
        r = str(self.root)
        a += ["--bind", r, r]
        for m in self.project_masks:
            a += m.args()
        s, cd = str(self.sessions_dir), str(self.config_dir)
        a += ["--tmpfs", s, "--bind", cd, cd]           # earlier sessions masked (D-013)
        for m in self.config_masks:
            if m.path.name == "settings.json":
                a += ["--ro-bind", str(self.template), str(m.path)]
            else:
                a += m.args()
        a += ["--clearenv"]                              # D-012: before every --setenv
        for k, v in sorted(self.env.items()):
            a += ["--setenv", k, v]
        if token_fd is not None:
            a += ["--args", str(token_fd)]               # the token, read from a pipe
        cpu_list = self.cpu_list or tuple(range(self.cpus))
        a += ["--chdir", r, shutil.which("taskset") or "/usr/bin/taskset",
              "-c", ",".join(map(str, cpu_list)), *inner]
        return a

    def argv(self, inner: list[str], token_fd: int | None = None) -> list[str]:
        return scope_prefix(self.cpus) + self.bwrap(inner, token_fd)


def scope_prefix(cpus: int) -> list[str]:
    """The enforced CPU cap (D-007): a transient user scope with a CPU quota (P-001)."""
    return ["systemd-run", "--user", "--scope", "--quiet", "-p", f"CPUQuota={cpus * 100}%",
            "--"]


def wall_env(root: Path, home: Path, config_dir: Path, cpus: int,
             parent: Mapping[str, str]) -> dict[str, str]:
    """The whitelist of D-012, plus what Harness sets. The token is added separately."""
    env = {k: v for k, v in parent.items() if k in ENV_KEEP or k.startswith("LC_")}
    cache = root / ".harness" / "cache"
    env |= {
        "HOME": str(home),
        "HARNESS_RUN": "1",
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "PIP_CACHE_DIR": str(cache / "pip"),
        "CONDA_PKGS_DIRS": f"{cache / 'conda-pkgs'},{home / 'miniconda3' / 'pkgs'}",
        "CONDA_ENVS_DIRS": str(root / ".harness" / "envs"),
        **dict.fromkeys(compute.THREAD_VARS, str(cpus)),
    }
    return env


def _registered(root: Path) -> tuple[str | None, dict[str, Any], int]:
    """(name, entry, free_cpus floor) of this project in the owner's registry."""
    data = registry.load()
    free = int(data.get("defaults", {}).get("free_cpus", 4))
    for name, entry in data.get("projects", {}).items():
        if isinstance(entry, dict) and Path(str(entry.get("path", ""))).resolve() == root:
            return str(name), entry, free
    return None, {}, free


def session_cpus(project: Project, entry: Mapping[str, Any], free_floor: int) -> int:
    """`cpus` of the registry (owner-written), within `nproc - free_cpus`; free_cpus is the
    larger of the registry's and the project's (the session can edit project.yaml)."""
    usable = compute.usable_cpus(max(free_floor, project.config.compute.free_cpus))
    wanted = int(entry.get("cpus") or usable)
    return max(1, min(wanted, usable))


def _binary(name: str, conda: Path | None,
            bound: list[Path]) -> tuple[list[Path], list[tuple[str, Path]]]:
    """Ro binds and symlinks so that `name` (as found on PATH) runs inside the wall."""
    found = shutil.which(name)
    if not found:
        return [], []
    path = Path(found)
    real = path.resolve()
    visible = any(real.is_relative_to(b) for b in bound) or (
        conda is not None and real.is_relative_to(conda)
        and not real.is_relative_to(conda / "envs"))
    ro = [] if visible else [real]
    links = [(str(real), path)] if path != real else []
    return ro, links


@dataclass
class Session:
    wall: Wall
    token: str
    record: Path                       # placeholders created, outside the session's view
    label: str
    placeholders: list[Path] = field(default_factory=list)
    shared_fd: int | None = None       # shared project lock, held while the session is live
    record_fd: int | None = None       # lock on the record: "live", for a sweep

    def popen(self, inner: list[str], scope: bool = True, **kw: Any) -> subprocess.Popen[str]:
        """Start `inner` inside the wall; the token goes through a pipe, not argv."""
        read, write = os.pipe()
        os.write(write, b"\0".join(x.encode() for x in ("--setenv", TOKEN_VAR, self.token))
                 + b"\0")
        os.close(write)
        argv = (self.wall.argv(inner, read) if scope else self.wall.bwrap(inner, read))
        try:
            return subprocess.Popen(argv, pass_fds=(read,), text=True, **kw)
        finally:
            os.close(read)

    def resume_command(self, session_id: str | None) -> str:
        return (f"cd {self.wall.root} && CLAUDE_CONFIG_DIR={self.wall.config_dir} "
                f"{TOKEN_VAR}=\"$(cat {token_path()})\" claude --resume "
                f"{session_id or '<session id>'}")

    def close(self) -> list[Path]:
        """End the session: remove the placeholders if no other walled session of the
        project is live (else the last one does); returns those still there (to report)."""
        if self.shared_fd is None:
            return []                  # closed already
        shared, self.shared_fd = self.shared_fd, None
        record_fd, self.record_fd = self.record_fd, None
        return _end(self.record.parent, shared, record_fd)


def _end(d: Path, shared: int, record_fd: int | None) -> list[Path]:
    os.close(shared)
    exclusive = _try_lock(d / LOCK_NAME, fcntl.LOCK_EX)
    if record_fd is not None:
        os.close(record_fd)
    if exclusive is None:
        return []                      # another wall uses them: it removes them at its end
    try:
        return _sweep_locked(d)
    finally:
        os.close(exclusive)


LOCK_NAME = "wall.lock"


def lock_path(root: Path) -> Path:
    return sessions_dir(root) / LOCK_NAME


def _try_lock(path: Path, op: int, block: bool = False) -> int | None:
    """An fd holding `flock(op)` on `path`, or None if another holder conflicts."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(fd, op | (0 if block else fcntl.LOCK_NB))
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return fd


def _identity(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


def cleanup(record: Path) -> list[Path]:
    """Remove each recorded placeholder that is still the very inode the wall created,
    unchanged since (device, inode, ctime); return those on that inode that remain (written
    to meanwhile: reported, never removed). The caller holds the exclusive lock."""
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        entries = [(Path(e["path"]), list(e["id"])) for e in data["placeholders"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    left: list[Path] = []
    for p, ident in entries:
        try:
            st = p.lstat()
        except OSError:
            continue                    # already gone
        here = _identity(st)
        if here[:2] != ident[:2]:
            continue                    # another inode: not ours (the owner made a new one)
        if here == ident:               # untouched since the wall created it
            try:
                if p.is_dir() and not p.is_symlink():
                    p.rmdir()
                elif p.is_file() and st.st_size == 0:
                    p.unlink()
            except OSError:
                pass
        if p.exists() or p.is_symlink():
            left.append(p)
    if not left:
        record.unlink(missing_ok=True)
    return left


def _sweep_locked(d: Path) -> list[Path]:
    left: list[Path] = []
    for rec in sorted(d.glob("*.wall.json")):
        fd = _try_lock(rec, fcntl.LOCK_EX)
        if fd is None:
            continue                    # its session is live
        try:
            left += cleanup(rec)
        finally:
            os.close(fd)
    return left


def sweep(root: Path) -> list[Path]:
    """Placeholders of sessions that ended without cleanup (the runner was killed); nothing
    is touched while a walled session of the project is live."""
    d = sessions_dir(root)
    if not d.is_dir():
        return []
    exclusive = _try_lock(lock_path(root), fcntl.LOCK_EX)
    if exclusive is None:
        return []
    try:
        return _sweep_locked(d)
    finally:
        os.close(exclusive)


def _place(found: list[Mask], made: list[tuple[Path, list[int]]]) -> list[Mask]:
    """Create the placeholder of each missing protected path (the mount point of its mask)
    and add its identity to `made`; a path another wall created meanwhile is ro-bound."""
    out: list[Mask] = []
    for m in found:
        if m.exists:
            out.append(m)
            continue
        try:
            if m.is_dir:
                m.path.mkdir()
            else:
                os.close(os.open(m.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except FileExistsError:
            out.append(Mask(m.path, m.is_dir, True))
            continue
        made.append((m.path, _identity(m.path.lstat())))
        out.append(m)
    return out


def session_cpu_list(cpus: int) -> tuple[int, ...]:
    """The first `cpus` CPUs this process may run on (taskset fails outside them)."""
    return tuple(sorted(os.sched_getaffinity(0)))[:cpus]


def sessions_dir(root: Path) -> Path:
    return root / ".harness" / "sessions"


def require_tools() -> None:
    """Fail closed: no wall, no session."""
    for tool in ("bwrap", "taskset", *scope_prefix(1)[:1]):
        if not shutil.which(tool):
            raise SystemExit(f"`{tool}` is not installed: unattended sessions run only inside "
                             "the sandbox (docs/design.md 13)")


def open_session(project: Project, label: str, *, home: Path | None = None,
                 parent_env: Mapping[str, str] | None = None,
                 token_file: Path | None = None) -> Session:
    """Prepare one session's wall on disk: its config dir (fresh, from the template), the
    caches and envs dirs, and the record of the placeholders the wall will create."""
    token = read_token(token_file)
    root = project.root.resolve()
    home = (home or Path.home()).resolve()
    parent = os.environ if parent_env is None else parent_env
    _name, entry, free_floor = _registered(root)
    cpus = session_cpus(project, entry, free_floor)

    sdir = sessions_dir(root)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    config_dir = sdir / f"{stamp}-{label}"
    config_dir.mkdir(parents=True)
    for d in (root / ".harness" / "cache" / "pip", root / ".harness" / "cache" / "conda-pkgs",
              root / ".harness" / "envs"):
        d.mkdir(parents=True, exist_ok=True)
    # local state, never versioned; the config dir has its own (its parent is masked inside)
    for d in (root / ".harness" / "cache", root / ".harness" / "envs", sdir, config_dir):
        if not (d / ".gitignore").exists():
            (d / ".gitignore").write_text("*\n", encoding="utf-8")
    template = registry.home() / "wall" / "settings.json"     # never bound as a directory
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(json.dumps(SETTINGS, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(template, config_dir / "settings.json")   # same content outside the wall

    conda = home / "miniconda3"
    conda_root = conda if conda.is_dir() else None
    ro: list[Path] = []
    if conda_root:
        # the project's own envs are only <project>/.harness/envs (CONDA_ENVS_DIRS, inside
        # the project bind); envs of path_prepend (e.g. the dev env's bin/) are read-only
        envs = conda / "envs"
        for entry_path in project.config.path_prepend:
            p = Path(entry_path).expanduser()
            if p.is_relative_to(envs) and len(p.relative_to(envs).parts) >= 1:
                env_dir = envs / p.relative_to(envs).parts[0]
                if env_dir.is_dir() and env_dir not in ro and env_dir.name != STABLE_ENV:
                    ro.append(env_dir)
        if (envs / STABLE_ENV).is_dir():
            ro.append(envs / STABLE_ENV)                  # `harness hook ...` (13.1)
    symlinks: list[tuple[str, Path]] = []
    for binary in ("claude", "harness"):
        b_ro, b_links = _binary(binary, conda_root, [Path("/usr"), *ro])
        ro += [p for p in b_ro if p not in ro]
        symlinks += b_links

    # live from here: no sweep removes a placeholder this session may rely on
    shared = _try_lock(lock_path(root), fcntl.LOCK_SH, block=True)
    record = sdir / f"{config_dir.name}.wall.json"            # hidden by the tmpfs (D-013)
    record_fd = _try_lock(record, fcntl.LOCK_EX)
    assert shared is not None and record_fd is not None
    made: list[tuple[Path, list[int]]] = []

    def write_record() -> None:
        record.write_text(json.dumps({"pid": os.getpid(), "placeholders": [
            {"path": str(p), "id": ident} for p, ident in made]}), encoding="utf-8")

    try:
        pmasks = _place(project_masks(root), made)
        cmasks = _place(masks(config_dir, CONFIG_PROTECTED), made)
        write_record()
    except BaseException:
        write_record()
        _end(sdir, shared, record_fd)     # what was created is removed again
        raise
    cpu_list = session_cpu_list(cpus)
    cpus = len(cpu_list)
    wall = Wall(root=root, home=home, config_dir=config_dir, sessions_dir=sdir,
                template=template, cpus=cpus,
                env=wall_env(root, home, config_dir, cpus, parent),
                gpu=bool(entry.get("gpu", False)), conda=conda_root, ro=ro,
                symlinks=symlinks, project_masks=pmasks, config_masks=cmasks,
                cpu_list=cpu_list)
    return Session(wall=wall, token=token, record=record, label=label,
                   placeholders=[p for p, _ in made], shared_fd=shared, record_fd=record_fd)


def run(session: Session, inner: list[str], scope: bool = False,
        stdout: int | IO[Any] | None = subprocess.PIPE,
        timeout: float | None = 120) -> subprocess.CompletedProcess[str]:
    """Run one command inside the wall and clean up (tests, `harness shell` later)."""
    proc = session.popen(inner, scope=scope, stdout=stdout, stderr=subprocess.STDOUT)
    try:
        out, _ = proc.communicate(timeout=timeout)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        session.close()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, None)
