"""Live BSE integration: the second exchange, so live mode cross-checks two primary sources.

Endpoints (public JSON behind Akamai: a bare client gets "Access Denied"; a browser-like
request with BSE's Origin/Referer gets 200):

  corporate actions  https://api.bseindia.com/BseIndiaAPI/api/DefaultData/w
                       ?Fdate=YYYYMMDD&TDate=YYYYMMDD&ddlcategorys=E&ddlindustrys=&segment=0&strSearch=D
                     -> JSON rows: scrip_code, short_name, long_name, Ex_date ("23 Dec 2026"),
                        Purpose ("Final Dividend - Rs. - 1.6000", "Bonus issue 3:1",
                        "Stock Split From Rs.10/- to Rs.2/-"), RD_Date, BCRD_FROM, BCRD_TO,
                        ND_START_DATE, ND_END_DATE, payment_date
  securities list    https://api.bseindia.com/BseIndiaAPI/api/ListofScripData/w
                       ?Group=&Scripcode=&industry=&segment=Equity&status=Active
                     -> SCRIP_CD, Scrip_Name, scrip_id, ISIN_NUMBER, FACE_VALUE, Status, GROUP, ...

What BSE adds over NSE:
  * a second, independent primary source: the golden record now compares two exchanges live
  * the actual payment date (NSE does not publish one), which replaces the estimate
BSE identifies companies by a 6-digit scrip code, not ISIN, so the securities list is
loaded first and every row is mapped scrip code -> ISIN. A row whose code is not in the
list is reported for review, never guessed from the short name.
"""
from __future__ import annotations

import hashlib
from datetime import date, timedelta

from ..http import HttpClient, SourceUnavailable
from ..models import Function, Notice, Tier
from .base import FetchResult, Source, SymbolResolver
from .nse_csv import NON_CA, VOLUNTARY, combine_same_day_dividends, dividend_parts, parse_purpose
from .nse_live import _date, _f

API = "https://api.bseindia.com/BseIndiaAPI/api"
CA_URL = f"{API}/DefaultData/w"
SCRIPS_URL = f"{API}/ListofScripData/w"
HEADERS = {"Origin": "https://www.bseindia.com", "Referer": "https://www.bseindia.com/",
           "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}


def _rows(data) -> list[dict]:
    if isinstance(data, dict):                      # defensive: some BSE endpoints wrap rows
        data = data.get("Table") or data.get("data") or data.get("Data") or []
    if not isinstance(data, list):
        raise SourceUnavailable(f"BSE: unexpected payload type {type(data).__name__}")
    return [r for r in data if isinstance(r, dict)]


def sync_bse_scrips(client: HttpClient, conn) -> dict:
    """Load BSE's active equity list into bse_scrips (scrip code -> ISIN, symbol, face value)."""
    rows = _rows(client.get_json(SCRIPS_URL, {"Group": "", "Scripcode": "", "industry": "",
                                              "segment": "Equity", "status": "Active"}, headers=HEADERS))
    data = []
    for r in rows:
        code, isin = _f(r, "SCRIP_CD", "scrip_code"), _f(r, "ISIN_NUMBER", "ISIN")
        if code and isin:
            data.append((str(code).strip(), isin.strip(), _f(r, "scrip_id", "Symbol"),
                         _f(r, "Scrip_Name", "Issuer_Name"), _f(r, "FACE_VALUE")))
    conn.execute("BEGIN")
    try:
        conn.executemany("INSERT OR REPLACE INTO bse_scrips(scrip_code, isin, symbol, name, face_value) "
                         "VALUES(?,?,?,?,?)", data)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"bse_scrips": len(data)}


class BseCorporateActionsApi(Source):
    """Polls BSE's corporate-actions feed for the same window as NSE."""
    tier = Tier.PRIMARY

    def __init__(self, client: HttpClient, conn=None, lookback_days: int = 10, lookahead_days: int = 60,
                 name: str = "BSE_API"):
        self.client, self.conn, self.name = client, conn, name
        self.lookback, self.lookahead = lookback_days, lookahead_days
        self.last_count, self.last_error = 0, None

    def fetch_raw(self, as_of: date) -> list[dict]:
        params = {"Fdate": (as_of - timedelta(days=self.lookback)).strftime("%Y%m%d"),
                  "TDate": (as_of + timedelta(days=self.lookahead)).strftime("%Y%m%d"),
                  "ddlcategorys": "E", "ddlindustrys": "", "segment": "0", "strSearch": "D"}
        return _rows(self.client.get_json(CA_URL, params, headers=HEADERS))

    def scrip(self, code: str) -> dict | None:
        if self.conn is None:
            return None
        r = self.conn.execute("SELECT isin, symbol, face_value FROM bse_scrips WHERE scrip_code=?",
                              (code,)).fetchone()
        return {"isin": r[0], "symbol": r[1], "face_value": r[2]} if r else None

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
            code = str(_f(row, "scrip_code", "SCRIP_CD") or "").strip()
            short = _f(row, "short_name", "scrip_id") or code
            purpose = _f(row, "Purpose") or ""
            ex = _date(_f(row, "Ex_date", "exdate"))
            rd = _date(_f(row, "RD_Date", "record_date"))
            pay = _date(_f(row, "payment_date", "Actual_Payment_Date"))
            sc = self.scrip(code)
            ca_type, terms = parse_purpose(purpose, (sc or {}).get("face_value"))
            if ca_type is None and NON_CA.search(purpose):
                out.skipped.append(f"{short}: '{purpose}' is not a corporate action")
                continue
            ref = hashlib.sha1(f"{code}|{purpose}|{ex}".encode()).hexdigest()[:12]
            isin = (sc or {}).get("isin")
            err = None
            if VOLUNTARY.search(purpose):
                err = f"'{purpose}' is a voluntary event: needs holder elections, routed to ops"
            elif ca_type is None:
                err = f"unrecognised purpose '{purpose}'"
            elif not isin:
                err = f"BSE scrip code {code} ({short}) is not in BSE's securities list"
            elif not ex:
                err = "no ex-date"
            n = Notice(source=self.name, tier=self.tier, source_ref=f"{code}:{ref}", function=Function.NEW,
                       received_at=as_of.isoformat(), ca_type=ca_type.value if ca_type else None, isin=isin,
                       symbol=(sc or {}).get("symbol") or short, ex_date=ex, record_date=rd, pay_date=pay,
                       terms=terms, raw=str(row), parse_error=err)
            items.append((n, dividend_parts(purpose)))
        out.notices = combine_same_day_dividends(items)
        return out
