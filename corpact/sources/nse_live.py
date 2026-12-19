"""Live NSE integration: corporate actions API, securities master, daily bhavcopy.

Endpoints (public, unauthenticated, but browser-gated: they need a session cookie
obtained by loading an nseindia.com page first, and they rate-limit and block many
cloud IP ranges):

  corporate actions  https://www.nseindia.com/api/corporates-corporateActions
                       ?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY
                     -> JSON list: symbol, comp, series, subject, faceVal, exDate,
                        recDate, isin, ...
  securities master  https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv
                     -> SYMBOL, NAME OF COMPANY, SERIES, ..., ISIN NUMBER, FACE VALUE
  closing prices     https://nsearchives.nseindia.com/content/cm/
                       BhavCopy_NSE_CM_0_0_0_<YYYYMMDD>_F_0000.csv.zip
                     -> UDiFF bhavcopy: TradDt, ISIN, TckrSymb, SctySrs, ClsPric, ...

Field names are looked up case-insensitively with alternatives, so a renamed column
degrades to "field missing" (an UNPARSED notice / skipped row) instead of a crash.
"""
from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from datetime import date, datetime, timedelta

from ..http import HttpClient, NotFound, SourceUnavailable
from ..models import Function, Notice, Tier
from ..money import D, fmt
from .base import FetchResult, Source, SymbolResolver
from .nse_csv import NON_CA, VOLUNTARY, combine_same_day_dividends, dividend_parts, parse_purpose

NSE = "https://www.nseindia.com"
CA_URL = f"{NSE}/api/corporates-corporateActions"
CA_PAGE = f"{NSE}/companies-listing/corporate-filings-actions"
MASTER_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
BHAV_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d}_F_0000.csv.zip"
EQUITY_SERIES = {"EQ", "BE", "BZ", "SM", "ST"}


def nse_warmup(client) -> None:
    """NSE's API answers 401/403 without the cookies its pages set. Load the homepage
    and the corporate-actions page like a browser would."""
    client.get(NSE + "/", headers={"Accept": "text/html"})
    client.get(CA_PAGE, headers={"Accept": "text/html"})


def install(client: HttpClient) -> HttpClient:
    client.register_warmup("www.nseindia.com", nse_warmup)
    return client


def _f(row: dict, *names: str):
    """Case/space-insensitive field lookup with fallbacks."""
    low = {k.strip().lower().replace(" ", "").replace("_", ""): v for k, v in row.items() if isinstance(k, str)}
    for n in names:
        v = low.get(n.lower().replace(" ", "").replace("_", ""))
        if v not in (None, "", "-"):
            return v.strip() if isinstance(v, str) else v
    return None


def _date(s) -> str | None:
    if not s or s == "-":
        return None
    for f in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(str(s).strip(), f).date().isoformat()
        except ValueError:
            pass
    return None


class NseCorporateActionsApi(Source):
    """Polls NSE's live corporate-actions feed for a window around today."""
    tier = Tier.PRIMARY

    def __init__(self, client: HttpClient, lookback_days: int = 10, lookahead_days: int = 60, name: str = "NSE_API"):
        self.client, self.name = install(client), name
        self.lookback, self.lookahead = lookback_days, lookahead_days
        self.last_count = 0
        self.last_error: str | None = None

    def fetch_raw(self, as_of: date) -> list[dict]:
        params = {"index": "equities",
                  "from_date": (as_of - timedelta(days=self.lookback)).strftime("%d-%m-%Y"),
                  "to_date": (as_of + timedelta(days=self.lookahead)).strftime("%d-%m-%Y")}
        data = self.client.get_json(CA_URL, params)
        if isinstance(data, dict):                         # defensive: some NSE endpoints wrap in {"data": [...]}
            data = data.get("data") or data.get("rows") or []
        if not isinstance(data, list):
            raise SourceUnavailable(f"NSE corporate actions: unexpected payload type {type(data).__name__}")
        return data

    def fetch(self, as_of: date, resolve: SymbolResolver) -> FetchResult:
        out = FetchResult()
        try:
            rows = self.fetch_raw(as_of)
            self.last_error = None
        except SourceUnavailable as exc:
            self.last_error = str(exc)
            out.errors = [str(exc)]
            return out
        self.last_count = len(rows)
        items = []
        for row in rows:
            sym = _f(row, "symbol") or ""
            subject = _f(row, "subject", "purpose") or ""
            series = (_f(row, "series") or "").upper()
            ex = _date(_f(row, "exDate", "ex_date", "exdate"))
            rd = _date(_f(row, "recDate", "recordDate", "rec_date"))
            ref = hashlib.sha1(f"{sym}|{series}|{subject}|{ex}".encode()).hexdigest()[:12]
            ca_type, terms = parse_purpose(subject, _f(row, "faceVal", "faceValue", "face_value"))
            if ca_type is None and NON_CA.search(subject):
                out.skipped.append(f"{sym}: '{subject}' is not a corporate action")
                continue
            if series and series not in EQUITY_SERIES and ca_type is None:
                out.skipped.append(f"{sym} [{series}]: '{subject}' (non-equity series)")
                continue
            isin = _f(row, "isin", "isinCode") or resolve(sym)
            err = None
            if VOLUNTARY.search(subject):
                err = f"'{subject}' is a voluntary event: needs holder elections, routed to ops"
            elif ca_type is None:
                err = f"unrecognised subject '{subject}'"
            elif not isin:
                err = f"symbol '{sym}' not in security master"
            elif not ex:
                err = "no ex-date"
            items.append((Notice(
                source=self.name, tier=self.tier, source_ref=f"{sym}:{ref}", function=Function.NEW,
                received_at=as_of.isoformat(), ca_type=ca_type.value if ca_type else None, isin=isin, symbol=sym,
                ex_date=ex, record_date=rd, terms=terms, raw=str(row), parse_error=err), dividend_parts(subject)))
        out.notices = combine_same_day_dividends(items)
        return out


