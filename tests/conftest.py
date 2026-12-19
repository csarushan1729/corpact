import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from corpact.db import connect  # noqa: E402
from corpact.engine import Engine  # noqa: E402
from corpact.models import Notice  # noqa: E402
from corpact.notify import Notifier  # noqa: E402
from corpact.seed import seed  # noqa: E402
from datetime import date  # noqa: E402


@pytest.fixture
def eng():
    conn = connect(":memory:")
    seed(conn)
    e = Engine(conn, sources=[], notifier=Notifier(conn))
    e.set_clock(date(2026, 12, 18))
    return e


def notice(source="NSE", tier=1, ref="r1", ca_type="STOCK_SPLIT", isin="INE883A01011", ex="2026-12-23",
           terms=None, function="NEW", pay=None, received="2026-12-18", record=None) -> Notice:
    return Notice(source=source, tier=tier, source_ref=ref, function=function, received_at=received,
                  ca_type=ca_type, isin=isin, ex_date=ex, record_date=record, pay_date=pay,
                  terms=terms or {}, raw=f"{source}|{ref}|{function}|{terms}|{ex}|{pay}")


def q(eng, sql, *a):
    return eng.repo.rows(sql, *a)


def pos(eng, acct, isin):
    r = eng.repo.one("SELECT quantity, cost_basis FROM positions WHERE account_id=? AND isin=?", acct, isin)
    return r


def snapshot(eng):
    tabs = ["securities", "positions", "cash", "orders", "price_factors", "entitlements", "symbol_history"]
    return {t: sorted(tuple(sorted(r.items())) for r in eng.repo.rows(f"SELECT * FROM {t}")) for t in tabs}
