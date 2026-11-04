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

A mask only holds while its parent cannot be renamed away (P-005): only mount points resist a
rename (EBUSY). So every directory that holds a mask or state the supervisor writes is itself a
mount point inside the wall: the project bind, `.git` and the sidecar `.harness/git`
(self-bound, then their `hooks`, `config` and `commondir` masked), `.harness`, `.harness/cache`,
`.harness/envs` (self-bound), `.harness/sessions` (tmpfs), the config dir (bound),
`.harness/runs` and `.harness/project.yaml` (ro). On the host the supervisor never follows a
symlink in the project: every directory it creates or writes for the wall is reached component
by component with `O_NOFOLLOW` from the project root, every file is opened with `O_NOFOLLOW`
(new ones with `O_EXCL`), and anything else fails closed (`WallError`, one line) before any
write. The project files it reads (the task graph, `read_project_file`) are reached the same
way, regular files only, and their errors quote nothing of them. A protected path that is a
symlink, wherever it points, fails closed too.
"""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager, suppress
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
# a `commondir` file redirects git to another repository's config (and its core.fsmonitor):
# masked, when missing, by a placeholder holding "." (the git dir itself), so git still works
COMMONDIR = "commondir"
COMMONDIR_TEXT = b".\n"
# the sidecar repository of harness/visibility.py: the host runs git on it too
SIDECAR = Path(".harness") / "git"
# under .harness: written by the supervisor during a session (runs/), or deciding the wall
# itself (project.yaml: `sandbox`, `path_prepend`): read-only inside
HARNESS_RO: tuple[tuple[str, bool], ...] = (("runs", True), ("project.yaml", False))
# plain directories the supervisor makes (and may write) under the project for the wall
HARNESS_DIRS = (".harness", ".harness/sessions", ".harness/cache", ".harness/cache/pip",
                ".harness/cache/conda-pkgs", ".harness/envs", ".harness/runs")
SELF_BOUND = (".harness", ".harness/cache", ".harness/envs")
# config forced on the supervisor's own git commands (runner, visibility): a session can
# commit a nested repository (a gitlink) whose own config the host's `git status` would run
HOST_GIT_CONFIG = (("core.fsmonitor", "false"), ("diff.ignoreSubmodules", "all"))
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


class WallError(SystemExit):
    """Fail closed: no wall, no session, nothing written; a one-line reason."""


def _refuse(path: Path, why: str) -> WallError:
    return WallError(f"sandbox: {path} {why}; no walled session starts (fail closed): "
                     "check what replaced it")


@dataclass(frozen=True)
class Mask:
    """A protected path: ro-bound when it exists, masked by an empty placeholder otherwise
    (a placeholder with `content` is ro-bound over itself)."""
    path: Path
    is_dir: bool
    exists: bool
    content: bytes = b""

    def args(self) -> list[str]:
        p = str(self.path)
        if self.exists or self.content:
            return ["--ro-bind", p, p]
        if self.is_dir:
            return ["--tmpfs", p, "--remount-ro", p]
        return ["--ro-bind", "/dev/null", p]     # never --ro-bind-try (P-003)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _existing(path: Path, root: Path) -> bool:
    """Whether a protected path exists. A symlink there fails closed, wherever it points: a
    bind follows it (one pointing outside would show its target inside the wall) and the
    symlink itself stays removable, so the session could replace the protected path."""
    st = _lstat(path)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise _refuse(path, "is a symlink")
    return True


def masks(base: Path, entries: tuple[tuple[str, bool], ...],
          root: Path | None = None) -> list[Mask]:
    root = root or base
    return [Mask(base / rel, is_dir, _existing(base / rel, root)) for rel, is_dir in entries]


def _gitdir(path: Path, root: Path) -> tuple[list[Path], list[Mask]]:
    """A git directory the host runs git on: self-bound so it cannot be renamed or replaced,
    its hooks, config and commondir masked. A gitfile (worktree, submodule) is ro (its git dir
    is outside, not bound: git does not work inside); none at all is masked by an empty ro
    directory, so no repository can appear there; a symlink fails closed."""
    st = _lstat(path)
    if st is None:
        return [], [Mask(path, True, False)]
    if stat.S_ISLNK(st.st_mode):
        raise _refuse(path, "is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return [], [Mask(path, False, True)]
    if not os.listdir(path):        # no repository (another live wall's placeholder): ro
        return [], [Mask(path, True, True)]
    found = masks(path, GIT_PROTECTED, root)
    found.append(Mask(path / COMMONDIR, False, _existing(path / COMMONDIR, root),
                      COMMONDIR_TEXT))
    return [path], found


def project_layout(root: Path) -> tuple[list[Path], list[Mask]]:
    """(directories self-bound rw, in order; masks over them) for the project at `root`."""
    binds = [root / rel for rel in SELF_BOUND]
    found = masks(root, PROTECTED)
    for gitdir in (root / ".git", root / SIDECAR):
        b, m = _gitdir(gitdir, root)
        binds += b
        found += m
    found += masks(root / ".harness", HARNESS_RO, root)
    return binds, found


def project_masks(root: Path) -> list[Mask]:
    return project_layout(root)[1]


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
    self_binds: list[Path] = field(default_factory=list)  # rw over themselves: no rename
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
        for p in self.self_binds:                        # parents before the masks in them
            a += ["--bind", str(p), str(p)]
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
        return _end(self.wall.root, shared, record_fd)


def _end(root: Path, shared: int, record_fd: int | None) -> list[Path]:
    """Release this session's locks, its record first: whoever ends last (gets the exclusive
    lock) then finds every record free and cleans them all, this one included."""
    if record_fd is not None:
        os.close(record_fd)
    os.close(shared)
    with _dir(root, SESSIONS) as sfd:
        exclusive = _lock_at(sfd, LOCK_NAME, fcntl.LOCK_EX)
        if exclusive is None:
            return []                  # another wall uses them: it removes them at its end
        try:
            return _sweep_locked(root, sfd)
        finally:
            os.close(exclusive)


LOCK_NAME = "wall.lock"
SESSIONS = ".harness/sessions"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def lock_path(root: Path) -> Path:
    return sessions_dir(root) / LOCK_NAME


def _open_dir(root: Path, rel: str | Path, create: bool = False,
              fail: Callable[[Path, str], WallError] = _refuse) -> int:
    """An fd of `root/rel`, reached from the (resolved) root one component at a time without
    following any symlink; with `create`, missing directories are made on the way. A symlink
    or a non-directory fails closed (WallError built by `fail`: `_refuse` before a session,
    `_unreadable` on the supervisor's read path); a missing one raises FileNotFoundError."""
    fd = os.open(root, _DIR_FLAGS)
    here = root
    try:
        for name in Path(rel).parts:
            here = here / name
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, 0o755, dir_fd=fd)
            try:
                nxt = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError:
                raise fail(here, "is not a plain directory (a symlink?)") from None
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _dir(root: Path, rel: str | Path, create: bool = False) -> Iterator[int]:
    fd = _open_dir(root, rel, create)
    try:
        yield fd
    finally:
        os.close(fd)


