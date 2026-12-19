"""Turn journal entries into plain, structured before → after rows for people.

Every row: {group, account, item, field, before, after, note}. Values are already
formatted for display (₹ amounts, share counts with separators). Used for:
  * "What changed" on an event              (active journal rows)
  * a message's change list                 (rows of that run, or restored rows of a reversal)
  * the preview before an event applies     (dry-run changes, formatted before rollback)
"""
from __future__ import annotations

import json
from datetime import date

from .money import D, pretty_money, pretty_qty

SOURCE_NAMES = {
    "NSE": "NSE exchange file", "NSE_API": "NSE live API", "BSE_API": "BSE live API", "CUSTODIAN_MT564": "Custodian (SWIFT MT564)",
    "VENDOR_A": "Data vendor A", "VENDOR_B": "Data vendor B", "OPS": "Operations team", "API_PUSH": "API push",
}
FIELD = {("positions", "quantity"): "Shares", ("positions", "cost_basis"): "Cost basis",
         ("orders", "limit_price"): "Limit price", ("orders", "quantity"): "Quantity", ("orders", "status"): "Status",
         ("cash", "balance"): "Balance", ("securities", "symbol"): "Ticker", ("securities", "name"): "Name",
         ("securities", "shares_outstanding"): "Shares outstanding", ("securities", "face_value"): "Face value",
         ("securities", "status"): "Listing status", ("entitlements", "status"): "Status"}
GROUP = {"positions": "Holdings", "orders": "Open orders", "cash": "Cash", "price_factors": "Price history",
         "securities": "Security master", "entitlements": "Dividend entitlements", "symbol_history": "Security master"}
ORDER = ["Holdings", "Dividend entitlements", "Cash", "Open orders", "Price history", "Security master"]


def _day(iso) -> str:
    try:
        d = date.fromisoformat(iso)
        return f"{d.day} {d:%b %Y}"
    except (TypeError, ValueError):
        return iso or ""


def source_name(s: str) -> str:
    return SOURCE_NAMES.get(s, s.replace("_", " ").title())


def _fmt(tbl: str, field: str | None, v):
    if v is None or v == "":
        return "—"
    try:
        d = D(v)
    except (ValueError, TypeError):
        return str(v).replace("_", " ").title() if field == "status" else str(v)
    if (tbl, field) in (("positions", "cost_basis"), ("cash", "balance")) or field in ("gross", "tax", "net"):
        return pretty_money(d)
    if (tbl, field) == ("orders", "limit_price"):
        return f"₹{d:,.2f}"
    if (tbl, field) == ("securities", "face_value"):
        return f"₹{d.normalize():f}"
    return pretty_qty(d)


