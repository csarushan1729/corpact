"""Live mode: real NSE data, real clock.

    bootstrap()   1. security master    <- NSE EQUITY_L.csv        (real ISINs, symbols, face values)
                  2. closing prices     <- NSE bhavcopy, ~20 sessions (reference prices for factors)
                  3. demo book          <- holdings in the stocks that really have corporate actions
                                           announced in the window (so real events hit real positions)
                  4. first poll
    poll()        corporate actions API -> golden record -> apply whatever is due today (IST)
    start()       background thread: poll every N minutes; refresh prices once after 18:30 IST

Holdings are the only synthetic part in live mode (nobody's real book is public).
Pay dates are not in NSE's feed, so cash is credited at the ex-date phase unless another
source (custodian MT564) supplies a pay date.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from .db import Repo
from .http import HttpClient, SourceUnavailable
from .money import D, fmt, money
from .sources.nse_live import NseCorporateActionsApi, sync_prices, sync_security_master

log = logging.getLogger("corpact.live")
IST = timezone(timedelta(hours=5, minutes=30))

DEMO_ACCOUNTS = [("ALPHA_FUND", "Alpha Long-Only Fund", "0", 1000),
                 ("BETA_PMS", "Beta PMS Strategy", "0", 333),
                 ("CLIENT_RAO", "Retail client (resident, 10% TDS)", "0.10", 47)]


def today_ist() -> date:
    """Real date in India; CORPACT_AS_OF=YYYY-MM-DD pins it (use with replayed recordings)."""
    import os
    pinned = os.environ.get("CORPACT_AS_OF")
    return date.fromisoformat(pinned) if pinned else datetime.now(IST).date()


class LiveRunner:
    def __init__(self, engine, client: HttpClient | None = None, interval_s: int = 300, max_book: int = 80):
        self.engine = engine
        self.client = client or HttpClient()
        self.source = NseCorporateActionsApi(self.client)
        engine.sources = [self.source]
        self.interval, self.max_book = interval_s, max_book
        self.thread: threading.Thread | None = None
        self.stop_flag = threading.Event()
        self.status: dict = {"bootstrapped": False}

    @property
    def repo(self) -> Repo:
        return self.engine.repo

    # ------------------------------------------------------------------ steps
    def bootstrap(self, as_of: date | None = None) -> dict:
        as_of = as_of or today_ist()
        report: dict = {"as_of": as_of.isoformat()}
        with self.engine.lock:
            self.engine.set_clock(as_of)
            for step, fn in (("security_master", lambda: sync_security_master(self.client, self.engine.conn)),
                             ("prices", lambda: sync_prices(self.client, self.engine.conn, as_of))):
                t0 = time.perf_counter()
                try:
                    report[step] = {**fn(), "ms": round((time.perf_counter() - t0) * 1e3)}
                except SourceUnavailable as exc:
                    report[step] = {"error": str(exc)}
            try:
                report["book"] = self.build_demo_book(as_of)
            except SourceUnavailable as exc:
                report["book"] = {"error": str(exc)}
            report["poll"] = self.poll(as_of)
        self.status = {"bootstrapped": True, **report}
        return report

    def build_demo_book(self, as_of: date) -> dict:
        """Hold every stock that has an action in the window (and a price), so the live
        feed visibly changes positions. Quantities are odd on purpose (fractions)."""
        rows = self.source.fetch_raw(as_of)
        isins = []
        for r in rows:
            isin = r.get("isin") or self.repo.isin_for_symbol(r.get("symbol", ""))
            if isin and isin not in isins and self.repo.security(isin):
                isins.append(isin)
        conn = self.engine.conn
        conn.execute("BEGIN")
        n = 0
        try:
            for acct, name, tax, _ in DEMO_ACCOUNTS:
                conn.execute("INSERT OR IGNORE INTO accounts VALUES(?,?,?)", (acct, name, tax))
                conn.execute("INSERT OR IGNORE INTO cash VALUES(?, 'INR', '2500000')", (acct,))
            for isin in isins[: self.max_book]:
                last = self.repo.prev_close(isin, (as_of + timedelta(days=1)).isoformat())
                if not last:
                    continue
                for acct, _, _, q in DEMO_ACCOUNTS:
                    cost = money(last[1] * D("0.9") * q)
                    conn.execute("INSERT OR IGNORE INTO positions VALUES(?,?,?,?)", (acct, isin, str(q), fmt(cost)))
                conn.execute("INSERT OR IGNORE INTO orders VALUES(?,?,?,?,?,?,?)",
                             (f"LV-{isin[-7:]}", "ALPHA_FUND", isin, "BUY", "100",
                              fmt(money(last[1] * D("0.95"))), "OPEN"))
                n += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"announcements_in_window": len(rows), "stocks_in_book": n}

    def poll(self, as_of: date | None = None) -> dict:
        as_of = as_of or today_ist()
        with self.engine.lock:
            self.engine.set_clock(as_of)
            t0 = time.perf_counter()
            stats = self.engine.ingest(as_of)
            res = self.engine.run(as_of)
            out = {"at": datetime.now(IST).isoformat(timespec="seconds"), "ingest": stats,
                   "phases_applied": sum(r.ok for r in res), "failed": sum(not r.ok for r in res),
                   "ms": round((time.perf_counter() - t0) * 1e3, 1),
                   "nse_rows": self.source.last_count}
        self.status["last_poll"] = out
        return out

    # ------------------------------------------------------------------ scheduler
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="corpact-live", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_flag.set()

    def _loop(self) -> None:
        if not self.status.get("bootstrapped"):
            try:
                self.bootstrap()
            except Exception:                                   # noqa: BLE001 - keep the scheduler alive
                log.exception("live bootstrap failed")
        prices_done_for = None
        while True:
            self.status["next_poll"] = (datetime.now(IST) + timedelta(seconds=self.interval)).isoformat(timespec="seconds")
            if self.stop_flag.wait(self.interval):
                break
            now = datetime.now(IST)
            try:
                self.poll(today_ist())
                if now.hour * 60 + now.minute >= 18 * 60 + 30 and prices_done_for != now.date():
                    sync_prices(self.client, self.engine.conn, now.date(), trading_days=2)
                    prices_done_for = now.date()
            except Exception:                                   # noqa: BLE001
                log.exception("live poll failed")
