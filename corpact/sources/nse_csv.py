"""NSE corporate-actions file (the CSV behind nseindia.com > Corporate Actions).

Columns: SYMBOL, COMPANY NAME, SERIES, PURPOSE, FACE VALUE, EX-DATE, RECORD DATE,
         BC START DATE, BC END DATE
The interesting part is PURPOSE: free text such as
    "Interim Dividend - Rs 10.50 Per Share"
    "Bonus 1:1"
    "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 1/- Per Share"
    "Rights 1:14 @ Premium Rs 553/-"
    "Demerger"
    "Annual General Meeting"            (not a corporate action for us -> skipped)
There is no ISIN, so the symbol is resolved through the security master.
Rows we cannot understand become UNPARSED notices -> exception for manual review.
"""
from __future__ import annotations

import csv
import re
from datetime import date, datetime
from pathlib import Path

from ..models import CAType, Function, Notice, Tier
from ..money import D, fmt, reduce_ratio
from .base import FetchResult, Source, SymbolResolver

RS = r"(?:Rs\.?|Re\.?|INR)\s*"
NUM = r"([\d,]+(?:\.\d+)?)"

PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"(special|interim|final)?\s*dividend\s*-?\s*{RS}{NUM}", re.I), "div"),
    (re.compile(r"bonus(?:\s+issue)?\s*(\d+)\s*:\s*(\d+)", re.I), "bonus"),     # NSE "Bonus 3:1", BSE "Bonus issue 3:1"
    # NSE: "Face Value Split (Sub-Division) - From Rs 10/- ..."; BSE: "Stock Split From Rs.10/- to Rs.2/-"
    (re.compile(rf"(?:face value split|sub-?division|stock\s+split).*?from\s*{RS}{NUM}.*?to\s*{RS}{NUM}", re.I), "split"),
    (re.compile(rf"consolidation.*?from\s*{RS}{NUM}.*?to\s*{RS}{NUM}", re.I), "consol"),
    (re.compile(rf"rights\s*(\d+)\s*:\s*(\d+)\s*@\s*premium\s*{RS}{NUM}", re.I), "rights"),
    # BSE often says only "Right Issue of Equity Shares": the type and dates, terms from another source
    (re.compile(r"\brights?\s+issue\b", re.I), "rights_bare"),
    (re.compile(r"\b(demerger|spin[- ]?off)\b", re.I), "demerger"),
    (re.compile(r"\b(amalgamation|scheme of arrangement|merger)\b", re.I), "merger"),
]
VOLUNTARY = re.compile(r"buy ?back|tender offer|open offer|offer for sale", re.I)
NON_CA = re.compile(r"annual general meeting|\bagm\b|interest payment|redemption|e-?voting|book closure only", re.I)


def _date(s: str) -> str | None:
    s = (s or "").strip()
    if not s or s == "-":
        return None
    for f in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"bad date {s!r}")


DIV_ALL = re.compile(rf"(special|interim|final)?\s*dividend\s*-?\s*{RS}{NUM}", re.I)


def normalise_rupees(text: str) -> str:
    """BSE writes "Final Dividend - Rs. - 1.6000"; NSE writes "Dividend - Rs 2 Per Share".
    Drop the dash between the currency and the amount so one parser reads both."""
    return re.sub(r"\b(Rs|Re)\.?\s*-\s*(?=\d)", r"\1 ", text or "")


KIND_ORDER = {"interim": 0, "final": 1, "regular": 2, "special": 3}


def dividend_terms(parts: list[tuple[str | None, str]]) -> dict:
    """Several dividends with the same ex-date are one payment to holders: sum them.
    The breakdown is written in a fixed order, so NSE's one combined line and BSE's
    separate rows for the same dividends produce identical terms."""
    items = sorted(((k or "regular").lower(), D(a)) for k, a in parts)
    items.sort(key=lambda x: (KIND_ORDER.get(x[0], 9), x[1]))
    terms = {"amount": fmt(sum((a for _, a in items), D(0))), "currency": "INR"}
    if len(items) > 1:
        terms["components"] = " + ".join(f"{k} {fmt(a)}" for k, a in items)
    if any(k == "special" for k, _ in items):
        terms["special"] = True
    return terms


def dividend_parts(purpose: str) -> list[tuple[str | None, str]]:
    """[(kind, amount)] for every dividend mentioned in the text."""
    return [(k or None, a) for k, a in DIV_ALL.findall(normalise_rupees(purpose))]


def combine_same_day_dividends(items: list) -> list:
    """items: [(Notice, parts)]. Dividends for one security on one ex-date from one source are one
    payment (an exchange may list "Interim" and "Special" as separate rows). Returns notices."""
    out, groups = [], {}
    for n, parts in items:
        if n.ca_type == CAType.CASH_DIVIDEND.value and not n.parse_error and n.isin and n.ex_date and parts:
            groups.setdefault((n.isin, n.ex_date), []).append((n, parts))
        else:
            out.append(n)
    for (_isin, _ex), grp in groups.items():
        grp.sort(key=lambda x: x[0].source_ref)            # stable reference whatever order rows arrive in
        first = grp[0][0]
        if len(grp) > 1:
            first.terms = dividend_terms([p for _, parts in grp for p in parts])
            first.raw = " | ".join(n.raw for n, _ in grp)
            first.pay_date = next((n.pay_date for n, _ in grp if n.pay_date), None)
        out.append(first)
    return out


