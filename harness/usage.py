"""Token, cost and subscription-quota accounting of unattended sessions, read from the
stream-json transcripts in `.harness/runs/`.

Claude Code reports the subscription windows in `rate_limit_event` (`five_hour`, `seven_day`
utilization, 0..1) and, at the end of a session, `total_cost_usd` (API-equivalent) and
`modelUsage` (tokens per model, subagents included).
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Quota:
    five_hour: float | None = None
    seven_day: float | None = None
    five_hour_resets: int | None = None

    @classmethod
    def from_event(cls, event: dict[str, Any]) -> Quota | None:
        info = event.get("rate_limit_info") or {}
        windows = info.get("unifiedWindows") or {}
        five, seven = windows.get("five_hour") or {}, windows.get("seven_day") or {}
        if not windows:
            return None
        return cls(five.get("utilization"), seven.get("utilization"), five.get("resetsAt"))

    def text(self) -> str:
        def pct(x: float | None) -> str:
            return "?" if x is None else f"{x * 100:.0f}%"
        resets = ""
        if self.five_hour_resets:
            resets = f" (5h resets {dt.datetime.fromtimestamp(self.five_hour_resets):%H:%M})"
        return f"quota 5h {pct(self.five_hour)} · 7d {pct(self.seven_day)}{resets}"

    def over(self, five_max: float, seven_max: float) -> str | None:
        if self.five_hour is not None and self.five_hour >= five_max:
            return f"5-hour window at {self.five_hour:.0%} (limit {five_max:.0%})"
        if self.seven_day is not None and self.seven_day >= seven_max:
            return f"7-day window at {self.seven_day:.0%} (limit {seven_max:.0%})"
        return None


@dataclass
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @classmethod
    def from_model_usage(cls, model_usage: dict[str, Any]) -> Tokens:
        t = cls()
        for u in model_usage.values():
            t.input += int(u.get("inputTokens", 0))
            t.output += int(u.get("outputTokens", 0))
            t.cache_read += int(u.get("cacheReadInputTokens", 0))
            t.cache_write += int(u.get("cacheCreationInputTokens", 0))
        return t

    def add(self, other: Tokens) -> None:
        self.input += other.input
        self.output += other.output
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write

    def text(self) -> str:
        return (f"{human(self.output)} out, {human(self.input + self.cache_write)} in, "
                f"{human(self.cache_read)} cache read")


def human(n: int) -> str:
    for unit, size in (("M", 1_000_000), ("k", 1_000)):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return str(n)


@dataclass
class SessionUsage:
    transcript: str
    subtype: str = "no_result"
    turns: int = 0
    cost_usd: float = 0.0
    tokens: Tokens = field(default_factory=Tokens)
    quota_start: Quota | None = None
    quota_end: Quota | None = None


def read_session(path: Path) -> SessionUsage:
    usage = SessionUsage(transcript=path.name)
    for line in path.open(encoding="utf-8"):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "rate_limit_event" and (q := Quota.from_event(event)):
            usage.quota_start = usage.quota_start or q
            usage.quota_end = q
        elif kind == "result":
            usage.subtype = str(event.get("subtype"))
            usage.turns = int(event.get("num_turns") or 0)
            usage.cost_usd = float(event.get("total_cost_usd") or 0.0)
            usage.tokens = Tokens.from_model_usage(event.get("modelUsage") or {})
    return usage


def report(runs: Path) -> str:
    sessions = [read_session(p) for p in sorted(runs.glob("*.jsonl"))]
    if not sessions:
        return "no session yet"
    total, cost, turns = Tokens(), 0.0, 0
    lines = [f"{'session':<28} {'end':<10} {'turns':>5} {'$ eq.':>7}  {'5h used':>9}  tokens"]
    for s in sessions:
        total.add(s.tokens)
        cost += s.cost_usd
        turns += s.turns
        delta = ""
        if s.quota_start and s.quota_end and s.quota_end.five_hour is not None \
                and s.quota_start.five_hour is not None:
            delta = f"+{(s.quota_end.five_hour - s.quota_start.five_hour) * 100:.0f} pts"
        lines.append(f"{s.transcript[:-6]:<28} {s.subtype[:10]:<10} {s.turns:>5} "
                     f"{s.cost_usd:>7.2f}  {delta:>9}  {s.tokens.text()}")
    lines.append(f"{'total':<28} {'':<10} {turns:>5} {cost:>7.2f}  {'':>9}  {total.text()}")
    last = next((s.quota_end for s in reversed(sessions) if s.quota_end), None)
    if last:
        lines.append(f"last seen: {last.text()}")
    return "\n".join(lines)


QUOTA_MAX_AGE_S = 30 * 60


def _quota_file() -> Path:
    from harness import registry
    return registry.home() / "quota.json"


def save_quota(q: Quota) -> None:
    """Last quota seen by any run on this machine: shared by every project's runner."""
    path = _quota_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"time": dt.datetime.now().timestamp(), "five_hour": q.five_hour,
                                "seven_day": q.seven_day, "resets": q.five_hour_resets}),
                    encoding="utf-8")


def load_quota() -> Quota | None:
    """The last quota seen, if recent and its 5-hour window has not reset since."""
    path = _quota_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = dt.datetime.now().timestamp()
    if now - float(data.get("time", 0)) > QUOTA_MAX_AGE_S:
        return None
    if data.get("resets") and now >= float(data["resets"]):
        return None
    return Quota(data.get("five_hour"), data.get("seven_day"), data.get("resets"))
