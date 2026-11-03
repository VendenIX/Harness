"""Where the agentic files of a project are versioned (`git.visibility`, `harness visibility`).

Three families of files:

- runtime (gate logs, transcripts, locks, the sidecar itself): always ignored;
- tooling (AGENTS.md, CLAUDE.md, .claude/, .harness/project.yaml, docs/agents/): the agents'
  configuration, comparable to an editor's settings folder;
- knowledge (docs/memory/, docs/tasks/, docs/reviews/): decisions, pitfalls, experiments,
  the task graph and the reviews.

Modes: `private` hides tooling and knowledge from the project repository; `knowledge` hides
the tooling only; `tracked` hides nothing. Hidden paths are listed in a managed block of
`.git/info/exclude` (local, never committed) and versioned in a sidecar repository,
`.harness/git`, used as `git --git-dir=.harness/git --work-tree=.`, without a remote: their
history is kept and cannot be pushed by accident.

ripgrep, which backs Claude Code's search tools, honours `.git/info/exclude`: hidden memory
would be skipped silently by agent searches. A managed block of `.ignore` re-includes every
hidden path for ripgrep; `.ignore` is itself excluded.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Literal

Mode = Literal["private", "knowledge", "tracked"]
MODES: tuple[str, ...] = ("private", "knowledge", "tracked")

TOOLING = ("AGENTS.md", "CLAUDE.md", ".claude/", ".harness/project.yaml", "docs/agents/")
KNOWLEDGE = ("docs/memory/", "docs/tasks/", "docs/reviews/")
AGENTIC = TOOLING + KNOWLEDGE
SIDECAR = Path(".harness") / "git"
IGNORE = ".ignore"
BEGIN = "# harness:managed begin visibility"
END = "# harness:managed end visibility"
TEMPLATE_GITIGNORE = Path(__file__).parent / "templates" / "project" / "dot-gitignore"


def gitignore_lines() -> list[str]:
    """The lines Harness puts into a project's .gitignore when it is not private."""
    return [ln for ln in TEMPLATE_GITIGNORE.read_text(encoding="utf-8").splitlines() if ln]


def runtime() -> list[str]:
    return [ln for ln in gitignore_lines() if not ln.startswith("#")]


def hidden(mode: str) -> tuple[str, ...]:
    return {"private": AGENTIC, "knowledge": TOOLING, "tracked": ()}[mode]


def _covers(spec: str, path: str) -> bool:
    path = path.strip("/")
    return path == spec.rstrip("/") or (spec.endswith("/") and path.startswith(spec))


def is_hidden(path: str, mode: str) -> bool:
    return any(_covers(spec, path) for spec in hidden(mode))


# --- git ---------------------------------------------------------------------------------------

def git(root: Path, *args: str, sidecar: bool = False) -> subprocess.CompletedProcess[str]:
    side = ["--git-dir", str(root / SIDECAR), "--work-tree", str(root)] if sidecar else []
    return subprocess.run(["git", *side, *args], cwd=root, capture_output=True, text=True,
                          check=False)


def is_repo(root: Path) -> bool:
    return git(root, "rev-parse", "--git-dir").returncode == 0


def has_sidecar(root: Path) -> bool:
    return (root / SIDECAR / "HEAD").is_file()


def exclude_path(root: Path) -> Path | None:
    """The project repository's info/exclude (shared by its worktrees)."""
    done = git(root, "rev-parse", "--git-path", "info/exclude")
    if done.returncode != 0:
        return None
    p = Path(done.stdout.strip())
    return p if p.is_absolute() else root / p


def _identity(root: Path) -> list[str]:
    """`-c user.*` options copied from the project repository, for sidecar commits."""
    out: list[str] = []
    for key in ("user.name", "user.email"):
        value = git(root, "config", key).stdout.strip()
        if value:
            out += ["-c", f"{key}={value}"]
    return out