def _lstat_at(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _write_new(fd: int, name: str, data: bytes, where: Path) -> os.stat_result | None:
    """Create `name` in the directory `fd` with `data` and return its stat, or None when a
    regular file is there already; anything else there (a symlink) fails closed."""
    try:
        f = os.open(name, _NEW_FILE, 0o644, dir_fd=fd)
    except FileExistsError:
        st = _lstat_at(fd, name)
        if st is not None and not stat.S_ISREG(st.st_mode):
            raise _refuse(where / name, "is not a regular file (a symlink?)") from None
        return None
    try:
        os.write(f, data)
    finally:
        os.close(f)
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _lock_at(fd: int, name: str, op: int, block: bool = False) -> int | None:
    """An fd holding `flock(op)` on `name` in the directory `fd`, or None if another holder
    conflicts (or the file is gone); a symlink there fails with ELOOP, never followed."""
    try:
        lock = os.open(name, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600,
                       dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise _refuse(Path(f"/proc/self/fd/{fd}").readlink() / name,
                      "cannot be opened as a plain file (a symlink?)") from None
    try:
        fcntl.flock(lock, op | (0 if block else fcntl.LOCK_NB))
    except OSError as e:
        os.close(lock)
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return lock


def _try_lock(path: Path, op: int, block: bool = False) -> int | None:
    """`_lock_at` by path (its last component is never followed)."""
    try:
        fd = os.open(path.parent, _DIR_FLAGS)
    except FileNotFoundError:
        return None
    try:
        return _lock_at(fd, path.name, op, block)
    finally:
        os.close(fd)


def _identity(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


def _read_record(fd: int, name: str) -> list[tuple[Path, list[int], int]]:
    try:
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        with os.fdopen(f, encoding="utf-8") as stream:
            data = json.load(stream)
        return [(Path(e["path"]), list(e["id"]), int(e.get("size", 0)))
                for e in data["placeholders"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _remove(root: Path, p: Path, ident: list[int], size: int) -> bool:
    """Remove the placeholder `p` if it is still the very inode the wall created, unchanged
    since (device, inode, ctime, size); its parent is reached without following symlinks.
    Returns whether something of that inode remains there."""
    try:
        rel = p.parent.relative_to(root)
        pfd = _open_dir(root, rel)
    except (ValueError, OSError, WallError):
        return False                    # not under the project, or its parent is gone/replaced
    try:
        st = _lstat_at(pfd, p.name)
        if st is None or _identity(st)[:2] != ident[:2]:
            return False                # gone, or another inode: not ours (the owner's own)
        if _identity(st) == ident:      # untouched since the wall created it
            try:
                if stat.S_ISDIR(st.st_mode):
                    os.rmdir(p.name, dir_fd=pfd)
                elif stat.S_ISREG(st.st_mode) and st.st_size == size:
                    os.unlink(p.name, dir_fd=pfd)
            except OSError:
                pass
        return _lstat_at(pfd, p.name) is not None
    finally:
        os.close(pfd)


def cleanup(record: Path, root: Path | None = None) -> list[Path]:
    """Remove each recorded placeholder that is still the very inode the wall created,
    unchanged since; return those on that inode that remain (written to meanwhile: reported,
    never removed). The caller holds the exclusive lock. `root` (default: the project of a
    record under `.harness/sessions/`) bounds where anything is removed."""
    root = root or record.parent.parent.parent
    try:
        dfd = _open_dir(root, record.parent.relative_to(root))
    except (ValueError, OSError, WallError):
        return []
    try:
        entries = _read_record(dfd, record.name)
        left = [p for p, ident, size in entries if _remove(root, p, ident, size)]
        if not left:
            with suppress(FileNotFoundError):
                os.unlink(record.name, dir_fd=dfd)
        return left
    finally:
        os.close(dfd)


def _sweep_locked(root: Path, sfd: int) -> list[Path]:
    left: list[Path] = []
    d = sessions_dir(root)
    for name in sorted(n for n in os.listdir(sfd) if n.endswith(".wall.json")):
        fd = _lock_at(sfd, name, fcntl.LOCK_EX)
        if fd is None:
            continue                    # its session is live
        try:
            left += cleanup(d / name, root)
        finally:
            os.close(fd)
    return left


def sweep(root: Path) -> list[Path]:
    """Placeholders of sessions that ended without cleanup (the runner was killed); nothing
    is touched while a walled session of the project is live. A planted symlink on the way
    fails closed."""
    root = root.resolve()
    try:
        sfd = _open_dir(root, SESSIONS)
    except FileNotFoundError:
        return []
    try:
        exclusive = _lock_at(sfd, LOCK_NAME, fcntl.LOCK_EX)
        if exclusive is None:
            return []
        try:
            return _sweep_locked(root, sfd)
        finally:
            os.close(exclusive)
    finally:
        os.close(sfd)


def prepare(root: Path) -> None:
    """Make (or check) the plain directories and `.gitignore`s the supervisor needs under the
    project for the wall, never following a symlink; fail closed (WallError) before writing
    anything through one. Called before the supervisor's first write under `.harness`."""
    root = root.resolve()
    for rel in HARNESS_DIRS:
        os.close(_open_dir(root, rel, create=True))
    # local state, never versioned (each config dir gets its own: its parent is masked)
    for rel in (".harness/cache", ".harness/envs", SESSIONS):
        with _dir(root, rel) as fd:
            _write_new(fd, ".gitignore", b"*\n", root / rel)


def _sq(text: str) -> str:
    """Single-quote `text` as git quotes a GIT_CONFIG_PARAMETERS entry (sq_quote_buf)."""
    return "'" + text.replace("'", "'\\''").replace("!", "'\\!'") + "'"


def harden_host_git(env: MutableMapping[str, str]) -> None:
    """Make HOST_GIT_CONFIG win in `env`, inherited by every git the supervisor runs (and by
    the git of a submodule). For git the last value of a key wins, and it reads
    GIT_CONFIG_PARAMETERS (`git -c`) after the GIT_CONFIG_COUNT/KEY/VALUE entries: so ours
    are appended after any owner-set GIT_CONFIG_KEY_i, and, when the owner set
    GIT_CONFIG_PARAMETERS, at its end too (the owner's other entries are kept). Idempotent:
    nothing is added when the last entries are ours already. Only called for a walled run
    (`sandbox: true`); the default leaves os.environ alone."""
    try:
        n = max(int(env.get("GIT_CONFIG_COUNT", "0")), 0)
    except ValueError:
        n = 0
    k = len(HOST_GIT_CONFIG)
    tail = [(env.get(f"GIT_CONFIG_KEY_{i}"), env.get(f"GIT_CONFIG_VALUE_{i}"))
            for i in range(n - k, n)] if n >= k else []
    if tail != list(HOST_GIT_CONFIG):
        for key, value in HOST_GIT_CONFIG:
            env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
            n += 1
    env["GIT_CONFIG_COUNT"] = str(n)
    params = env.get("GIT_CONFIG_PARAMETERS", "")
    if params.strip():
        ours = " ".join(_sq(f"{key}={value}") for key, value in HOST_GIT_CONFIG)
        if not params.rstrip().endswith(ours):
            env["GIT_CONFIG_PARAMETERS"] = f"{params.rstrip()} {ours}"


READ_MAX = 16 * 1024 * 1024
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


def read_project_file(root: Path, rel: str | Path, limit: int = READ_MAX) -> bytes:
    """The bytes of the regular file `root/rel`, reached from the (resolved) root without
    following any symlink (`_open_dir`, then `O_NOFOLLOW`): what a supervisor of a walled run
    reads of a file a session could have replaced. A symlink, FIFO, device, directory, missing
    file or a file over `limit` bytes fails closed with one line (WallError) that quotes
    nothing of the file; `O_NONBLOCK` keeps a FIFO from hanging the open."""
    root = root.resolve()
    rel = Path(rel)
    where = root / rel
    try:
        dfd = _open_dir(root, rel.parent, fail=_unreadable)
    except FileNotFoundError:
        raise _unreadable(where, "is missing") from None
    try:
        try:
            f = os.open(rel.name, _READ_FLAGS, dir_fd=dfd)
        except FileNotFoundError:
            raise _unreadable(where, "is missing") from None
        except OSError:
            raise _unreadable(where, "is not a regular file (a symlink?)") from None
    finally:
        os.close(dfd)
    try:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode):
            raise _unreadable(where, "is not a regular file")
        if st.st_size > limit:
            raise _unreadable(where, f"is larger than {limit} bytes")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(f, 1 << 16):
            size += len(chunk)
            if size > limit:        # grew while read
                raise _unreadable(where, f"is larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise _unreadable(where, "could not be read") from None
    finally:
        os.close(f)


def _unreadable(path: Path, why: str) -> WallError:
    return WallError(f"sandbox: {path} {why}; the supervisor of a walled run reads only "
                     "regular files of its project (fail closed): check what replaced it")


def _place(root: Path, found: list[Mask], made: list[tuple[Path, list[int], int]]) -> list[Mask]:
    """Create the placeholder of each missing protected path (the mount point of its mask),
    from a parent reached without following symlinks, and add its identity to `made`; a path
    another wall created meanwhile is ro-bound."""
    out: list[Mask] = []
    for m in found:
        if m.exists:
            out.append(m)
            continue
        with _dir(root, m.path.parent.relative_to(root)) as pfd:
            if m.is_dir:
                try:
                    os.mkdir(m.path.name, 0o755, dir_fd=pfd)
                except FileExistsError:
                    st = None
                else:
                    st = os.stat(m.path.name, dir_fd=pfd, follow_symlinks=False)
            else:
                st = _write_new(pfd, m.path.name, m.content, m.path)
        if st is None:
            out.append(Mask(m.path, m.is_dir, _existing(m.path, root), m.content))
            continue
        made.append((m.path, _identity(st), len(m.content)))
        out.append(m)
    return out


def session_cpu_list(cpus: int) -> tuple[int, ...]:
    """The first `cpus` CPUs this process may run on (taskset fails outside them)."""
    return tuple(sorted(os.sched_getaffinity(0)))[:cpus]


def sessions_dir(root: Path) -> Path:
    return root / SESSIONS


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

    prepare(root)
    binds, found = project_layout(root)      # symlinks out of the project fail closed here
    sdir = sessions_dir(root)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    config_dir = sdir / f"{stamp}-{label}"
    template = registry.home() / "wall" / "settings.json"     # never bound as a directory
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(json.dumps(SETTINGS, indent=2) + "\n", encoding="utf-8")
    with _dir(root, SESSIONS) as sfd:
        os.mkdir(config_dir.name, 0o700, dir_fd=sfd)
    with _dir(root, Path(SESSIONS) / config_dir.name) as cfd:
        _write_new(cfd, ".gitignore", b"*\n", config_dir)
        # same content outside the wall (ro-bound over it inside)
        _write_new(cfd, "settings.json", template.read_bytes(), config_dir)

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
    record = sdir / f"{config_dir.name}.wall.json"            # hidden by the tmpfs (D-013)
    with _dir(root, SESSIONS) as sfd:
        shared = _lock_at(sfd, LOCK_NAME, fcntl.LOCK_SH, block=True)
        record_fd = _lock_at(sfd, record.name, fcntl.LOCK_EX)
    if shared is None or record_fd is None:
        for fd in (shared, record_fd):
            if fd is not None:
                os.close(fd)
        raise WallError(f"sandbox: could not lock {sdir} (removed meanwhile?); "
                        "no walled session starts")
    made: list[tuple[Path, list[int], int]] = []

    def write_record() -> None:        # through the locked fd: no path is followed
        data = json.dumps({"pid": os.getpid(), "placeholders": [
            {"path": str(p), "id": ident, "size": size} for p, ident, size in made]})
        os.ftruncate(record_fd, 0)
        os.pwrite(record_fd, data.encode(), 0)

    try:
        pmasks = _place(root, found, made)
        cmasks = _place(root, masks(config_dir, CONFIG_PROTECTED), made)
        write_record()
    except BaseException:
        write_record()
        _end(root, shared, record_fd)     # what was created is removed again
        raise
    cpu_list = session_cpu_list(cpus)
    cpus = len(cpu_list)
    wall = Wall(root=root, home=home, config_dir=config_dir, sessions_dir=sdir,
                template=template, cpus=cpus,
                env=wall_env(root, home, config_dir, cpus, parent),
                gpu=bool(entry.get("gpu", False)), conda=conda_root, ro=ro,
                symlinks=symlinks, self_binds=binds, project_masks=pmasks,
                config_masks=cmasks, cpu_list=cpu_list)
    return Session(wall=wall, token=token, record=record, label=label,
                   placeholders=[p for p, _, _ in made], shared_fd=shared, record_fd=record_fd)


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
