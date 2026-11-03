"""Claude Code hooks installed in each project (`.claude/settings.json` -> `harness hook <event>`):
they keep the orchestrator session short. The model cannot measure its own context and a
model trained to persist does not stop by itself, so the code measures and decides:

- `post-tool-use`: reads the session's context size from its transcript; past
  `session.soft_tokens` it asks the session to stop at the next task close, past
  `session.hard_tokens` to hand off the current task and stop; either way it writes
  `.harness/next.md` (summary and next prompt) first.
- `stop`: once that file is written, tells the owner to `/clear` and `/objective`, or, inside
  `session.run_window`, hands the objective over to `harness run --until <end> --detach`
  (a session cannot clear itself; the runner starts fresh ones).
- `session-start`: after `/clear` or at startup, injects `.harness/next.md`; after a
  compaction, asks the session to wrap up.

A hook never fails the session: any error is logged to `.harness/session/hooks.log`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
import traceback
from pathlib import Path
from typing import Any

import yaml

from harness import project as proj
from harness import runner
from harness.tasks import graph as g

NEXT = Path(".harness") / "next.md"
STATE = Path(".harness") / "session"
RUN_ENV = "HARNESS_RUN"         # set by `harness run` in the sessions it starts
TAIL_BYTES = 2_000_000
NEXT_MAX_CHARS = 6000


def context_tokens(transcript: Path) -> int | None:
    """Context size of the main conversation at its last model call: input + cache read + cache
    creation tokens of the last main-thread assistant message (output excluded)."""
    if not transcript.is_file():
        return None
    with transcript.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - TAIL_BYTES))
        lines = f.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message")
        if event.get("type") != "assistant" or event.get("isSidechain") \
                or not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
            continue
        u = message["usage"]
        return sum(int(u.get(k) or 0) for k in
                   ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return None


def in_window(window: str, now: dt.datetime) -> str | None:
    """End time "HH:MM" when `now` is inside the "HH:MM-HH:MM" window (overnight allowed)."""
    if not window:
        return None
    start, end = window.split("-")

    def minutes(hhmm: str) -> int:
        h, m = (int(x) for x in hhmm.split(":"))
        return h * 60 + m

    s, e, n = minutes(start), minutes(end), now.hour * 60 + now.minute
    inside = s <= n < e if s <= e else (n >= s or n < e)
    return end if inside else None


def read_next(path: Path) -> tuple[dict[str, Any], str]:
    """Front matter and body of `.harness/next.md` (an empty dict when it has none)."""
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n") and (end := text.find("\n---", 4)) > 0:
        try:
            meta = yaml.safe_load(text[4:end]) or {}
        except yaml.YAMLError:
            meta = {}
        return (meta if isinstance(meta, dict) else {}), text[end + 4:].lstrip("\n")
    return {}, text


# --- per-session state ------------------------------------------------------------------------

def _state_path(p: proj.Project, session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c in "-_") or "unknown"
    return p.root / STATE / f"{safe}.json"


def _load_state(p: proj.Project, session_id: str) -> dict[str, Any]:
    path = _state_path(p, session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(p: proj.Project, session_id: str, state: dict[str, Any]) -> None:
    path = _state_path(p, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _context(event: str, text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


# --- events -----------------------------------------------------------------------------------

def _closes_task(payload: dict[str, Any]) -> bool:
    command = (payload.get("tool_input") or {}).get("command", "")
    return payload.get("tool_name") == "Bash" and "harness task close" in str(command)


def post_tool_use(p: proj.Project, payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("agent_id"):
        return None                     # a subagent's tool call: its context is not ours
    tokens = context_tokens(Path(str(payload.get("transcript_path", ""))))
    cfg = p.config.session
    if tokens is None or tokens < cfg.soft_tokens:
        return None
    level = "hard" if tokens >= cfg.hard_tokens else "soft"
    session_id = str(payload.get("session_id", ""))
    state = _load_state(p, session_id)
    first_hard = level == "hard" and state.get("level") != "hard"
    if not (first_hard or _closes_task(payload)):
        return None                     # soft: speak only at a task boundary
    if state.get("level") != level:
        state = {"level": level, "asked_at": time.time()}   # a new level asks again
        _save_state(p, session_id, state)
    k = tokens // 1000
    head = (f"Harness: this session's context is {k}k tokens (limits: "
            f"{cfg.soft_tokens // 1000}k soft, {cfg.hard_tokens // 1000}k hard). ")
    if level == "soft":
        todo = "Start no new task. "
    else:
        todo = ("Finish the current task now if it is a step from closing; otherwise record "
                "its state (`harness task close <id> blocked`, or a handoff in the graph) "
                "without starting new work. ")
    return _context("PostToolUse", head + todo + (
        f"Then write `{NEXT}` and stop with the stop summary (\"Session length\" in "
        "docs/agents/orchestration.md): a fresh session continues from that file."))


def stop(p: proj.Project, payload: dict[str, Any]) -> dict[str, Any] | None:
    session_id = str(payload.get("session_id", ""))
    state = _load_state(p, session_id)
    if not state.get("level") or state.get("done"):
        return None                     # no length limit reached in this session
    nxt = p.root / NEXT
    written = nxt.is_file() and nxt.stat().st_mtime >= float(state.get("asked_at", 0)) - 1
    if not written:
        if state.get("level") == "hard" and not state.get("reminded") \
                and not payload.get("stop_hook_active"):
            state["reminded"] = True
            _save_state(p, session_id, state)
            return {"decision": "block", "reason": (
                f"Harness: before stopping, write `{NEXT}` (format: \"Session length\" in "
                "docs/agents/orchestration.md) so a fresh session can continue.")}
        return None
    state["done"] = True
    _save_state(p, session_id, state)
    if os.environ.get(RUN_ENV):
        return None                     # `harness run` starts the next session itself
    meta, _ = read_next(nxt)
    end = in_window(p.config.session.run_window, dt.datetime.now())
    if end and meta.get("status", "continue") == "continue":
        message = _hand_over(p, meta, end)
        if message:
            return {"systemMessage": message}
    return {"systemMessage": (
        f"Harness: this session is long; its summary and next prompt are in {NEXT}. "
        "Type /clear, then /objective, to continue in a fresh session.")}


def _hand_over(p: proj.Project, meta: dict[str, Any], end: str) -> str | None:
    """Start `harness run` in the background on the objective of next.md; None if there is
    nothing to hand over or a run is already going."""
    pid_file = runner.runs_dir(p) / "runner.pid"
    if pid_file.is_file() and runner._alive(int(pid_file.read_text() or 0)):
        return None
    graph = g.load_graph(p)
    try:
        objective = runner.pick_objective(graph, str(meta["objective"]) if meta.get("objective")
                                          else None)
    except SystemExit:
        return None
    if runner.why_stop(graph, objective) is not None:
        return None
    pid = runner.detach(p, ["run", "--objective", objective, "--until", end, "--quiet"])
    return (f"Harness: run window open: objective {objective} handed over to `harness run "
            f"--until {end}` in the background (pid {pid}). Do not work in this session any "
            "more: quit it or /clear. Follow the run with `harness watch`; stop it with "
            "`harness stop`.")


def session_start(p: proj.Project, payload: dict[str, Any]) -> dict[str, Any] | None:
    if os.environ.get(RUN_ENV):
        return None                     # runner sessions get their prompt from the runner
    source = payload.get("source")
    if source == "compact":
        return _context("SessionStart", (
            "Harness: the context was just compacted, so this session is long. Finish or hand "
            f"off the current task, write `{NEXT}` and stop (\"Session length\" in "
            "docs/agents/orchestration.md)."))
    nxt = p.root / NEXT
    if source not in ("startup", "clear") or not nxt.is_file():
        return None
    age = dt.datetime.now() - dt.datetime.fromtimestamp(nxt.stat().st_mtime)
    text = nxt.read_text(encoding="utf-8")
    if len(text) > NEXT_MAX_CHARS:
        text = text[:NEXT_MAX_CHARS] + f"\n[… cut; full text in {NEXT}]"
    when = f"{age.days} day(s) ago" if age.days else f"{age.seconds // 60} min ago"
    return _context("SessionStart", (
        f"Harness: the previous orchestrator session of this project stopped {when} and left "
        f"`{NEXT}`. If the owner says `/objective` without arguments, \"continue\" or "
        "similar, start from its next prompt (still check the graph and git first: it may "
        f"be stale).\n\n{text}"))


HANDLERS = {"post-tool-use": post_tool_use, "stop": stop, "session-start": session_start}


def main(event: str, raw: str) -> str:
    """Run one hook; returns the JSON to print (empty when the hook has nothing to say)."""
    try:
        payload = json.loads(raw or "{}")
        p = proj.load(Path(str(payload.get("cwd") or ".")))
    except (json.JSONDecodeError, SystemExit, ValueError):
        return ""                       # not a Harness project, or no payload: stay silent
    try:
        out = HANDLERS[event](p, payload)
    except Exception:                   # a hook must never break the session
        log = p.root / STATE / "hooks.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {event}\n{traceback.format_exc()}\n")
        return ""
    return json.dumps(out) if out else ""