def ensure_sidecar(root: Path) -> bool:
    """Create the sidecar repository when missing; returns True when it was created."""
    side = root / SIDECAR
    created = False
    if not has_sidecar(root):
        side.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(side)], check=True,
                       capture_output=True)
        git(root, "config", "status.showUntrackedFiles", "no", sidecar=True)
        created = True
    exclude = side / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    write_block(exclude, runtime())
    return created


def tracked(root: Path, specs: list[str] | tuple[str, ...], sidecar: bool = False) -> list[str]:
    """Files under `specs` tracked by the project repository (or the sidecar)."""
    if not specs or (sidecar and not has_sidecar(root)):
        return []
    done = git(root, "ls-files", "--", *[s.rstrip("/") for s in specs], sidecar=sidecar)
    return done.stdout.splitlines() if done.returncode == 0 else []


def _existing(root: Path, specs: list[str] | tuple[str, ...], sidecar: bool = False) -> list[str]:
    have = tracked(root, specs, sidecar)
    return [s.rstrip("/") for s in specs
            if (root / s).exists() or (root / s.rstrip("/")).is_symlink()
            or any(_covers(s, f) for f in have)]


def sidecar_commit(root: Path, specs: list[str] | tuple[str, ...], message: str) -> str:
    """Commit `specs` to the sidecar. Returns the short sha, "" when there was nothing to
    commit; raises RuntimeError with git's message on failure."""
    paths = _existing(root, specs, sidecar=True)
    if not paths:
        return ""
    add = git(root, "add", "-A", "--", *paths, sidecar=True)
    if add.returncode != 0:
        raise RuntimeError(add.stderr.strip())
    if not git(root, "diff", "--cached", "--name-only", "--", *paths,
               sidecar=True).stdout.strip():
        return ""
    done = git(root, *_identity(root), "commit", "-q", "-m", message, "--", *paths,
               sidecar=True)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or done.stdout.strip())
    return git(root, "rev-parse", "--short", "HEAD", sidecar=True).stdout.strip()


def sidecar_mark(root: Path) -> str:
    """Head and pending changes of the sidecar ("" without one): part of a progress mark."""
    if not has_sidecar(root):
        return ""
    head = git(root, "rev-parse", "-q", "--verify", "HEAD", sidecar=True).stdout.strip()
    status = git(root, "status", "--porcelain", "--untracked-files=all", "--",
                 *[s.rstrip("/") for s in AGENTIC], sidecar=True).stdout
    return head + "\n" + status


# --- managed blocks ----------------------------------------------------------------------------

def write_block(path: Path, lines: list[str]) -> bool:
    """Replace (or add, or remove when `lines` is empty) the managed block of `path`.
    Returns True when the file changed. A file left empty is removed."""
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    pattern = re.compile(rf"\n?{re.escape(BEGIN)}\n.*?{re.escape(END)}\n?", re.S)
    rest = pattern.sub("\n", text).strip("\n")
    block = "\n".join([BEGIN, *lines, END]) if lines else ""
    new = "\n\n".join(p for p in (rest, block) if p)
    new = new + "\n" if new else ""
    if new == text:
        return False
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new, encoding="utf-8")
    elif path.is_file():
        path.unlink()
    return True


def exclude_lines(mode: str) -> list[str]:
    specs = list(hidden(mode))
    if not specs:
        return []
    out = ["# agent tooling: versioned in .harness/git (see `harness visibility`)", *specs,
           IGNORE]
    if mode == "private":
        out += runtime()
    return out


def ignore_lines(mode: str) -> list[str]:
    """ripgrep re-inclusions of the hidden paths (Claude Code's search tools)."""
    return [f"!{s}" for s in hidden(mode)]


def _gitignore_change(text: str, mode: str) -> str:
    """The project's .gitignore with Harness lines removed (private) or completed."""
    ours = gitignore_lines()
    lines = text.splitlines()
    if mode == "private":
        kept = [ln for ln in lines if ln not in ours]
        while kept and not kept[-1]:
            kept.pop()
        return "\n".join(kept) + "\n" if kept else ""
    missing = [ln for ln in ours if ln not in lines]
    if not missing:
        return text
    sep = "" if not text or text.endswith("\n") else "\n"
    return text + sep + "\n".join(missing) + "\n"


