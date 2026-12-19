"""SQLite storage + read helpers. All numbers are stored as canonical decimal text."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone

from .money import D

SCHEMA = """
CREATE TABLE IF NOT EXISTS securities(
    isin TEXT PRIMARY KEY, symbol TEXT NOT NULL, name TEXT, kind TEXT DEFAULT 'EQUITY',
    currency TEXT DEFAULT 'INR', face_value TEXT, shares_outstanding TEXT,
    status TEXT DEFAULT 'ACTIVE', tick_size TEXT DEFAULT '0.05', ref_price TEXT);
CREATE TABLE IF NOT EXISTS symbol_history(
    isin TEXT, symbol TEXT, valid_to TEXT, PRIMARY KEY(isin, symbol));
CREATE TABLE IF NOT EXISTS prices(
    isin TEXT, date TEXT, close TEXT, PRIMARY KEY(isin, date));
CREATE TABLE IF NOT EXISTS price_factors(
    isin TEXT, ex_date TEXT, event_id TEXT, factor TEXT, PRIMARY KEY(isin, ex_date, event_id));
CREATE TABLE IF NOT EXISTS accounts(
    account_id TEXT PRIMARY KEY, name TEXT, tax_rate TEXT DEFAULT '0');
CREATE TABLE IF NOT EXISTS positions(
    account_id TEXT, isin TEXT, quantity TEXT, cost_basis TEXT, PRIMARY KEY(account_id, isin));
CREATE TABLE IF NOT EXISTS cash(
    account_id TEXT, currency TEXT, balance TEXT, PRIMARY KEY(account_id, currency));
CREATE TABLE IF NOT EXISTS orders(
    order_id TEXT PRIMARY KEY, account_id TEXT, isin TEXT, side TEXT, quantity TEXT,
    limit_price TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS entitlements(
    event_id TEXT, account_id TEXT, isin TEXT, eligible_qty TEXT, gross TEXT, tax TEXT,
    net TEXT, currency TEXT, status TEXT, PRIMARY KEY(event_id, account_id));
CREATE TABLE IF NOT EXISTS notices(
    notice_id TEXT PRIMARY KEY, content_hash TEXT UNIQUE, source TEXT, tier INTEGER,
    source_ref TEXT, function TEXT, received_at TEXT, ca_type TEXT, isin TEXT, symbol TEXT,
    ex_date TEXT, record_date TEXT, pay_date TEXT, terms TEXT, raw TEXT, parse_error TEXT,
    event_id TEXT, ingested_at TEXT);
CREATE TABLE IF NOT EXISTS events(
    event_id TEXT PRIMARY KEY, ca_type TEXT, isin TEXT, status TEXT, version INTEGER,
    ex_date TEXT, record_date TEXT, pay_date TEXT, terms TEXT, phases_done TEXT,
    resolution TEXT, flags TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS journal(
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, event_version INTEGER, run_id TEXT,
    phase TEXT, op TEXT, tbl TEXT, key TEXT, field TEXT, before TEXT, after TEXT, row TEXT,
    reason TEXT, reversed_by TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS notifications(
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, kind TEXT, severity TEXT,
    title TEXT, body TEXT, details TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS bse_scrips(scrip_code TEXT PRIMARY KEY, isin TEXT, symbol TEXT, name TEXT, face_value TEXT);
CREATE TABLE IF NOT EXISTS journal_bulk(
    bulk_id TEXT, k1 TEXT, k2 TEXT, existed INTEGER, before TEXT, after TEXT);
CREATE INDEX IF NOT EXISTS ix_jb ON journal_bulk(bulk_id, k1, k2);
CREATE TABLE IF NOT EXISTS phase_runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, phase TEXT, ok INTEGER, n_changes INTEGER,
    plan_ms REAL, verify_ms REAL, commit_ms REAL, total_ms REAL, at TEXT);
CREATE INDEX IF NOT EXISTS ix_pos_isin ON positions(isin);
CREATE INDEX IF NOT EXISTS ix_orders_isin ON orders(isin);
CREATE INDEX IF NOT EXISTS ix_journal_event ON journal(event_id);
CREATE INDEX IF NOT EXISTS ix_notices_event ON notices(event_id);
"""


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
    conn.execute("PRAGMA foreign_keys=ON")
    # Durable on commit with WAL, without an fsync per statement; big page cache; temp in RAM.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-262144")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.executescript(SCHEMA)
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


class Repo:
    """Thin read layer. Writes go through ledger.Recorder so they are journaled."""

    def __init__(self, conn: sqlite3.Connection):
        self.c = conn

    # generic ---------------------------------------------------------------
    def rows(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        r = self.c.execute(sql, args).fetchone()
        return dict(r) if r else None

    # clock / kv --------------------------------------------------------------
    def get_kv(self, k: str, default=None):
        r = self.one("SELECT v FROM kv WHERE k=?", k)
        return r["v"] if r else default

    def set_kv(self, k: str, v: str) -> None:
        self.c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def today(self) -> date:
        return date.fromisoformat(self.get_kv("clock", date.today().isoformat()))

    # reference data ------------------------------------------------------------
    def security(self, isin: str) -> dict | None:
        return self.one("SELECT * FROM securities WHERE isin=?", isin)

    def isin_for_symbol(self, symbol: str) -> str | None:
        """Symbology: current symbol first, then historical symbols (old tickers)."""
        if not symbol:
            return None
        r = self.one("SELECT isin FROM securities WHERE upper(symbol)=upper(?)", symbol)
        if r:
            return r["isin"]
        r = self.one("SELECT isin FROM symbol_history WHERE upper(symbol)=upper(?)", symbol)
        return r["isin"] if r else None

    def account(self, account_id: str) -> dict | None:
        return self.one("SELECT * FROM accounts WHERE account_id=?", account_id)

    # holdings --------------------------------------------------------------------
    def positions(self, isin: str) -> list[dict]:
        rows = self.rows("SELECT * FROM positions WHERE isin=? ORDER BY account_id", isin)
        return [r for r in rows if D(r["quantity"]) != 0]

    def open_orders(self, isin: str) -> list[dict]:
        return self.rows("SELECT * FROM orders WHERE isin=? AND status='OPEN' ORDER BY order_id", isin)

    # market data -------------------------------------------------------------------
    def prev_close(self, isin: str, before: str) -> tuple[str, "D"] | None:
        r = self.one("SELECT date, close FROM prices WHERE isin=? AND date<? ORDER BY date DESC LIMIT 1", isin, before)
        return (r["date"], D(r["close"])) if r else None

    def bars_before(self, isin: str, before: str) -> int:
        return self.one("SELECT count(*) n FROM prices WHERE isin=? AND date<?", isin, before)["n"]

    def price_series(self, isin: str) -> list[dict]:
        """Raw closes plus back-adjusted closes (CRSP-style cumulative factors)."""
        bars = self.rows("SELECT date, close FROM prices WHERE isin=? ORDER BY date", isin)
        factors = self.rows("SELECT ex_date, factor FROM price_factors WHERE isin=?", isin)
        out = []
        for b in bars:
            cum = D(1)
            for f in factors:
                if f["ex_date"] > b["date"]:
                    cum *= D(f["factor"])
            out.append({"date": b["date"], "close": b["close"],
                        "adj_close": str((D(b["close"]) * cum).quantize(D("0.0001"))),
                        "cum_factor": str(cum.quantize(D("0.00000001")))})
        return out