def parse_purpose(purpose: str, face_value: str | None) -> tuple[str | None, dict]:
    """Returns (ca_type, terms) or (None, {}) if unrecognised.

    Real NSE subjects combine things: "Annual General Meeting/Dividend - Rs 2 Per Share",
    "Interim Dividend - Rs 5 Per Share/Special Dividend - Rs 10 Per Share". Corporate-action
    patterns are tried first; several dividends on one line are summed (same ex-date)."""
    purpose = normalise_rupees(purpose)
    divs = DIV_ALL.findall(purpose)
    if len(divs) > 1:
        return CAType.CASH_DIVIDEND, dividend_terms([(k, a) for k, a in divs])
    for rx, kind in PATTERNS:
        m = rx.search(purpose)
        if not m:
            continue
        if kind == "div":
            terms = {"amount": fmt(D(m.group(2))), "currency": "INR"}
            if (m.group(1) or "").lower() == "special":
                terms["special"] = True
            return CAType.CASH_DIVIDEND, terms
        if kind == "bonus":
            n, o = reduce_ratio(m.group(1), m.group(2))
            return CAType.BONUS_ISSUE, {"ratio_new": n, "ratio_old": o}
        if kind in ("split", "consol"):
            fv_from, fv_to = D(m.group(1)), D(m.group(2))
            n, o = reduce_ratio(fv_from, fv_to)              # Rs10 -> Rs1 means 10 new for 1 old
            t = CAType.STOCK_SPLIT if fv_from > fv_to else CAType.REVERSE_SPLIT
            return t, {"ratio_new": n, "ratio_old": o}
        if kind == "rights":
            n, o = reduce_ratio(m.group(1), m.group(2))
            premium = D(m.group(3))
            if not face_value:
                return CAType.RIGHTS_ISSUE, {"ratio_new": n, "ratio_old": o}
            return CAType.RIGHTS_ISSUE, {"ratio_new": n, "ratio_old": o,
                                         "subscription_price": fmt(D(face_value) + premium)}  # price = FV + premium
        if kind == "rights_bare":
            return CAType.RIGHTS_ISSUE, {}
        if kind == "demerger":
            return CAType.SPIN_OFF, {}          # terms come from the scheme / custodian
        if kind == "merger":
            return CAType.MERGER, {}
    return None, {}


class NseCsvSource(Source):
    tier = Tier.PRIMARY

    def __init__(self, folder: str | Path, name: str = "NSE"):
        self.folder, self.name = Path(folder), name

    def fetch(self, as_of: date, resolve: SymbolResolver) -> FetchResult:
        out = FetchResult()
        for path in sorted(self.folder.glob("nse_ca_*.csv")):
            stamp = re.search(r"(\d{8})", path.name)
            file_date = datetime.strptime(stamp.group(1), "%Y%m%d").date() if stamp else as_of
            if file_date > as_of:
                continue                                   # not published yet
            with path.open(newline="", encoding="utf-8") as fh:
                for i, row in enumerate(csv.DictReader(fh)):
                    row = {k.strip().upper(): (v or "").strip() for k, v in row.items() if k}
                    purpose, sym = row.get("PURPOSE", ""), row.get("SYMBOL", "")
                    raw = ",".join(row.values())
                    ca_type, terms = parse_purpose(purpose, row.get("FACE VALUE"))
                    if ca_type is None and NON_CA.search(purpose):
                        out.skipped.append(f"{sym}: '{purpose}' is not a corporate action")
                        continue
                    isin = resolve(sym)
                    err = None
                    if VOLUNTARY.search(purpose):
                        err = (f"'{purpose}' is a voluntary event: holders must elect to participate, so it is "
                               f"routed to ops for elections instead of being auto-applied")
                    elif ca_type is None:
                        err = f"unrecognised PURPOSE '{purpose}'"
                    elif isin is None:
                        err = f"symbol '{sym}' not in security master"
                    try:
                        ex, rd = _date(row.get("EX-DATE")), _date(row.get("RECORD DATE"))
                    except ValueError as exc:
                        ex = rd = None
                        err = err or str(exc)
                    out.notices.append(Notice(
                        source=self.name, tier=self.tier, source_ref=f"{path.stem}#{i + 1}",
                        function=Function.NEW, received_at=file_date.isoformat(),
                        ca_type=ca_type.value if ca_type else None, isin=isin, symbol=sym,
                        ex_date=ex, record_date=rd, terms=terms, raw=raw, parse_error=err))
        return out
