"""The set-based SQL fast paths must produce exactly what the per-row Decimal path
produces, on random portfolios that include fractional entitlements, tiny orders,
tax rates and odd prices. Values are compared numerically ("55000.00" == "55000")."""
import random
from datetime import date
from decimal import Decimal

import pytest
from conftest import notice

from corpact.db import connect
from corpact.engine import Engine
from corpact.handlers import base
from corpact.notify import Notifier
from corpact.seed import seed

ISIN = "INE883A01011"


def build(seed_n: int):
    conn = connect(":memory:")
    seed(conn)
    rng = random.Random(seed_n)
    conn.execute("UPDATE prices SET close=? WHERE isin=?", (str(Decimal(rng.randint(500, 900000)) / 20), ISIN))
    for i in range(300):
        conn.execute("INSERT INTO accounts VALUES(?,?,?)", (f"R{i}", "x", rng.choice(["0", "0.1", "0.2", "0.0725"])))
        q = rng.choice([rng.randint(0, 50), rng.randint(1, 10**6), rng.randint(1, 9)])
        conn.execute("INSERT INTO positions VALUES(?,?,?,?)", (f"R{i}", ISIN, str(q), str(Decimal(rng.randint(1, 10**8)) / 100)))
        if rng.random() < 0.4:
            conn.execute("INSERT INTO cash VALUES(?,?,?)", (f"R{i}", "INR", str(Decimal(rng.randint(0, 10**9)) / 100)))
        if rng.random() < 0.3:
            px = Decimal(rng.randint(100, 400000)) / 20
            conn.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)",
                         (f"Q{i}", f"R{i}", ISIN, rng.choice(["BUY", "SELL"]), str(rng.randint(1, 40)), f"{px:.2f}", "OPEN"))
    e = Engine(conn, [], Notifier(conn))
    return e


def state(e):
    out = {}
    for t, cols in {"positions": ("account_id", "isin"), "cash": ("account_id", "currency"),
                    "orders": ("order_id",), "entitlements": ("event_id", "account_id"),
                    "securities": ("isin",), "price_factors": ("isin", "ex_date")}.items():
        for r in e.repo.rows(f"SELECT * FROM {t}"):
            k = (t,) + tuple(r[c] for c in cols)
            v = {}
            for c, x in r.items():
                try:
                    v[c] = Decimal(x).normalize() if x is not None and c not in cols else x
                except Exception:
                    v[c] = x
            out[k] = v
    return out


CASES = [
    ("STOCK_SPLIT", {"ratio_new": "10", "ratio_old": "1"}),
    ("STOCK_SPLIT", {"ratio_new": "3", "ratio_old": "2"}),        # fractions on odd holdings
    ("REVERSE_SPLIT", {"ratio_new": "1", "ratio_old": "7"}),
    ("BONUS_ISSUE", {"ratio_new": "1", "ratio_old": "1"}),
    ("BONUS_ISSUE", {"ratio_new": "2", "ratio_old": "5"}),
    ("CASH_DIVIDEND", {"amount": "17.35", "currency": "INR"}),
    ("CASH_DIVIDEND", {"amount": "0.05", "currency": "INR"}),
]


@pytest.mark.parametrize("ca,terms", CASES)
@pytest.mark.parametrize("seed_n", [1, 2, 3])
def test_fast_path_equals_reference_path(ca, terms, seed_n, monkeypatch):
    results = []
    for fast in (True, False):
        monkeypatch.setattr(base, "FAST_PATH", fast)
        e = build(seed_n)
        e.submit(notice("NSE", 1, "x", ca, ISIN, "2026-12-23", terms, pay="2026-12-23"))
        e.set_clock(date(2026, 12, 23))
        res = e.run()
        assert res and all(r.ok for r in res), [r.error for r in res]
        results.append(state(e))
    assert results[0] == results[1]