# --- configuration -----------------------------------------------------------------------------

def set_mode(config: Path, mode: str) -> None:
    """Write `git.visibility` into project.yaml, keeping its comments."""
    text = config.read_text(encoding="utf-8")
    line = f"  visibility: {mode}"
    if re.search(r"^  visibility: .*$", text, re.M):
        text = re.sub(r"^  visibility: [a-z]+", line, text, count=1, flags=re.M)
    elif re.search(r"^git:[ \t]*(#.*)?$", text, re.M):
        text = re.sub(r"^(git:[ \t]*(#.*)?)$",
                      lambda m: m.group(1) + "\n" + line
                      + "      # private | knowledge | tracked: `harness visibility`",
                      text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\ngit:\n{line}\n"
    config.write_text(text, encoding="utf-8")


# --- setup, switch, status ---------------------------------------------------------------------

def setup(root: Path, mode: str) -> list[str]:
    """Local side of a mode (exclude and .ignore blocks, sidecar and its first commit), used by
    `harness init`. Never touches the project repository's index. Returns notes."""
    notes: list[str] = []
    if not is_repo(root):
        if mode != "tracked":
            notes.append(f"not a git repository: after `git init`, run `harness visibility "
                         f"{mode}` to hide the agent tooling")
        return notes
    exclude = exclude_path(root)
    if exclude is not None:
        write_block(exclude, exclude_lines(mode))
    if mode == "tracked":
        return notes
    if IGNORE in tracked(root, [IGNORE]):
        notes.append(f"{IGNORE} is tracked: Harness did not add its search re-inclusions; "
                     "agents' searches may skip hidden paths")
    else:
        write_block(root / IGNORE, ignore_lines(mode))
    ensure_sidecar(root)
    try:
        sidecar_commit(root, hidden(mode), "harness init")
    except RuntimeError as e:
        notes.append(f"sidecar commit failed: {e}")
    if leaked := tracked(root, hidden(mode)):
        notes.append(f"{len(leaked)} agent file(s) already tracked by the project repository: "
                     f"`harness visibility {mode}` untracks them (they stay on disk)")
    return notes


def switch(project_root: Path, current: str, mode: str, protected: list[str], *,
           dry_run: bool = False, commit: bool = True) -> list[str]:
    """Move the agentic paths to where `mode` versions them. Files never leave the disk and
    history is never rewritten. Returns the report lines (the plan, under `dry_run`)."""
    from harness.project import CONFIG

    root = project_root
    if mode not in MODES:
        raise SystemExit(f"unknown mode {mode!r}: one of {', '.join(MODES)}")
    if not is_repo(root):
        raise SystemExit("not a git repository")
    out: list[str] = []
    hide = list(hidden(mode))
    # paths the mode versions in the project repository and that it does not track yet
    share = [s for s in AGENTIC if s not in hide and not tracked(root, [s])]
    untrack = sorted({s for s in hide if tracked(root, [s])})
    gitignore = root / ".gitignore"
    old_ignore = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
    new_ignore = _gitignore_change(old_ignore, mode)
    exclude = exclude_path(root)

    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    touches_index = bool(untrack or share or new_ignore != old_ignore)
    if commit and touches_index and branch in protected:
        raise SystemExit(f"{branch} is protected: switch to a work branch first "
                         "(or --no-commit to only stage the changes)")
    if commit and touches_index and git(root, "diff", "--cached", "--name-only").stdout.strip():
        raise SystemExit("the index already holds staged changes: commit or unstage them first "
                         "(the visibility commit takes the whole index)")
    if untrack and (pushed := git(root, "log", "--remotes", "-1", "--format=%h", "--",
                                  *[s.rstrip("/") for s in untrack]).stdout.strip()):
        out.append(f"warning: {', '.join(untrack)} are already in pushed history (commit "
                   f"{pushed}); hiding them now does not remove them from it (rewriting "
                   "published history is the owner's decision)")

    out.append(f"mode: {current} -> {mode}")
    if hide:
        out.append(f"sidecar {SIDECAR}: version {', '.join(hide)}")
    if untrack:
        out.append(f"project repository: untrack {', '.join(untrack)} (files stay on disk)")
    if share:
        out.append(f"project repository: track {', '.join(share)}")
    if new_ignore != old_ignore:
        out.append(".gitignore: " + ("remove the Harness lines" if mode == "private"
                                     else "add the Harness lines"))
    if exclude is not None:
        out.append(f"info/exclude: {len(hide)} hidden path(s)" if hide
                   else "info/exclude: Harness block removed")
    if dry_run:
        return ["dry run, nothing changed:", *[f"  {ln}" for ln in out]]

    set_mode(root / CONFIG, mode)
    if hide:
        ensure_sidecar(root)
        head = git(root, "rev-parse", "--short", "HEAD").stdout.strip() or "-"
        try:
            sha = sidecar_commit(root, hide, f"visibility: {mode} (project {head})")
            if sha:
                out.append(f"sidecar commit {sha}")
        except RuntimeError as e:
            raise SystemExit(f"sidecar commit failed, nothing else changed: {e}") from e
    if exclude is not None:
        write_block(exclude, exclude_lines(mode))
    if IGNORE in tracked(root, [IGNORE]):
        if hide:
            out.append(f"note: {IGNORE} is tracked: search re-inclusions not written")
    else:
        write_block(root / IGNORE, ignore_lines(mode))
    if new_ignore != old_ignore:
        if new_ignore:
            gitignore.write_text(new_ignore, encoding="utf-8")
        else:
            gitignore.unlink()
    paths: list[str] = []
    if untrack:
        done = git(root, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--",
                   *[s.rstrip("/") for s in untrack])
        if done.returncode != 0:
            raise SystemExit(f"git rm --cached failed: {done.stderr.strip()}")
        paths += [s.rstrip("/") for s in untrack]
    if share and (present := _existing(root, share)):
        git(root, "add", "-A", "--", *present)
        paths += present
    if new_ignore != old_ignore and (new_ignore or tracked(root, [".gitignore"])):
        git(root, "add", "-A", "--", ".gitignore")
        paths.append(".gitignore")
    staged = paths and git(root, "diff", "--cached", "--name-only", "--", *paths).stdout.strip()
    if staged and commit:
        message = ("Stop tracking local tool files" if mode == "private"
                   else "Track shared project files")
        # the whole index: `commit -- <paths>` would take the files back from the disk
        done = git(root, "commit", "-q", "-m", message)
        if done.returncode != 0:
            raise SystemExit(f"commit failed (changes staged): {done.stderr.strip()}")
        out.append(f"project commit {git(root, 'rev-parse', '--short', 'HEAD').stdout.strip()}"
                   f" on {branch}")
    elif staged:
        out.append("project repository: changes staged, not committed (--no-commit)")
    return out


def status(root: Path, mode: str) -> str:
    """The mode and, per agentic path, where it is versioned and where it should be."""
    lines = [f"visibility: {mode}"
             + ("" if has_sidecar(root) else " (no sidecar repository yet)")]
    problems = 0
    for spec in AGENTIC:
        in_project = bool(tracked(root, [spec]))
        in_sidecar = bool(tracked(root, [spec], sidecar=True))
        exists = (root / spec).exists() or (root / spec.rstrip("/")).is_symlink()
        where = ("project + sidecar" if in_project and in_sidecar else
                 "project" if in_project else "sidecar" if in_sidecar else
                 "not versioned" if exists else "absent")
        want = "sidecar" if spec in hidden(mode) else "project"
        ok = where in ("absent", want) or (want == "project" and where in (
            "project + sidecar", "not versioned"))
        problems += not ok
        lines.append(f"  {'ok' if ok else '!!'}  {spec:<24} {where}"
                     + ("" if ok else f" (expected: {want})"))
    if problems:
        lines.append(f"{problems} path(s) not where `{mode}` puts them: "
                     f"`harness visibility {mode}` fixes it")
    return "\n".join(lines)