def sync_security_master(client: HttpClient, conn) -> dict:
    """Upsert NSE-listed equities (symbol, name, ISIN, face value) into the security master.
    A changed symbol for a known ISIN is recorded in symbol_history (same as a symbol change)."""
    text = client.get(MASTER_URL).content.decode("utf-8-sig", errors="replace")
    added = updated = 0
    conn.execute("BEGIN")
    try:
        for row in csv.DictReader(io.StringIO(text)):
            isin, sym = _f(row, "ISIN NUMBER", "ISIN"), _f(row, "SYMBOL")
            series = (_f(row, "SERIES") or "").upper()
            if not isin or not sym or (series and series not in EQUITY_SERIES):
                continue
            name, fv = _f(row, "NAME OF COMPANY", "NAME"), _f(row, "FACE VALUE", "FACEVALUE")
            cur = conn.execute("SELECT symbol FROM securities WHERE isin=?", (isin,)).fetchone()
            if cur is None:
                conn.execute("INSERT INTO securities(isin, symbol, name, face_value, kind, currency, status) "
                             "VALUES(?,?,?,?, 'EQUITY', 'INR', 'ACTIVE')", (isin, sym, name, fv))
                added += 1
            elif cur[0] != sym:
                conn.execute("INSERT OR IGNORE INTO symbol_history(isin, symbol, valid_to) VALUES(?,?,?)",
                             (isin, cur[0], date.today().isoformat()))
                conn.execute("UPDATE securities SET symbol=?, name=? WHERE isin=?", (sym, name, isin))
                updated += 1
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"added": added, "symbol_changes": updated}


def parse_bhavcopy(blob: bytes) -> list[dict]:
    """UDiFF bhavcopy (zip containing one CSV) -> [{isin, symbol, series, date, close}]."""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        text = z.read(name).decode("utf-8-sig", errors="replace")
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        isin, close = _f(row, "ISIN"), _f(row, "ClsPric", "CLOSE", "ClosePrice")
        series = (_f(row, "SctySrs", "SERIES") or "").upper()
        d = _date(_f(row, "TradDt", "TIMESTAMP", "Date")) or _f(row, "TradDt")
        if isin and close and series in EQUITY_SERIES and d:
            out.append({"isin": isin, "symbol": _f(row, "TckrSymb", "SYMBOL"), "series": series,
                        "date": d, "close": fmt(D(close))})
    return out


def sync_prices(client: HttpClient, conn, as_of: date, trading_days: int = 20, max_calendar_days: int = 45) -> dict:
    """Load official closing prices for the last `trading_days` sessions before/at as_of.
    Missing files (weekends, holidays, not yet published) are 404s and are simply skipped."""
    have = {r[0] for r in conn.execute("SELECT isin FROM securities")}
    loaded, days, missing = 0, [], 0
    d = as_of
    while len(days) < trading_days and (as_of - d).days <= max_calendar_days:
        if d.weekday() < 5:
            try:
                rows = parse_bhavcopy(client.get(BHAV_URL.format(d=d.strftime("%Y%m%d"))).content)
            except NotFound:
                missing += 1
                rows = None
            if rows:
                conn.execute("BEGIN")
                conn.executemany("INSERT OR REPLACE INTO prices(isin, date, close) VALUES(?,?,?)",
                                 [(r["isin"], r["date"], r["close"]) for r in rows if r["isin"] in have])
                conn.execute("COMMIT")
                loaded += sum(1 for r in rows if r["isin"] in have)
                days.append(d.isoformat())
        d -= timedelta(days=1)
    return {"sessions": days, "prices_loaded": loaded, "not_published_or_holiday": missing}
