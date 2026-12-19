"""REST API + dashboard.

GET  /api/state                     clock, counts
GET  /api/events                    all events (golden records)
GET  /api/events/{id}               event + source notices + journal + notifications
POST /api/events/{id}/preview       dry run of the next phase (nothing written)
POST /api/events/{id}/reverse       undo an applied event (puts it on hold)
POST /api/events/{id}/resolve       ops decision for an exception {source?, terms?, note?}
POST /api/notices                   push a notice (webhook from a vendor / internal system)
POST /api/ingest                    poll all sources now
POST /api/run                       process everything due as of the clock
POST /api/clock/advance             simulate the next business day (ingest, run, market close)
POST /api/demo/reset                reseed demo data
GET  /api/positions /api/orders /api/cash /api/securities /api/notifications
GET  /api/prices/{isin}             raw + back-adjusted closes
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .app import build, next_business_day, step
from .models import CAType, Function, Notice, Tier
from .seed import seed

STATIC = Path(__file__).parent / "static"


class NoticeIn(BaseModel):
    source: str = "API_PUSH"
    tier: int = Field(default=Tier.SECONDARY, ge=1, le=2)
    source_ref: str
    function: Function = Function.NEW
    ca_type: CAType
    isin: str | None = None
    symbol: str | None = None
    ex_date: str
    record_date: str | None = None
    pay_date: str | None = None
    terms: dict = {}


class ResolveIn(BaseModel):
    source: str | None = None
    terms: dict | None = None
    note: str = ""


def create_app(db_path: str = "corpact.db") -> FastAPI:
    engine = build(db_path, fresh=False)
    app = FastAPI(title="corpact — Corporate Actions Engine", version="1.0.0")
    repo = engine.repo

    def event_out(r: dict) -> dict:
        r = dict(r)
        for k in ("terms", "phases_done", "flags", "resolution"):
            r[k] = json.loads(r[k]) if r.get(k) else ([] if k in ("phases_done", "flags") else None)
        sec = repo.security(r["isin"]) or {}
        r["symbol"], r["name"] = sec.get("symbol"), sec.get("name")
        try:
            ev = engine.event(r["event_id"])
            r["headline"] = engine.describe(ev)[1]
        except Exception:                                  # noqa: BLE001
            r["headline"] = r["ca_type"]
        r["sources"] = [x["source"] for x in repo.rows("SELECT DISTINCT source FROM notices WHERE event_id=?",
                                                       r["event_id"])]
        return r

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    def state():
        return {"clock": engine.today().isoformat(),
                "counts": {r["status"]: r["n"] for r in repo.rows("SELECT status, count(*) n FROM events GROUP BY status")},
                "journal_rows": repo.one("SELECT count(*) n FROM journal")["n"],
                "notices": repo.one("SELECT count(*) n FROM notices")["n"]}

    @app.get("/api/events")
    def events():
        return [event_out(r) for r in repo.rows("SELECT * FROM events ORDER BY ex_date, event_id")]

    @app.get("/api/events/{event_id}")
    def event(event_id: str):
        r = repo.one("SELECT * FROM events WHERE event_id=?", event_id)
        if not r:
            raise HTTPException(404, "no such event")
        notices = repo.rows("SELECT notice_id, source, tier, source_ref, function, received_at, ex_date, record_date, "
                            "pay_date, terms, raw FROM notices WHERE event_id=? ORDER BY received_at", event_id)
        for n in notices:
            n["terms"] = json.loads(n["terms"] or "{}")
        journal = repo.rows("SELECT * FROM journal WHERE event_id=? ORDER BY id", event_id)
        notes = repo.rows("SELECT * FROM notifications WHERE event_id=? ORDER BY id", event_id)
        for n in notes:
            n["details"] = json.loads(n["details"])
        return {"event": event_out(r), "notices": notices, "journal": journal, "notifications": notes}

    @app.post("/api/events/{event_id}/preview")
    def preview(event_id: str):
        try:
            return [asdict(r) for r in engine.preview(event_id)]
        except KeyError:
            raise HTTPException(404, "no such event")

    @app.post("/api/events/{event_id}/reverse")
    def reverse(event_id: str, reason: str = Body("manual reversal from dashboard", embed=True)):
        try:
            return {"warnings": engine.reverse(event_id, reason)}
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/events/{event_id}/resolve")
    def resolve(event_id: str, body: ResolveIn):
        tr = engine.resolve(event_id, source=body.source, terms=body.terms, note=body.note)
        return asdict(tr)

    @app.post("/api/notices")
    def push_notice(n: NoticeIn):
        isin = n.isin or repo.isin_for_symbol(n.symbol or "")
        if not isin:
            raise HTTPException(422, "unknown security: give isin or a known symbol")
        notice = Notice(source=n.source, tier=n.tier, source_ref=n.source_ref, function=n.function.value,
                        received_at=engine.today().isoformat(), ca_type=n.ca_type.value, isin=isin, symbol=n.symbol,
                        ex_date=n.ex_date, record_date=n.record_date, pay_date=n.pay_date, terms=n.terms,
                        raw=n.model_dump_json())
        outcome = engine.submit(notice)
        engine.run()
        ev = engine.repo.one("SELECT event_id, status, version FROM events WHERE event_id = "
                             "(SELECT event_id FROM notices WHERE notice_id=?)", notice.notice_id)
        return {"outcome": outcome, "event": ev}

    @app.post("/api/ingest")
    def ingest():
        with engine.lock:
            return engine.ingest()

    @app.post("/api/run")
    def run():
        return [asdict(r) for r in engine.run()]

    @app.post("/api/clock/advance")
    def advance():
        with engine.lock:
            d = next_business_day(engine.today())
            return step(engine, d, ops=False)

    @app.post("/api/clock/today")
    def process_today():
        """Process the current clock day (first day of the demo)."""
        with engine.lock:
            return step(engine, engine.today(), ops=False)

    @app.post("/api/demo/reset")
    def reset():
        with engine.lock:
            seed(engine.conn)
        return state()

    @app.get("/api/metrics")
    def metrics():
        """Processing latency per phase (ms), from every run recorded in phase_runs."""
        rows = repo.rows("SELECT total_ms, n_changes FROM phase_runs WHERE ok=1 ORDER BY total_ms")
        if not rows:
            return {"runs": 0}
        t = [r["total_ms"] for r in rows]
        pick = lambda q: t[min(len(t) - 1, int(q * len(t)))]  # noqa: E731
        return {"runs": len(t), "p50_ms": pick(0.5), "p99_ms": pick(0.99), "max_ms": t[-1],
                "changes": sum(r["n_changes"] for r in rows),
                "recent": repo.rows("SELECT * FROM phase_runs ORDER BY id DESC LIMIT 20")}

    @app.get("/api/positions")
    def positions():
        return repo.rows("""SELECT p.*, s.symbol, s.kind, s.status sec_status FROM positions p JOIN securities s
                            USING(isin) ORDER BY p.account_id, s.symbol""")

    @app.get("/api/orders")
    def orders():
        return repo.rows("SELECT o.*, s.symbol FROM orders o JOIN securities s USING(isin) ORDER BY order_id")

    @app.get("/api/cash")
    def cash():
        return repo.rows("SELECT * FROM cash ORDER BY account_id")

    @app.get("/api/securities")
    def securities():
        return repo.rows("SELECT * FROM securities ORDER BY symbol")

    @app.get("/api/notifications")
    def notifications(limit: int = 200):
        rows = repo.rows("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", limit)
        for r in rows:
            r["details"] = json.loads(r["details"])
        return rows

    @app.get("/api/prices/{isin}")
    def prices(isin: str):
        return {"isin": isin, "factors": repo.rows("SELECT * FROM price_factors WHERE isin=? ORDER BY ex_date", isin),
                "series": repo.price_series(isin)}

    return app
