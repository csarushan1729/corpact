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

import asyncio
import hmac
from contextlib import asynccontextmanager
import json
import os
from dataclasses import asdict
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from .app import build, build_live, next_business_day, step
from .describe import SOURCE_NAMES, Describer
from .models import CAType, Function, Notice, Tier
from .book import TEMPLATE, parse_book
from .seed import START_CLOCK, seed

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


class WebhookIn(BaseModel):
    url: str
    min_severity: str = "info"
    kinds: list[str] | None = None
    secret: str | None = None
    format: str = "json"          # "slack" -> {"text": ...} for Slack / Teams / Google Chat


class NoteIn(BaseModel):
    note: str = ""


class BookIn(BaseModel):
    csv: str = Field(..., max_length=2_000_000)
    label: str = Field("your holdings", max_length=80)


class ResolveIn(BaseModel):
    source: str | None = None
    terms: dict | None = None
    note: str = ""


def create_app(db_path: str = "corpact.db", mode: str | None = None, live_client=None,
                start_background: bool = True) -> FastAPI:
    """mode: 'demo' (scripted week, synthetic feeds) or 'live' (real NSE APIs, real clock).
    CORPACT_API_KEY, if set, is required as X-API-Key on every state-changing endpoint."""
    mode = (mode or os.environ.get("CORPACT_MODE", "demo")).lower()
    runner = None
    if mode == "live":
        engine, runner = build_live(db_path, client=live_client,
                                    interval_s=int(os.environ.get("CORPACT_POLL_SECONDS", "300")))
    else:
        engine = build(db_path, fresh=False)
    @asynccontextmanager
    async def lifespan(_app):
        if start_background:
            engine.webhooks.start()
            if runner:
                runner.start()          # bootstraps from NSE in the background, then polls
        yield
        if runner:
            runner.stop()

    app = FastAPI(title="corpact — Corporate Actions Engine", version="2.0.0", lifespan=lifespan)
    repo = engine.repo
    api_key = os.environ.get("CORPACT_API_KEY")

    def require_key(x_api_key: str | None = Header(default=None)):
        if api_key and not (x_api_key and hmac.compare_digest(x_api_key, api_key)):
            raise HTTPException(401, "missing or invalid X-API-Key")

    write = [Depends(require_key)]

    app.state.engine, app.state.runner = engine, runner

    def event_out(r: dict) -> dict:
        r = dict(r)
        for k in ("terms", "phases_done", "flags", "resolution"):
            r[k] = json.loads(r[k]) if r.get(k) else ([] if k in ("phases_done", "flags") else None)
        try:
            ev = engine.event(r["event_id"])
            r["name"], r["symbol"] = engine.display(ev)
            r["in_master"] = bool(repo.security(r["isin"]))
            r["headline"] = engine.describe(ev)[1]
            r["approval_reasons"] = engine.approval_reasons(ev) if r["status"] in ("AWAITING_APPROVAL", "CONFIRMED", "ON_HOLD") else []
            r["approved"] = (ev.resolution or {}).get("approved")
            div = ev.ca_type == "CASH_DIVIDEND"
            r["expected_pay_date"], r["pay_estimated"] = (ev.expected_pay_date, ev.pay_estimated) if div else (ev.pay_date, False)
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
        return {"mode": mode, "clock": engine.today().isoformat(), "api_key_required": bool(api_key),
                "source_names": SOURCE_NAMES,
                "watcher": ({"interval_s": runner.interval, "last_poll": (runner.status.get("last_poll") or {}).get("at"),
                             "next_poll": runner.status.get("next_poll"), "running": bool(runner.thread and runner.thread.is_alive())}
                            if runner else None),
                "inbox": {r["status"]: r["n"] for r in repo.rows("SELECT status, count(*) n FROM events WHERE status IN "
                          "('AWAITING_APPROVAL','EXCEPTION') GROUP BY status")},
                "counts": {r["status"]: r["n"] for r in repo.rows("SELECT status, count(*) n FROM events GROUP BY status")},
                "book_opened": repo.get_kv("book_opened"), "book": json.loads(repo.get_kv("book") or "null"),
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

    @app.get("/api/events/{event_id}/changes")
    def event_changes(event_id: str):
        """What this event changed and still stands (undone changes excluded), as before → after rows."""
        rows = repo.rows("SELECT * FROM journal WHERE event_id=? AND reversed_by IS NULL ORDER BY id", event_id)
        return Describer(repo).rows(rows)

    @app.get("/api/notifications/{nid}/changes")
    def notification_changes(nid: int):
        """The exact rows a message is about: what a run applied, or what an undo restored."""
        n = repo.one("SELECT details FROM notifications WHERE id=?", nid)
        if not n:
            raise HTTPException(404, "no such message")
        det = json.loads(n["details"])
        run = det.get("run_id")
        if not run:
            return {"groups": [], "total": 0}
        if det["kind"] == "REVERSED":
            rows = repo.rows("SELECT * FROM journal WHERE reversed_by=? ORDER BY id", run)
            return Describer(repo).rows(rows, restored=True)
        return Describer(repo).rows(repo.rows("SELECT * FROM journal WHERE run_id=? ORDER BY id", run))

    @app.post("/api/events/{event_id}/preview")
    def preview(event_id: str):
        try:
            return [asdict(r) for r in engine.preview(event_id)]
        except KeyError:
            raise HTTPException(404, "no such event")

    @app.post("/api/events/{event_id}/reverse", dependencies=write)
    def reverse(event_id: str, reason: str = Body("manual reversal from dashboard", embed=True)):
        try:
            return {"warnings": engine.reverse(event_id, reason)}
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/events/{event_id}/approve", dependencies=write)
    def approve(event_id: str, body: NoteIn):
        try:
            return {"status": engine.approve(event_id, body.note)}
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except KeyError:
            raise HTTPException(404, "no such event")

    @app.post("/api/events/{event_id}/reject", dependencies=write)
    def reject(event_id: str, body: NoteIn):
        try:
            return {"status": engine.reject(event_id, body.note)}
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except KeyError:
            raise HTTPException(404, "no such event")

    @app.get("/api/policy")
    def get_policy():
        return engine.policy() or {"enabled": False}

    @app.put("/api/policy", dependencies=write)
    def put_policy(changes: dict = Body(...)):
        try:
            return engine.set_policy(changes)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/events/{event_id}/retry", dependencies=write)
    def retry(event_id: str):
        try:
            return {"status": engine.retry(event_id)}
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except KeyError:
            raise HTTPException(404, "no such event")

    @app.post("/api/events/{event_id}/reapply", dependencies=write)
    def reapply(event_id: str, note: str = Body("re-applied from dashboard", embed=True)):
        try:
            tr = engine.reapply(event_id, note)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except KeyError:
            raise HTTPException(404, "no such event")
        return {"status": engine.event(event_id).status, "transition": asdict(tr)}

    @app.post("/api/events/{event_id}/resolve", dependencies=write)
    def resolve(event_id: str, body: ResolveIn):
        tr = engine.resolve(event_id, source=body.source, terms=body.terms, note=body.note)
        return asdict(tr)

    @app.post("/api/notices", dependencies=write)
    def push_notice(n: NoticeIn, idempotency_key: str | None = Header(default=None)):
        if idempotency_key:
            prior = repo.get_kv(f"idem:{idempotency_key}")
            if prior:
                return json.loads(prior) | {"idempotent_replay": True}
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
        result = {"outcome": outcome, "event": ev}
        if idempotency_key:
            repo.set_kv(f"idem:{idempotency_key}", json.dumps(result))
        return result

    @app.post("/api/ingest", dependencies=write)
    def ingest():
        with engine.lock:
            return engine.ingest()

    @app.post("/api/run", dependencies=write)
    def run():
        return [asdict(r) for r in engine.run()]

    @app.post("/api/clock/advance", dependencies=write)
    def advance():
        if mode != "demo":
            raise HTTPException(409, "clock is real in live mode; use POST /api/live/poll")
        with engine.lock:
            d = next_business_day(engine.today())
            return step(engine, d, ops=False)

    @app.post("/api/clock/today", dependencies=write)
    def process_today():
        """Process the current clock day (first day of the demo)."""
        if mode != "demo":
            raise HTTPException(409, "use POST /api/live/poll in live mode")
        with engine.lock:
            return step(engine, engine.today(), ops=False)

    @app.post("/api/demo/reset", dependencies=write)
    def reset():
        if mode != "demo":
            raise HTTPException(409, "reset is only available in demo mode")
        with engine.lock:
            pol = engine.policy()
            seed(engine.conn)
            engine.repo.set_kv("policy", json.dumps(pol)) if pol else engine.set_policy({})
        return state()

    # ---------------------------------------------------------------- your own holdings
    def book_date() -> str:
        """The date the book is held from. Live: the start of the watch window, so actions that went
        ex in the window really were owed to it. Sample week: its first day."""
        return repo.get_kv("book_opened") or START_CLOCK.isoformat()

    def unknown_hint() -> str:
        if mode != "demo":
            return ""
        syms = [r["symbol"] for r in repo.rows("SELECT symbol FROM securities WHERE kind='EQUITY' ORDER BY symbol")]
        return "The sample week only has " + ", ".join(syms) + "; live mode knows every NSE-listed company."

    @app.get("/api/book")
    def book_info():
        cur = json.loads(repo.get_kv("book") or "null")
        return {"current": cur or {"label": "the sample book", "as_of": book_date()}, "as_of": book_date(),
                "accounts": [r["account_id"] for r in repo.rows("SELECT account_id FROM accounts ORDER BY account_id")]}

    @app.get("/api/book/template", response_class=PlainTextResponse)
    def book_template():
        return PlainTextResponse(TEMPLATE, headers={"Content-Disposition": 'attachment; filename="holdings_template.csv"'})

    @app.post("/api/book/sample", dependencies=write)
    def book_sample():
        """Live: go back to the sample book (three accounts holding every stock with an action)."""
        if mode != "live" or runner is None:
            raise HTTPException(409, "in the sample week, use Reset demo to get the sample book back")
        from .live import today_ist
        b = parse_book(runner.sample_csv(today_ist()), repo)
        if b.errors:
            raise HTTPException(500, {"errors": b.errors[:20]})
        return engine.load_book(b, book_date(), label="the sample book")

    @app.post("/api/book/check")
    def book_check(body: BookIn):
        """Validate without changing anything."""
        b = parse_book(body.csv, repo, unknown_hint())
        return {"ok": not b.errors, "errors": b.errors[:200], "error_count": len(b.errors),
                "holdings": len(b.holdings), "accounts": b.accounts}

    @app.post("/api/book", dependencies=write)
    def book_load(body: BookIn):
        """Replace the book with the uploaded holdings and recalculate every corporate action.
        All-or-nothing: any invalid row and nothing changes (422 with every problem listed)."""
        b = parse_book(body.csv, repo, unknown_hint())
        if b.errors:
            raise HTTPException(422, {"errors": b.errors[:200], "error_count": len(b.errors)})
        return engine.load_book(b, book_date(), label=body.label.strip() or "your holdings")

    # ---------------------------------------------------------------- live sources
    @app.get("/api/sources/health")
    def sources_health():
        """Per-source state (UP/DOWN, last poll, consecutive failures) and per-host HTTP
        metrics (requests, retries, p50/p99 latency, circuit-breaker state)."""
        out = {"sources": engine.source_states()}
        if runner:
            out["http"] = runner.client.health()
            out["http_mode"] = runner.client.mode
            out["live"] = runner.status
        return out

    @app.post("/api/live/poll", dependencies=write)
    def live_poll():
        if not runner:
            raise HTTPException(409, "not in live mode (set CORPACT_MODE=live)")
        if not runner.status.get("bootstrapped"):
            return {"bootstrap": runner.bootstrap()}
        return runner.poll()

    @app.post("/api/live/bootstrap", dependencies=write)
    def live_bootstrap():
        if not runner:
            raise HTTPException(409, "not in live mode (set CORPACT_MODE=live)")
        return runner.bootstrap()

    # ---------------------------------------------------------------- webhooks
    @app.post("/api/webhooks", dependencies=write, status_code=201)
    def add_webhook(w: WebhookIn):
        """Subscribe a URL. The response contains the signing secret: shown once."""
        try:
            return engine.webhooks.subscribe(w.url, w.min_severity, w.kinds, w.secret, w.format)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.get("/api/webhooks")
    def list_webhooks():
        return engine.webhooks.list()

    @app.delete("/api/webhooks/{wid}", dependencies=write)
    def delete_webhook(wid: str):
        if not engine.webhooks.delete(wid):
            raise HTTPException(404, "no such webhook")
        return {"deleted": wid}

    @app.post("/api/webhooks/{wid}/test", dependencies=write)
    def test_webhook(wid: str):
        try:
            return {"status": engine.webhooks.send_test(wid)}
        except KeyError:
            raise HTTPException(404, "no such webhook")

    @app.get("/api/webhooks/{wid}/deliveries")
    def webhook_deliveries(wid: str, limit: int = 50):
        return engine.webhooks.deliveries(wid, limit)

    # ---------------------------------------------------------------- live stream
    @app.get("/api/stream")
    async def stream(request: Request, since: int | None = None):
        """Server-Sent Events: every new notification is pushed as it is written
        (`event: notification`), with a heartbeat every 15 s. Resume with ?since=<id>
        or the Last-Event-ID header."""
        last = since if since is not None else int(request.headers.get("last-event-id") or
                                                   (repo.one("SELECT max(id) m FROM notifications")["m"] or 0))

        def fetch(after):
            with engine.lock:          # shared SQLite connection: serialise with the engine
                return repo.rows("SELECT id, event_id, kind, severity, title, at FROM notifications WHERE id > ? "
                                 "ORDER BY id LIMIT 100", after)

        async def gen():
            nonlocal last
            beat = 0.0
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                rows = await asyncio.to_thread(fetch, last)
                for r in rows:
                    last = r["id"]
                    yield f"id: {r['id']}\nevent: notification\ndata: {json.dumps(r, ensure_ascii=False)}\n\n"
                beat += 0.5
                if beat >= 15:
                    beat = 0.0
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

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
        """Newest first. Each carries its event's *current* state, so the UI can offer the
        right action (undo an applied event, re-apply a held one, resolve an exception)."""
        rows = repo.rows("""SELECT n.*, e.status AS event_status, e.phases_done AS event_phases
                            FROM notifications n LEFT JOIN events e USING(event_id)
                            WHERE n.id > ? ORDER BY n.id DESC LIMIT ?""", int(repo.get_kv("feed_from") or 0), limit)
        for r in rows:
            r["details"] = json.loads(r["details"])
            r["event_applied"] = bool(r.pop("event_phases") not in (None, "[]"))
        return rows

    @app.get("/api/messaging")
    def messaging():
        """Where messages go, and how they've been doing."""
        kinds = repo.rows("SELECT kind, count(*) n FROM notifications GROUP BY kind ORDER BY n DESC")
        hooks = engine.webhooks.list()
        for h in hooks:
            h["stats"] = repo.one("""SELECT count(*) total, sum(status='DELIVERED') delivered,
                                     sum(status IN ('PENDING','RETRYING')) pending, sum(status='DEAD') dead
                                     FROM webhook_deliveries WHERE webhook_id=?""", h["id"])
        return {"channels": [
                    {"name": "Dashboard feed", "how": "stored + pushed live over Server-Sent Events (GET /api/stream)",
                     "status": "on"},
                    {"name": "Webhooks", "how": "signed HTTP POST per message; Slack/Teams format available",
                     "status": f"{sum(1 for h in hooks if h['active'])} active"},
                    {"name": "Console / JSONL file", "how": "CLI runs (corpact demo / watch)", "status": "CLI only"}],
                "counts": kinds, "webhooks": hooks}

    @app.get("/api/prices/{isin}")
    def prices(isin: str):
        return {"isin": isin, "factors": repo.rows("SELECT * FROM price_factors WHERE isin=? ORDER BY ex_date", isin),
                "series": repo.price_series(isin)}

    return app