class Describer:
    def __init__(self, repo):
        self.repo = repo
        self._sym: dict[str, str] = {}
        self._ord: dict[str, dict] = {}

    def sym(self, isin: str) -> str:
        if isin not in self._sym:
            self._sym[isin] = (self.repo.security(isin) or {}).get("symbol", isin)
        return self._sym[isin]

    def event_isin(self, event_id: str) -> str:
        k = "ev:" + event_id
        if k not in self._sym:
            r = self.repo.one("SELECT isin FROM events WHERE event_id=?", event_id)
            self._sym[k] = r["isin"] if r else ""
        return self._sym[k]

    def order(self, oid: str) -> dict:
        if oid not in self._ord:
            self._ord[oid] = self.repo.one("SELECT * FROM orders WHERE order_id=?", oid) or {}
        return self._ord[oid]

    # ------------------------------------------------------------------ one change
    def row(self, tbl, op, key, field, before, after, row) -> dict | None:
        g = GROUP.get(tbl, tbl)
        base = {"group": g, "account": "", "item": "", "field": FIELD.get((tbl, field), field or ""),
                "before": _fmt(tbl, field, before), "after": _fmt(tbl, field, after), "note": ""}
        if tbl == "positions":
            base.update(account=key["account_id"], item=self.sym(key["isin"]))
            if op == "INSERT":
                base.update(field="Shares", before="—", after=_fmt(tbl, "quantity", (row or {}).get("quantity")),
                            note="new holding")
            elif op == "DELETE":
                base.update(field="Shares", before=_fmt(tbl, "quantity", (row or {}).get("quantity")), after="—",
                            note="holding closed")
        elif tbl == "orders":
            o = self.order(key["order_id"])
            base.update(account=o.get("account_id", ""),
                        item=f"{key['order_id']} · {o.get('side', '').title()} {self.sym(o.get('isin', ''))}")
        elif tbl == "cash":
            base.update(account=key["account_id"], item=key["currency"])
            if op == "INSERT":
                base.update(field="Balance", before="₹0.00", after=_fmt(tbl, "balance", (row or {}).get("balance")))
        elif tbl == "price_factors":
            k = key if "ex_date" in key else (row or {})
            f = D((row or {}).get("factor") or after or 1)
            base.update(item=self.sym(k.get("isin", "")), field="Adjustment factor", before="—",
                        after=f"× {f:.6f}", note=f"closing prices before {_day(k.get('ex_date'))} rescaled so the history stays comparable")
        elif tbl == "securities":
            base.update(item=self.sym(key["isin"]) if op != "INSERT" else (row or {}).get("symbol", key["isin"]))
            if op == "INSERT":
                base.update(field="Security", before="—", after="created",
                            note=f"{(row or {}).get('name', '')} ({key['isin']})")
        elif tbl == "entitlements":
            isin = (row or {}).get("isin") or self.event_isin(key.get("event_id", ""))
            base.update(account=key["account_id"], item=self.sym(isin) if isin else "")
            if op == "INSERT":
                r = row or {}
                base.update(field="Net receivable", before="—", after=_fmt(tbl, "net", r.get("net")),
                            note=f"{_fmt(tbl, 'quantity', r.get('eligible_qty'))} sh; gross {_fmt(tbl, 'gross', r.get('gross'))}"
                                 + (f", tax {_fmt(tbl, 'tax', r.get('tax'))}" if r.get("tax") and D(r["tax"]) else ""))
        elif tbl == "symbol_history":
            base.update(item=key.get("symbol", ""), field="Old ticker", before="—", after="kept", note="still resolves")
        return base

    # ------------------------------------------------------------------ many changes
    def rows(self, changes: list[dict], restored: bool = False, limit: int = 60) -> dict:
        """changes: journal rows or Change dicts. restored=True shows after → before."""
        out: dict[str, list] = {}
        more: dict[str, int] = {}

        def put(r):
            if r is None:
                return
            if restored:
                r["before"], r["after"] = r["after"], r["before"]
                r["note"] = ("removed" if r["after"] == "—" else "restored") if not r["note"] else r["note"]
            lst = out.setdefault(r["group"], [])
            if len(lst) < limit:
                lst.append(r)
            else:
                more[r["group"]] = more.get(r["group"], 0) + 1

        for c in changes:
            tbl, op = c["tbl"], c["op"]
            key = c["key"] if isinstance(c["key"], dict) else json.loads(c["key"])
            row = c.get("row")
            row = json.loads(row) if isinstance(row, str) else row
            if op.startswith("BULK"):
                cnt = (row or {}).get("count", 0)
                samples = self.repo.rows("SELECT k1, k2, before, after FROM journal_bulk WHERE bulk_id=? LIMIT ?",
                                         key["bulk_id"], limit)
                for s in samples:
                    k = dict(zip(("account_id", "isin") if tbl == "positions" else
                                 ("event_id", "account_id") if tbl == "entitlements" else
                                 ("account_id", "currency") if tbl == "cash" else ("order_id",), (s["k1"], s["k2"])))
                    if op == "BULK_INSERT" and tbl == "entitlements":
                        ent = self.repo.one("SELECT * FROM entitlements WHERE event_id=? AND account_id=?",
                                            s["k1"], s["k2"])
                        put(self.row(tbl, "INSERT", k, None, None, None, ent or {}))
                    else:
                        put(self.row(tbl, "SET" if s["before"] is not None else "INSERT", k, c.get("field"),
                                     s["before"], s["after"],
                                     {c.get("field"): s["after"]} if s["before"] is None else None))
                if cnt > len(samples):
                    g = GROUP.get(tbl, tbl)
                    more[g] = more.get(g, 0) + cnt - len(samples)
                continue
            put(self.row(tbl, op, key, c.get("field"), c.get("before"), c.get("after"), row))
        for g in out:                                         # keep each account/order's changes together
            out[g].sort(key=lambda r: (r["account"], r["item"]))
        groups = [{"group": g, "rows": out[g], "more": more.get(g, 0)} for g in sorted(out, key=lambda x: ORDER.index(x) if x in ORDER else 99)]
        return {"groups": groups, "total": sum(len(v) for v in out.values()) + sum(more.values())}
