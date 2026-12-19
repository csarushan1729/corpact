"""Golden record: turn many (possibly disagreeing) notices into one event.

Rules
-----
* Each source's *latest* notice is its current view (amendments supersede).
* Fields are merged field by field. A source that doesn't mention a field
  doesn't contradict anyone (NSE says "Demerger" without terms; the custodian
  MT564 supplies the ratio - together they make one complete event).
* Disagreement: if the primary (tier-1) sources agree, they win and the
  dissent is flagged; if they don't, or only secondary sources disagree,
  the event goes to EXCEPTION and is NOT applied until ops resolves it.
* Confirmation: one tier-1 source, or two independent tier-2 sources that
  agree. A lone vendor record waits as PENDING_CONFIRMATION.
* Cancellation by a tier-1 source (or by every source) cancels the event.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from .db import Repo, now_iso
from .models import REQUIRED_TERMS, CAType, Event, Function, Notice, Status, Tier
from .money import D

DATE_FIELDS = ("ex_date", "record_date", "pay_date")
MATCH_WINDOW_DAYS = 30
ABBR = {"CASH_DIVIDEND": "DIV", "STOCK_DIVIDEND": "SDIV", "BONUS_ISSUE": "BONUS", "STOCK_SPLIT": "SPLIT",
        "REVERSE_SPLIT": "RSPLIT", "RIGHTS_ISSUE": "RIGHTS", "SPIN_OFF": "SPINOFF", "MERGER": "MERGER",
        "SYMBOL_CHANGE": "SYMCHG", "DELISTING": "DELIST"}


@dataclass
class Transition:
    event_id: str
    created: bool
    old_status: str | None
    new_status: str
    terms_changed: bool
    old_golden: dict
    new_golden: dict
    was_applied: bool
    conflicts: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    amended_fields: list = field(default_factory=list)
    added_fields: list = field(default_factory=list)


def _norm(v):
    if v is None:
        return None
    try:
        return ("n", D(v).normalize())
    except (ValueError, TypeError):
        return ("s", str(v).strip().upper())


def store_notice(conn: sqlite3.Connection, n: Notice) -> bool:
    """Insert; returns False if this exact notice was already ingested (idempotent)."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO notices(notice_id, content_hash, source, tier, source_ref, function, received_at,
           ca_type, isin, symbol, ex_date, record_date, pay_date, terms, raw, parse_error, ingested_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (n.notice_id, n.content_hash, n.source, int(n.tier), n.source_ref, n.function, n.received_at,
         n.ca_type, n.isin, n.symbol, n.ex_date, n.record_date, n.pay_date, json.dumps(n.terms, sort_keys=True),
         n.raw, n.parse_error, now_iso()))
    return cur.rowcount == 1


