"""Demo reference data and a tiny end-of-day market simulator.

Tickers/ISINs are used for realism only. ALL prices, holdings and corporate
action events in this repository are synthetic.
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from .db import Repo
from .money import D, fmt, to_tick

SECURITIES = [
    # isin,          symbol,       name,                               fv,  shares_out,     price
    ("INE002A01018", "RELIANCE",   "Reliance Industries Ltd",          10, 13532472634, "1545.40"),
    ("INE009A01021", "INFY",       "Infosys Ltd",                       5,  4152000000, "1612.25"),
    ("INE467B01029", "TCS",        "Tata Consultancy Services Ltd",     1,  3618000000, "3410.80"),
    ("INE883A01011", "MRF",        "MRF Ltd",                          10,     4241143, "141250.00"),
    ("INE154A01025", "ITC",        "ITC Ltd",                           1, 12510000000, "412.35"),
    ("INE758T01015", "ZOMATO",     "Zomato Ltd",                        1,  9650000000, "268.10"),
    ("INE043D01016", "IDFC",       "IDFC Ltd",                         10,  1600000000, "72.40"),
    ("INE092T01019", "IDFCFIRSTB", "IDFC First Bank Ltd",              10,  7320000000, "68.90"),
    ("INE397D01024", "BHARTIARTL", "Bharti Airtel Ltd",                 5,  5980000000, "1985.60"),
    ("INE528G01035", "YESBANK",    "Yes Bank Ltd",                      2, 31350000000, "19.85"),
]

ACCOUNTS = [("ALPHA_FUND", "Alpha Long-Only Fund", "0"),
            ("BETA_PMS", "Beta PMS Strategy", "0"),
            ("CLIENT_RAO", "Retail client (resident, 10% TDS)", "0.10")]

POSITIONS = [
    ("ALPHA_FUND", "RELIANCE", 1000, "1400"), ("ALPHA_FUND", "INFY", 2500, "1450"),
    ("ALPHA_FUND", "MRF", 15, "120000"), ("ALPHA_FUND", "ITC", 10005, "380"),
    ("ALPHA_FUND", "IDFC", 33333, "65"), ("ALPHA_FUND", "BHARTIARTL", 2000, "1500"),
    ("ALPHA_FUND", "TCS", 800, "3200"), ("ALPHA_FUND", "ZOMATO", 5000, "180"),
    ("BETA_PMS", "RELIANCE", 333, "1500"), ("BETA_PMS", "INFY", 777, "1580"),
    ("BETA_PMS", "ITC", 2500, "400"), ("BETA_PMS", "IDFC", 12345, "80"),
    ("BETA_PMS", "IDFCFIRSTB", 10000, "70"), ("BETA_PMS", "YESBANK", 12345, "22"),
    ("BETA_PMS", "BHARTIARTL", 141, "1700"),
    ("CLIENT_RAO", "RELIANCE", 47, "1520"), ("CLIENT_RAO", "INFY", 150, "1500"),
    ("CLIENT_RAO", "MRF", 3, "130000"), ("CLIENT_RAO", "YESBANK", 2507, "18"),
    ("CLIENT_RAO", "TCS", 25, "3500"), ("CLIENT_RAO", "ITC", 999, "405"),
]

ORDERS = [
    ("ORD-1001", "ALPHA_FUND", "RELIANCE", "BUY", 500, "1500.00"),
    ("ORD-1002", "BETA_PMS", "RELIANCE", "SELL", 100, "1650.00"),
    ("ORD-1003", "ALPHA_FUND", "INFY", "BUY", 1000, "1580.00"),
    ("ORD-1004", "CLIENT_RAO", "MRF", "SELL", 3, "145000.00"),
    ("ORD-1005", "BETA_PMS", "IDFC", "BUY", 5000, "70.00"),
    ("ORD-1006", "CLIENT_RAO", "YESBANK", "BUY", 5, "18.00"),
    ("ORD-1007", "BETA_PMS", "YESBANK", "SELL", 2000, "21.00"),
    ("ORD-1008", "ALPHA_FUND", "ITC", "BUY", 2000, "400.00"),
    ("ORD-1009", "ALPHA_FUND", "TCS", "BUY", 200, "3350.00"),
    ("ORD-1010", "BETA_PMS", "BHARTIARTL", "BUY", 100, "1900.00"),
]

HOLIDAYS = {date(2026, 12, 25)}
START_CLOCK = date(2026, 12, 18)


def business_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 and d not in HOLIDAYS:
            out.append(d)
        d += timedelta(days=1)
    return out


def seed(conn, history_from: date = date(2026, 11, 2), clock: date = START_CLOCK) -> None:
    for t in ("securities", "symbol_history", "prices", "price_factors", "accounts", "positions", "cash",
              "orders", "entitlements", "notices", "events", "journal", "notifications", "kv", "phase_runs", "journal_bulk"):
        conn.execute(f"DELETE FROM {t}")
    sym2isin = {}
    for isin, sym, name, fv, so, px in SECURITIES:
        conn.execute("INSERT INTO securities(isin, symbol, name, face_value, shares_outstanding) VALUES(?,?,?,?,?)",
                     (isin, sym, name, str(fv), str(so)))
        sym2isin[sym] = isin
        # random walk backwards from today's level so the last close matches `px`
        rng = random.Random(isin)
        days = business_days(history_from, clock - timedelta(days=1))
        p = D(px)
        closes = []
        for d in reversed(days):
            closes.append((d, p))
            p = p / (D(1) + D(str(round(rng.gauss(0.0004, 0.012), 5))))
        for d, c in closes:
            conn.execute("INSERT INTO prices VALUES(?,?,?)", (isin, d.isoformat(), fmt(to_tick(c, "0.05"))))
    for a in ACCOUNTS:
        conn.execute("INSERT INTO accounts VALUES(?,?,?)", a)
        conn.execute("INSERT INTO cash VALUES(?,?,?)", (a[0], "INR", "2500000"))
    for acct, sym, q, avg in POSITIONS:
        conn.execute("INSERT INTO positions VALUES(?,?,?,?)", (acct, sym2isin[sym], str(q), fmt(D(avg) * q)))
    for oid, acct, sym, side, q, px in ORDERS:
        conn.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)", (oid, acct, sym2isin[sym], side, str(q), px, "OPEN"))
    Repo(conn).set_kv("clock", clock.isoformat())


def close_day(conn, d: date) -> None:
    """Simulate the exchange's closing prints for day d (after corporate actions).
    On an ex-date the stock opens lower by the adjustment factor - which is why
    the history has to be back-adjusted."""
    repo = Repo(conn)
    for s in repo.rows("SELECT * FROM securities WHERE status='ACTIVE'"):
        if repo.one("SELECT 1 FROM prices WHERE isin=? AND date=?", s["isin"], d.isoformat()):
            continue
        last = repo.prev_close(s["isin"], d.isoformat())
        base = last[1] if last else (D(s["ref_price"]) if s["ref_price"] else None)
        if base is None:
            continue
        f = D(1)
        for r in repo.rows("SELECT factor FROM price_factors WHERE isin=? AND ex_date=?", s["isin"], d.isoformat()):
            f *= D(r["factor"])
        rng = random.Random(f"{s['isin']}{d}")
        px = base * f * (D(1) + D(str(round(rng.gauss(0.0003, 0.011), 5))))
        conn.execute("INSERT INTO prices VALUES(?,?,?)",
                     (s["isin"], d.isoformat(), fmt(to_tick(max(px, D("0.05")), s["tick_size"] or "0.05"))))
