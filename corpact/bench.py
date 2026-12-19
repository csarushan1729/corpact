"""Latency benchmark: `python -m corpact bench --holders 1000000`.

Builds a synthetic book (N holders of one stock, N/10 open orders, mixed tax
rates, ~5% odd lots that leave fractional entitlements), then times:
  * a 10:1 split, a 3:2 split (fractions) and a 1:1 bonus  - ex-date phase
  * a cash dividend                                         - ex-date and pay-date phases
  * an amendment after processing                           - reverse + re-apply
  * notice -> applied latency for a small event (push path)
each on a fresh copy of the book, on disk (WAL), with full journaling and verification.
"""
from __future__ import annotations

import os
import random
import shutil
import tempfile
import time
from datetime import date

from .db import connect
from .engine import Engine
from .models import Notice
from .notify import Notifier
from .seed import seed

ISIN = "INE883A01011"


def make_book(path: str, n: int) -> None:
    conn = connect(path)
    seed(conn)
    rng = random.Random(7)
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO accounts VALUES(?,?,?)",
                     ((f"A{i:07d}", "x", rng.choice(("0", "0.1", "0.2"))) for i in range(n)))
    conn.executemany("INSERT INTO positions VALUES(?,?,?,?)",
                     ((f"A{i:07d}", ISIN, str(rng.choice((10, 20, 50, 100, 200, 1000)) if rng.random() > 0.05
                                            else rng.randint(1, 99)), f"{rng.randint(10**5, 10**8) / 100:.2f}")
                      for i in range(n)))
    conn.executemany("INSERT INTO cash VALUES(?,?,?)", ((f"A{i:07d}", "INR", "100000") for i in range(n)))
    conn.executemany("INSERT INTO orders VALUES(?,?,?,?,?,?,?)",
                     ((f"O{i:07d}", f"A{i:07d}", ISIN, rng.choice(("BUY", "SELL")), str(rng.randint(1, 50)),
                       f"{rng.randint(2_600_000, 3_000_000) / 20:.2f}", "OPEN") for i in range(n // 10)))
    conn.execute("COMMIT")
    conn.close()


def _engine(path):
    conn = connect(path)
    e = Engine(conn, [], Notifier(conn))
    e.set_clock(date(2026, 12, 18))
    return e


def _n(ca, terms, ref="b", fn="NEW", received="2026-12-18"):
    return Notice("NSE", 1, ref, fn, received, ca, ISIN, ex_date="2026-12-23", pay_date="2026-12-23",
                  terms=terms, raw=f"{ref}{fn}{terms}")


def run(n: int = 100_000) -> list[dict]:
    tmp = tempfile.mkdtemp(prefix="corpact-bench-")
    base = os.path.join(tmp, "book.db")
    t = time.perf_counter()
    make_book(base, n)
    print(f"book: {n:,} holders, {n // 10:,} open orders built in {time.perf_counter() - t:.1f}s")
    out = []

    def fresh():
        p = os.path.join(tmp, f"w{len(out)}.db")
        shutil.copy(base, p)
        return _engine(p)

    for label, ca, terms in [("split 10:1", "STOCK_SPLIT", {"ratio_new": "10", "ratio_old": "1"}),
                             ("split 3:2 (fractions)", "STOCK_SPLIT", {"ratio_new": "3", "ratio_old": "2"}),
                             ("bonus 1:1", "BONUS_ISSUE", {"ratio_new": "1", "ratio_old": "1"}),
                             ("cash dividend ₹12.50", "CASH_DIVIDEND", {"amount": "12.5", "currency": "INR"})]:
        e = fresh()
        e.submit(_n(ca, terms))
        e.set_clock(date(2026, 12, 23))
        for r in e.run():
            assert r.ok, r.error
            out.append({"case": f"{label} [{r.phase}]", "changes": r.n_changes, **r.timings_ms})
        if ca == "CASH_DIVIDEND":
            t = time.perf_counter()
            e.submit(_n(ca, {"amount": "13", "currency": "INR"}, fn="AMEND", received="2026-12-23T10:00"))
            out.append({"case": "dividend amended after pay: reverse + re-apply", "changes": None,
                        "total": round((time.perf_counter() - t) * 1e3, 2)})
        e.conn.close()

    # notice -> fixed latency for typical events: 50 different stocks, 1,000 holders each,
    # a dividend whose ex- and pay-date are today (both phases run on arrival)
    e = _engine(os.path.join(tmp, "small.db"))
    seed(e.conn)
    e.conn.execute("BEGIN")
    for k in range(50):
        isin = f"INE{k:03d}X01011"
        e.conn.execute("INSERT INTO securities(isin, symbol, name, shares_outstanding) VALUES(?,?,?,?)",
                       (isin, f"S{k}", f"Stock {k}", "1000000"))
        e.conn.execute("INSERT INTO prices VALUES(?,?,?)", (isin, "2026-12-22", "500"))
        e.conn.executemany("INSERT INTO positions VALUES(?,?,?,?)",
                           ((f"ALPHA_FUND" if j == 0 else f"A{j:07d}", isin, "100", "40000") for j in range(1000)))
    e.conn.execute("COMMIT")
    e.set_clock(date(2026, 12, 23))
    lat = []
    for k in range(50):
        t = time.perf_counter()
        e.submit(Notice("CUSTODIAN_MT564", 1, f"s{k}", "NEW", "2026-12-23", "CASH_DIVIDEND", f"INE{k:03d}X01011",
                        ex_date="2026-12-23", pay_date="2026-12-23", terms={"amount": "5", "currency": "INR"},
                        raw=str(k)))
        res = e.run()
        assert len(res) == 2 and all(r.ok for r in res), [r.error for r in res]
        lat.append((time.perf_counter() - t) * 1e3)
    lat.sort()
    out.append({"case": "notice → golden record → EX + PAY applied → notified (1k holders)", "changes": 3001,
                "p50": round(lat[25], 2), "p99": round(lat[49], 2)})
    shutil.rmtree(tmp, ignore_errors=True)
    return out
