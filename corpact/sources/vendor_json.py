"""Data-vendor feed (JSON lines), loosely modelled on Bloomberg/Refinitiv CA feeds.

{"received_at": "2026-12-18T09:00", "vendor_ref": "BBG-123", "action": "NEW|UPDATE|DELETE",
 "event_type": "DIV|SPLIT|RSPLIT|BONUS|STKDIV|RIGHTS|SPINOFF|MERGER|TICKER_CHANGE|DELIST",
 "identifiers": {"isin": "...", "ticker": "..."},
 "dates": {"ex": "...", "record": "...", "pay": "..."},
 "details": {...}}
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from ..models import CAType, Function, Notice, Tier
from ..money import D, fmt, reduce_ratio
from .base import FetchResult, Source, SymbolResolver

TYPES = {"DIV": CAType.CASH_DIVIDEND, "SPLIT": CAType.STOCK_SPLIT, "RSPLIT": CAType.REVERSE_SPLIT,
         "BONUS": CAType.BONUS_ISSUE, "STKDIV": CAType.STOCK_DIVIDEND, "RIGHTS": CAType.RIGHTS_ISSUE,
         "SPINOFF": CAType.SPIN_OFF, "MERGER": CAType.MERGER, "TICKER_CHANGE": CAType.SYMBOL_CHANGE,
         "DELIST": CAType.DELISTING}
ACTIONS = {"NEW": Function.NEW, "UPDATE": Function.AMEND, "DELETE": Function.CANCEL}
DETAIL_MAP = {"gross_amount": "amount", "currency": "currency", "special": "special",
              "subscription_price": "subscription_price", "new_ticker": "new_symbol", "new_name": "new_name",
              "new_isin": "new_isin", "child_ref_price": "child_ref_price", "acquirer_isin": "acquirer_isin",
              "cash_per_share": "cash_per_share", "cost_alloc_child_pct": "cost_alloc_child_pct",
              "rights_isin": "rights_isin"}


def _ratio(s: str) -> tuple[str, str]:
    a, b = s.split(":")
    return reduce_ratio(D(a), D(b))


class VendorJsonSource(Source):
    tier = Tier.SECONDARY

    def __init__(self, path: str | Path, name: str):
        self.path, self.name = Path(path), name

    def fetch(self, as_of: date, resolve: SymbolResolver) -> FetchResult:
        out = FetchResult()
        if not self.path.exists():
            return out
        for ln, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            try:
                r = json.loads(line)
                received = datetime.fromisoformat(r["received_at"])
            except (ValueError, KeyError) as exc:
                out.notices.append(Notice(self.name, self.tier, f"line{ln}", Function.NEW, as_of.isoformat(),
                                          None, None, raw=line, parse_error=f"bad JSON: {exc}"))
                continue
            if received.date() > as_of:
                continue
            ident = r.get("identifiers", {})
            isin = ident.get("isin") or resolve(ident.get("ticker", ""))
            ca = TYPES.get(r.get("event_type", ""))
            dt, det = r.get("dates", {}), r.get("details", {})
            terms = {DETAIL_MAP[k]: (fmt(D(v)) if isinstance(v, (int, float)) else v)
                     for k, v in det.items() if k in DETAIL_MAP}
            if "ratio" in det:
                terms["ratio_new"], terms["ratio_old"] = _ratio(det["ratio"])
            if ca == CAType.MERGER:
                terms.setdefault("cash_per_share", "0")
            err = None if ca and isin else ("unknown event_type" if not ca else "unknown security")
            out.notices.append(Notice(
                source=self.name, tier=self.tier, source_ref=r.get("vendor_ref", f"line{ln}"),
                function=ACTIONS.get(r.get("action", "NEW"), Function.NEW), received_at=received.isoformat(),
                ca_type=ca.value if ca else None, isin=isin, symbol=ident.get("ticker"),
                ex_date=dt.get("ex"), record_date=dt.get("record"), pay_date=dt.get("pay"),
                terms=terms, raw=line, parse_error=err))
        return out
