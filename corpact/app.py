"""Wiring + the scripted demo scenario (shared by CLI, API and tests)."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from .db import connect
from .engine import Engine
from .notify import Channel, ConsoleChannel, JsonlChannel, Notifier, WebhookChannel
from .seed import HOLIDAYS, START_CLOCK, business_days, close_day, seed
from .sources import default_sources

import os

ROOT = Path(__file__).resolve().parent.parent
FEEDS = Path(os.environ.get("CORPACT_FEEDS") or (ROOT / "samples" / "feeds"))
if not FEEDS.exists() and (Path.cwd() / "samples" / "feeds").exists():
    FEEDS = Path.cwd() / "samples" / "feeds"
DEMO_END = date(2026, 12, 29)

# Things a human does during the demo week (everything else is automatic).
OPS_ACTIONS = {
    date(2026, 12, 24): [("resolve", "CA-20261223-TCS-DIV",
                          {"source": "VENDOR_A", "note": "Confirmed ₹24 final dividend with TCS investor relations; "
                                                         "VENDOR_B 42 is a digit transposition"})],
}


def build(db_path: str = ":memory:", console: bool = False, jsonl: str | None = None,
          webhook: str | None = None, fresh: bool = True, feeds: Path = FEEDS) -> Engine:
    conn = connect(db_path)
    if fresh or not conn.execute("SELECT 1 FROM securities LIMIT 1").fetchone():
        seed(conn)
    channels: list[Channel] = []
    if console:
        channels.append(ConsoleChannel())
    if jsonl:
        channels.append(JsonlChannel(jsonl))
    if webhook:
        channels.append(WebhookChannel(webhook))
    return Engine(conn, default_sources(feeds), Notifier(conn, channels))


def next_business_day(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5 or d in HOLIDAYS:
        d += timedelta(days=1)
    return d


def step(engine: Engine, d: date, ops: bool = True) -> dict:
    """One simulated business day: sources -> engine -> scripted ops -> market close."""
    out = engine.cycle(d)
    if ops:
        for action, eid, kw in OPS_ACTIONS.get(d, []):
            if action == "resolve":
                engine.resolve(eid, **kw)
                out.setdefault("ops", []).append(f"ops resolved {eid} → {kw['source']}")
    close_day(engine.conn, d)
    return out


def run_demo(engine: Engine, until: date = DEMO_END) -> list[dict]:
    return [step(engine, d) for d in business_days(START_CLOCK, until)]
