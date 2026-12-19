"""Command line.

  corpact demo   [--db FILE] [--webhook URL]      run the scripted week end-to-end
  corpact serve  [--db FILE] [--port 8000]        API + live dashboard
  corpact events [--db FILE]                      list events
  corpact show EVENT_ID [--db FILE]               golden record, sources, journal
  corpact preview EVENT_ID [--db FILE]            dry run of the next phase
  corpact reverse EVENT_ID [--db FILE]            undo an applied event
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .app import build
from .money import D, pretty_money, pretty_qty


def _table(rows: list[dict], cols: list[str]) -> str:
    w = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) if rows else len(c) for c in cols}
    line = "  ".join(c.ljust(w[c]) for c in cols)
    out = [line, "  ".join("─" * w[c] for c in cols)]
    out += ["  ".join(str(r.get(c, "")).ljust(w[c]) for c in cols) for r in rows]
    return "\n".join(out)


def summary(engine) -> str:
    r = engine.repo
    ev = r.rows("SELECT event_id, ca_type, status, version, ex_date, pay_date FROM events ORDER BY ex_date, event_id")
    pos = r.rows("""SELECT p.account_id, s.symbol, p.quantity, p.cost_basis, s.status FROM positions p
                    JOIN securities s USING(isin) ORDER BY p.account_id, s.symbol""")
    for p in pos:
        p["quantity"] = pretty_qty(p["quantity"])
        p["cost_basis"] = pretty_money(p["cost_basis"])
    cash = r.rows("SELECT account_id, currency, balance FROM cash ORDER BY account_id")
    for c in cash:
        c["balance"] = pretty_money(c["balance"])
    for e in ev:
        e["pay_date"] = e["pay_date"] or ""
    orders = r.rows("""SELECT o.order_id, o.account_id, s.symbol, o.side, o.quantity, o.limit_price, o.status
                       FROM orders o JOIN securities s USING(isin) ORDER BY order_id""")
    for o in orders:
        o["limit_price"] = f"{D(o['limit_price']):,.2f}"
        o["quantity"] = pretty_qty(o["quantity"])
    j = r.one("SELECT count(*) n, sum(reversed_by IS NOT NULL) rev FROM journal")
    n = r.rows("SELECT kind, count(*) n FROM notifications GROUP BY kind ORDER BY n DESC")
    return "\n\n".join([
        "EVENTS\n" + _table(ev, ["event_id", "ca_type", "status", "version", "ex_date", "pay_date"]),
        "POSITIONS (end of week)\n" + _table(pos, ["account_id", "symbol", "quantity", "cost_basis", "status"]),
        "CASH\n" + _table(cash, ["account_id", "currency", "balance"]),
        "OPEN / ADJUSTED ORDERS\n" + _table(orders, ["order_id", "account_id", "symbol", "side", "quantity",
                                                     "limit_price", "status"]),
        f"JOURNAL: {j['n']} field-level changes recorded, {j['rev'] or 0} of them later reversed by amendments",
        "NOTIFICATIONS: " + ", ".join(f"{x['kind']}={x['n']}" for x in n),
    ])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="corpact", description="Corporate actions processing engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo")
    d.add_argument("--db", default="corpact_demo.db")
    d.add_argument("--webhook")
    d.add_argument("--jsonl", default="notifications.jsonl")
    s = sub.add_parser("serve")
    s.add_argument("--db", default="corpact.db")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    lc = sub.add_parser("live-check", help="verify the live NSE integration from this machine")
    lc.add_argument("--archive", default="data/recorded")
    s.add_argument("--live", action="store_true", help="real NSE data and real clock instead of the demo week")
    w = sub.add_parser("watch")
    w.add_argument("--db", default="corpact.db")
    w.add_argument("--interval", type=float, default=1.0, help="seconds between source polls")
    b = sub.add_parser("bench")
    b.add_argument("--holders", type=int, default=100_000)
    for name in ("events", "show", "preview", "reverse"):
        p = sub.add_parser(name)
        p.add_argument("--db", default="corpact_demo.db")
        if name != "events":
            p.add_argument("event_id")
    a = ap.parse_args(argv)

    if a.cmd == "demo":
        for f in (a.db, a.jsonl):
            if f and os.path.exists(f):
                os.remove(f)
        eng = build(a.db, console=True, jsonl=a.jsonl, webhook=a.webhook)
        for day in run_demo_iter(eng):
            i = day["ingest"]
            print(f"  ↳ {day['date']}: {i['new']} new notices, {i['duplicate']} duplicates ignored, "
                  f"{i['skipped_non_ca']} non-CA rows skipped, {i['unparsed']} unparsed; "
                  f"{len(day['applied'])} phases applied. {' '.join(day.get('ops', []))}")
        print("\n" + "═" * 100 + "\n" + summary(eng))
        print(f"\nState saved to {a.db}; notifications in {a.jsonl}. Inspect with: corpact show <EVENT_ID>")
        return 0
    if a.cmd == "serve":
        import uvicorn
        from .api import create_app
        uvicorn.run(create_app(a.db if not a.live or a.db != "corpact.db" else "corpact_live.db",
                               mode="live" if a.live else None), host=a.host, port=a.port)
        return 0
    if a.cmd == "live-check":
        from .live_check import run as live_check
        return live_check(a.archive)

    if a.cmd == "watch":
        import time as _t
        eng = build(a.db, console=True, fresh=False)
        print(f"watching {len(eng.sources)} sources every {a.interval}s (clock {eng.today()}); Ctrl-C to stop")
        try:
            while True:
                t0 = _t.perf_counter()
                st = eng.ingest()
                res = eng.run()
                if st["new"] or st["unparsed"] or res:
                    print(f"  ↳ cycle {(_t.perf_counter() - t0) * 1e3:.1f} ms: {st['new']} new notices, "
                          f"{len(res)} phases applied")
                _t.sleep(max(0.0, a.interval - (_t.perf_counter() - t0)))
        except KeyboardInterrupt:
            return 0
    if a.cmd == "bench":
        from .bench import run
        rows = run(a.holders)
        for r in rows:
            r["changes"] = "" if r.get("changes") is None else f"{r['changes']:,}"
            for k in ("plan_apply", "verify", "journal_commit", "total", "p50", "p99"):
                if k in r:
                    r[k] = f"{r[k]:,.1f}"
        print(_table(rows, ["case", "changes", "plan_apply", "verify", "journal_commit", "total", "p50", "p99"]))
        print("(milliseconds; on-disk SQLite in WAL mode, every change journaled and verified)")
        return 0
    eng = build(a.db, fresh=False)
    if a.cmd == "events":
        print(_table(eng.repo.rows("SELECT event_id, ca_type, status, version, ex_date FROM events ORDER BY ex_date"),
                     ["event_id", "ca_type", "status", "version", "ex_date"]))
    elif a.cmd == "show":
        ev = eng.event(a.event_id)
        print(json.dumps({"event": ev.__dict__,
                          "notices": eng.repo.rows("SELECT source, function, received_at, ex_date, terms FROM notices "
                                                   "WHERE event_id=? ORDER BY received_at", a.event_id)},
                         indent=2, default=str))
        print("\nJOURNAL")
        print(_table(eng.repo.rows("SELECT id, phase, op, tbl, key, field, before, after, reversed_by FROM journal "
                                   "WHERE event_id=? ORDER BY id", a.event_id),
                     ["id", "phase", "op", "tbl", "key", "field", "before", "after", "reversed_by"]))
    elif a.cmd == "preview":
        for r in eng.preview(a.event_id):
            print(json.dumps({"phase": r.phase, "ok": r.ok, "error": r.error, "impacts": r.impacts,
                              "checks": r.checks}, indent=2, ensure_ascii=False))
    elif a.cmd == "reverse":
        print("\n".join(eng.reverse(a.event_id)) or "reversed cleanly")
    return 0


def run_demo_iter(eng):
    from .app import DEMO_END, START_CLOCK, business_days, step
    for d in business_days(START_CLOCK, DEMO_END):
        print(f"\n\033[1m▶ {d:%a %d %b %Y}\033[0m")
        yield step(eng, d)


if __name__ == "__main__":
    sys.exit(main())
