"""Notifications: "this corporate action happened, it impacted this, I fixed it like this".

Every notification is stored (dashboard feed / audit) and fanned out to channels:
console, JSON-lines file, and an optional webhook (Slack/Teams compatible {"text": ...}).
A failing channel never breaks processing.
"""
from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .db import now_iso

log = logging.getLogger("corpact.notify")

ICON = {"TEST": "🧪", "NOT_HELD": "📁", "APPROVAL": "📝", "APPROVED": "👍", "REJECTED": "✋", "APPLIED": "✅", "PHASE_APPLIED": "✅", "AMENDED": "✏️", "REVERSED": "↩️", "CANCELLED": "🚫",
        "EXCEPTION": "⚠️", "SOURCE_DOWN": "🔌", "SOURCE_RECOVERED": "🔌", "ANNOUNCED": "📣", "RESUMED": "↩️", "BOOK": "📒", "PENDING": "⏳", "UNPARSED": "❓", "INFO": "ℹ️"}


@dataclass
class Notification:
    kind: str
    severity: str                       # info | warning | critical
    title: str
    event_id: str | None = None
    happened: list[str] = field(default_factory=list)
    impact: list[str] = field(default_factory=list)
    fixed: dict[str, list[str]] = field(default_factory=dict)
    checks: list[dict] = field(default_factory=list)
    action_needed: list[str] = field(default_factory=list)
    at: str = field(default_factory=now_iso)
    id: int | None = None
    summary: str = ""                      # one plain sentence; the headline people read first
    run_id: str | None = None              # links the message to the exact journal rows it describes
    meta: dict = field(default_factory=dict)   # technical context (latency, versions) kept out of the prose

    def text(self, max_lines: int = 8) -> str:
        out = [f"{ICON.get(self.kind, '•')} [{self.kind}] {self.title}"]
        if self.summary:
            out.append(self.summary)
        if self.happened:
            out.append("WHAT HAPPENED")
            out += [f"  {h}" for h in self.happened]
        if self.impact:
            out.append("IMPACT")
            out += [f"  • {i}" for i in self.impact]
        if self.fixed:
            out.append("WHAT I UNDID" if self.kind == "REVERSED" else "WHAT I FIXED")
            for cat, lines in self.fixed.items():
                out.append(f"  {cat}:")
                for ln in lines[:max_lines]:
                    out.append(f"    - {ln}")
                if len(lines) > max_lines:
                    out.append(f"    … {len(lines) - max_lines} more")
        if self.checks:
            ok = sum(1 for c in self.checks if c["passed"])
            out.append(f"VERIFICATION {ok}/{len(self.checks)} checks passed")
            for c in self.checks:
                out.append(f"  {'✓' if c['passed'] else '✗'} {c['name']}" + (f" ({c['detail']})" if c.get("detail") else ""))
        if self.action_needed:
            out.append("ACTION NEEDED")
            out += [f"  → {a}" for a in self.action_needed]
        return "\n".join(out)


class Channel:
    def send(self, n: Notification) -> None:
        raise NotImplementedError


class ConsoleChannel(Channel):
    COLORS = {"info": "\033[36m", "warning": "\033[33m", "critical": "\033[31m"}

    def __init__(self, stream=None, color: bool | None = None):
        self.stream = stream or sys.stdout
        self.color = self.stream.isatty() if color is None else color

    def send(self, n):
        body = n.text()
        if self.color:
            first, _, rest = body.partition("\n")
            body = f"{self.COLORS.get(n.severity, '')}\033[1m{first}\033[0m\n{rest}"
        print("─" * 100 + "\n" + body, file=self.stream)


class JsonlChannel(Channel):
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def send(self, n):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(n), ensure_ascii=False) + "\n")


class WebhookChannel(Channel):
    """POSTs {"text": ...} - works with Slack / Teams / Google Chat incoming webhooks."""

    def __init__(self, url: str, min_severity: str = "info"):
        self.url, self.min = url, min_severity

    def send(self, n):
        order = ["info", "warning", "critical"]
        if order.index(n.severity) < order.index(self.min):
            return
        import httpx
        httpx.post(self.url, json={"text": "```" + n.text() + "```", "notification": asdict(n)}, timeout=5)


class Notifier:
    def __init__(self, conn, channels: list[Channel] | None = None, clock=None):
        self.conn, self.channels, self.clock = conn, channels or [], clock

    def send(self, n: Notification) -> Notification:
        if self.clock and "business_date" not in n.meta:
            n.meta["business_date"] = self.clock()          # the (possibly simulated) date it happened on
        cur = self.conn.execute(
            "INSERT INTO notifications(event_id, kind, severity, title, body, details, at) VALUES(?,?,?,?,?,?,?)",
            (n.event_id, n.kind, n.severity, n.title, n.text(max_lines=10_000), json.dumps(asdict(n)), n.at))
        n.id = cur.lastrowid
        for ch in self.channels:
            try:
                ch.send(n)
            except Exception as exc:                       # noqa: BLE001 - a channel must never break processing
                log.warning("notification channel %s failed: %s", type(ch).__name__, exc)
        return n