def _days(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def match_event(repo: Repo, n: Notice) -> dict | None:
    # 1) same source already told us about this (amendment may move the dates)
    prev = repo.one("""SELECT e.* FROM notices x JOIN events e ON e.event_id = x.event_id
                       WHERE x.source=? AND x.source_ref=? AND x.event_id IS NOT NULL
                       ORDER BY x.received_at DESC LIMIT 1""", n.source, n.source_ref)
    if prev:
        return prev
    # 2) same security + type: an exact ex-date wins (so an interim and a final dividend a few weeks
    #    apart, reported by two exchanges, stay two events); otherwise the closest ex-date within
    #    the window (a source may report a moved date before the others catch up)
    best, best_gap = None, None
    for e in repo.rows("SELECT * FROM events WHERE isin=? AND ca_type=? ORDER BY created_at", n.isin, n.ca_type):
        if e["status"] == Status.CANCELLED and n.function != Function.CANCEL:
            continue
        if not n.ex_date or not e["ex_date"]:
            return e
        gap = _days(n.ex_date, e["ex_date"])
        if n.ca_type == CAType.CASH_DIVIDEND.value and gap:
            continue        # a company can pay an interim and a final dividend weeks apart: a different
                            # ex-date is a different dividend (exchanges publish the same ex-date, T+1)
        if gap <= MATCH_WINDOW_DAYS and (best_gap is None or gap < best_gap):
            best, best_gap = e, gap
    return best


def _new_event_id(repo: Repo, n: Notice) -> str:
    sym = (n.symbol or (repo.security(n.isin) or {}).get("symbol") or n.isin[-6:]).upper()
    base = f"CA-{(n.ex_date or 'TBD').replace('-', '')}-{sym}-{ABBR[n.ca_type]}"
    eid, i = base, 2
    while repo.one("SELECT 1 FROM events WHERE event_id=?", eid):
        eid, i = f"{base}-{i}", i + 1
    return eid


def link_notice(conn: sqlite3.Connection, n: Notice) -> tuple[str, bool]:
    """Attach a stored notice to an existing or new event. Returns (event_id, created)."""
    repo = Repo(conn)
    e = match_event(repo, n)
    created = False
    if e is None:
        eid = _new_event_id(repo, n)
        ts = now_iso()
        conn.execute("""INSERT INTO events(event_id, ca_type, isin, status, version, ex_date, record_date, pay_date,
                        terms, phases_done, flags, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (eid, n.ca_type, n.isin, Status.PENDING_CONFIRMATION, 0, None, None, None, "{}", "[]", "[]",
                      ts, ts))
        created = True
    else:
        eid = e["event_id"]
    conn.execute("UPDATE notices SET event_id=? WHERE notice_id=?", (eid, n.notice_id))
    return eid, created


def recompute(conn: sqlite3.Connection, event_id: str, created: bool = False) -> Transition:
    repo = Repo(conn)
    erow = repo.one("SELECT * FROM events WHERE event_id=?", event_id)
    ev = Event.from_row(erow)
    notices = repo.rows("SELECT * FROM notices WHERE event_id=? ORDER BY received_at, notice_id", event_id)
    latest: dict[str, dict] = {}
    for n in notices:
        latest[n["source"]] = n                      # later rows overwrite: latest view per source
    views = [n for n in latest.values() if n["function"] != Function.CANCEL]
    cancels = [n for n in latest.values() if n["function"] == Function.CANCEL]
    tier = {n["source"]: n["tier"] for n in latest.values()}
    res_source = (ev.resolution or {}).get("source")

    old_golden = {"ex_date": ev.ex_date, "record_date": ev.record_date, "pay_date": ev.pay_date, **ev.terms}
    golden: dict = {}
    conflicts, warnings = [], []

    if cancels and (any(c["tier"] == Tier.PRIMARY for c in cancels) or not views):
        data_status = Status.CANCELLED
        golden = dict(old_golden)
        warnings.append("cancelled by " + ", ".join(c["source"] for c in cancels))
    else:
        if cancels:
            warnings.append("cancel from secondary source ignored: " + ", ".join(c["source"] for c in cancels))
        per_field: dict[str, dict[str, object]] = {}
        for v in views:
            vals = {k: v[k] for k in DATE_FIELDS}
            vals.update(json.loads(v["terms"] or "{}"))
            for k, val in vals.items():
                if val is not None and val != "":
                    per_field.setdefault(k, {})[v["source"]] = val
        for fld, by_src in per_field.items():
            distinct = {_norm(x) for x in by_src.values()}
            if len(distinct) == 1:
                golden[fld] = next(iter(by_src.values()))
                continue
            if res_source and res_source in by_src:
                golden[fld] = by_src[res_source]
                warnings.append(f"{fld}: manual resolution chose {res_source} ({by_src[res_source]}) over "
                                + ", ".join(f"{s}={x}" for s, x in by_src.items() if s != res_source))
                continue
            prim = {s: x for s, x in by_src.items() if tier[s] == Tier.PRIMARY}
            if prim and len({_norm(x) for x in prim.values()}) == 1:
                win = next(iter(prim.values()))
                golden[fld] = win
                losers = {s: x for s, x in by_src.items() if _norm(x) != _norm(win)}
                warnings.append(f"{fld}: sources disagree; primary source value {win} used, overriding "
                                + ", ".join(f"{s}={x}" for s, x in losers.items()))
            else:
                conflicts.append({"field": fld, "values": by_src})

        if ev.resolution and ev.resolution.get("terms"):
            for k, v in ev.resolution["terms"].items():
                golden[k] = v
                conflicts = [c for c in conflicts if c["field"] != k]
                warnings.append(f"{k}: manually set to {v}")

        conflicted = {c["field"] for c in conflicts}
        missing = [f for f in ("ex_date", *REQUIRED_TERMS[CAType(ev.ca_type)])
                   if f not in golden and f not in conflicted]
        if (ev.resolution or {}).get("hold"):
            data_status = Status.ON_HOLD
        elif conflicts:
            data_status = Status.EXCEPTION
        elif missing:
            data_status = Status.PENDING_CONFIRMATION       # incomplete: wait for a source with the terms
        else:
            confirmed = any(v["tier"] == Tier.PRIMARY for v in views) or len({v["source"] for v in views}) >= 2 \
                or bool((ev.resolution or {}).get("source") or (ev.resolution or {}).get("terms"))
            data_status = Status.CONFIRMED if confirmed else Status.PENDING_CONFIRMATION

    conflicted = {c["field"] for c in conflicts}
    missing = [f for f in ("ex_date", *REQUIRED_TERMS[CAType(ev.ca_type)])
               if f not in golden and f not in conflicted] if data_status != Status.CANCELLED else []
    # keep the last good golden values for fields we could not resolve
    for c in conflicts:
        if old_golden.get(c["field"]) is not None:
            golden[c["field"]] = old_golden[c["field"]]

    new_golden = {k: golden.get(k) for k in DATE_FIELDS}
    new_golden.update({k: v for k, v in golden.items() if k not in DATE_FIELDS})
    old_n = {k: _norm(v) for k, v in old_golden.items() if v is not None}
    new_n = {k: _norm(v) for k, v in new_golden.items() if v is not None}
    amended = sorted(k for k in old_n if new_n.get(k) != old_n[k])   # value changed or withdrawn
    added = sorted(k for k in new_n if k not in old_n)                # enrichment: a gap filled in
    changed = bool(amended or added)

    was_applied = bool(ev.phases_done)
    if data_status == Status.CONFIRMED and was_applied and not amended:
        new_status = ev.status if ev.status in (Status.PARTIALLY_APPLIED, Status.COMPLETED) else data_status
    else:
        new_status = data_status
    version = ev.version + (1 if changed else 0)
    flags = [{"type": "conflict", **c} for c in conflicts] + [{"type": "warning", "text": w} for w in warnings] \
        + ([{"type": "missing", "fields": missing}] if missing else [])
    conn.execute("""UPDATE events SET status=?, version=?, ex_date=?, record_date=?, pay_date=?, terms=?, flags=?,
                    updated_at=? WHERE event_id=?""",
                 (new_status, version, new_golden.get("ex_date"), new_golden.get("record_date"),
                  new_golden.get("pay_date"),
                  json.dumps({k: v for k, v in new_golden.items() if k not in DATE_FIELDS}, sort_keys=True),
                  json.dumps(flags), now_iso(), event_id))
    return Transition(event_id=event_id, created=created, old_status=None if created else ev.status,
                      new_status=new_status, terms_changed=bool(amended) and not created, old_golden=old_golden,
                      amended_fields=amended, added_fields=added,
                      new_golden=new_golden, was_applied=was_applied, conflicts=conflicts, warnings=warnings,
                      missing=missing, sources=sorted(latest))
