"""Live narration of unattended sessions: turn Claude Code's stream-json events into short
lines a person can follow (what the orchestrator says, which commands run, which subagents
start and finish, gates, reviews, commits)."""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from harness.usage import Quota, Tokens

WIDTH = 140
# lines of harness output worth surfacing from a tool result
NOTABLE = re.compile(r"(committed|NOT committed|gate passed|GATE FAILED|^FAIL|review \w+ "
                     r"recorded|answered|blocked|in_progress|failure recorded|error\(s\))")


class Style:
    def __init__(self, color: bool) -> None:
        self.color = color

    def __call__(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text


def _short(text: str, width: int = WIDTH) -> str:
    text = " ".join(text.split())
    width = min(width, max(40, shutil.get_terminal_size((WIDTH + 10, 40)).columns - 12))
    return text if len(text) <= width else text[: width - 1] + "…"


CD_PREFIX = re.compile(r"^\s*cd\s+\S+\s*(?:;|&&)\s*")


def _tool_summary(name: str, inp: dict[str, Any], root: str = "") -> str:
    if name == "Bash":
        lines = str(inp.get("command", "")).strip().splitlines()
        command = CD_PREFIX.sub("", lines[0]) if lines else ""
        return "$ " + (command.replace(root + "/", "").replace(root, ".") if root else command)
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        path = str(inp.get("file_path", ""))
        return f"{name.lower()} {path.replace(root + '/', '') if root else path}"
    if name in ("Grep", "Glob"):
        return f"{name.lower()} {inp.get('pattern', '')}"
    if name == "Agent":
        return f"{inp.get('subagent_type', 'agent')}: {inp.get('description', '')}"
    if name in ("WebSearch", "WebFetch"):
        return f"{name} {inp.get('query') or inp.get('url', '')}"
    return name


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return ""


class Narrator:
    """Stateful: remembers which tool call started which subagent, to label its events."""

    def __init__(self, color: bool | None = None, root: str = "") -> None:
        self.style = Style(sys.stdout.isatty() if color is None else color)
        self.root = root.rstrip("/")
        self.agents: dict[str, str] = {}        # tool_use_id -> subagent label
        self.quota_shown: tuple[int, int] | None = None

    def _stamp(self) -> str:
        return self.style(dt.datetime.now().strftime("%H:%M:%S"), "2")

    def lines(self, event: dict[str, Any]) -> list[str]:
        s, kind = self.style, event.get("type")
        parent = event.get("parent_tool_use_id")
        who = self.agents.get(parent, "subagent") if parent else ""
        prefix = f"{self._stamp()} " + (s(f"  [{who}] ", "36") if parent else "")
        out: list[str] = []
        if kind == "system":
            sub = event.get("subtype")
            if sub == "init" and not parent:
                out.append(f"{prefix}{s('session', '1')} {event.get('model', '')} "
                           f"{event.get('session_id', '')[:8]}")
            elif sub == "task_notification":
                label = self.agents.get(str(event.get("tool_use_id")), "background command")
                first = next((ln for ln in str(event.get("summary", "")).splitlines()
                              if ln.strip()), "")
                out.append(f"{prefix}{s('■ ' + label + ' done', '35')}: {_short(first, 100)}")
        elif kind == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    text = block["text"].strip()
                    if parent:
                        out.append(prefix + s(_short(text.splitlines()[0], 110), "2"))
                    else:
                        for ln in [ln for ln in text.splitlines() if ln.strip()][:6]:
                            out.append(prefix + s(_short(ln), "1"))
                elif block.get("type") == "tool_use":
                    name, inp = block.get("name", ""), block.get("input", {})
                    if name == "Agent":
                        label = str(inp.get("subagent_type") or "agent")
                        self.agents[block.get("id", "")] = label
                        out.append(f"{prefix}{s('▶ ' + _tool_summary(name, inp), '35')}")
                    else:
                        out.append(prefix + s(_short(_tool_summary(name, inp, self.root),
                                                     100 if parent else WIDTH), "2"))
        elif kind == "user":
            for block in event.get("message", {}).get("content", []):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                text = _result_text(block.get("content"))
                if block.get("is_error"):
                    first = next((ln for ln in text.splitlines() if ln.strip()), "error")
                    out.append(prefix + s("✗ " + _short(first, 110), "31"))
                elif not parent:
                    for ln in text.splitlines():
                        if NOTABLE.search(ln):
                            color = "31" if re.search(r"FAIL|NOT committed", ln) else "32"
                            out.append(prefix + s("  " + _short(ln, 120), color))
        elif kind == "result":
            cost = event.get("total_cost_usd")
            cost_text = f", ${cost:.2f} eq." if isinstance(cost, int | float) else ""
            tokens = Tokens.from_model_usage(event.get("modelUsage") or {})
            out.append(f"{prefix}{s('session end', '1')}: {event.get('subtype')}, "
                       f"{event.get('num_turns', '?')} turns{cost_text}, {tokens.text()}")
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            quota = Quota.from_event(event)
            shown = None if quota is None else (round((quota.five_hour or 0) * 100),
                                                round((quota.seven_day or 0) * 100))
            if quota and shown != self.quota_shown:
                self.quota_shown = shown
                out.append(prefix + s(quota.text(), "33"))
            if info.get("status") not in (None, "allowed"):
                out.append(prefix + s(f"rate limit: {info.get('status')}", "31"))
        return out


def follow(path: Path, give_up: Callable[[], bool] = lambda: False,
           poll: float = 0.5) -> Iterator[str]:
    """Lines of a transcript as it grows; ends at its `result` event, or when `give_up()`
    says so while no line comes (a killed session never writes its result)."""
    with path.open(encoding="utf-8") as f:
        buffer = ""
        while True:
            chunk = f.readline()
            if not chunk:
                if give_up():
                    return
                time.sleep(poll)
                continue
            buffer += chunk
            if not buffer.endswith("\n"):
                continue
            line, buffer = buffer, ""
            yield line
            if '"type":"result"' in line.replace(" ", ""):
                return


def latest(runs: Path) -> Path | None:
    files = sorted(runs.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def narrate(lines: Iterator[str], narrator: Narrator) -> None:
    for raw in lines:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for ln in narrator.lines(event):
            print(ln, flush=True)


def _replaced(runs: Path, current: Path) -> bool:
    return latest(runs) != current


def watch(runs: Path) -> None:
    """Narrate the latest session, then each new one, until interrupted."""
    narrator = Narrator(root=str(runs.parent.parent))
    current = latest(runs)
    if current is None:
        print(f"waiting for a session in {runs} …", flush=True)
    while True:
        if current is None:
            time.sleep(2)
            current = latest(runs)
            continue
        print(narrator.style(f"── {current.name}", "1"), flush=True)
        narrate(follow(current, give_up=functools.partial(_replaced, runs, current)), narrator)
        while (nxt := latest(runs)) == current:
            time.sleep(2)
        current = nxt
