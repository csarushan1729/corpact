"""Orchestration: ingest -> reconcile -> schedule -> apply (atomic) -> verify -> notify.

Processing guarantees
---------------------
* Atomic: each phase of an event is one SQLite transaction. Plan, apply, verify;
  if any invariant fails, everything rolls back and the event goes to EXCEPTION.
* Idempotent: notices are de-duplicated by content hash; a phase that is done is
  never redone; running the same day twice changes nothing.
* Auditable: every field change is journaled with before/after, reason, run id
  and the event version that caused it.
* Reversible: amendments and cancellations after processing replay the journal
  backwards, then the new version is applied.
* Catch-up: a phase whose date has passed (late confirmation, system down) is
  applied on the next run and flagged as late.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date

from .db import Repo, now_iso
from .golden import Transition, link_notice, recompute, store_notice
from .handlers import HANDLERS, PlanError
from .ledger import Recorder, StaleStateError, reverse_changes
from .models import LABELS, REQUIRED_TERMS, CAType, Event, Notice, Status
from .notify import Notification, Notifier

PHASE_NAME = {"EX": "ex-date processing", "PAY": "payment"}
FRIENDLY = {"positions": "position", "orders": "open order", "price_factors": "price-history adjustment",
            "cash": "cash balance", "securities": "security-master record", "entitlements": "entitlement",
            "symbol_history": "symbology record"}


@dataclass
class PhaseResult:
    event_id: str
    phase: str
    ok: bool
    dry_run: bool = False
    changes: list = field(default_factory=list)
    impacts: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    error: str | None = None
    n_changes: int = 0
    timings_ms: dict = field(default_factory=dict)


class Engine:
    def __init__(self, conn: sqlite3.Connection, sources=None, notifier: Notifier | None = None):
        self.conn = conn
        self.repo = Repo(conn)
        self.sources = sources or []
        self.notifier = notifier or Notifier(conn)
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ clock
    def today(self) -> date:
        return self.repo.today()

    def set_clock(self, d: date) -> None:
        self.repo.set_kv("clock", d.isoformat())

    def cycle(self, d: date) -> dict:
        """One business day: poll every source, then process everything due."""
        with self.lock:
            self.set_clock(d)
            stats = self.ingest()
            results = self.run()
            return {"date": d.isoformat(), "ingest": stats, "applied": [asdict(r) for r in results]}

    # ------------------------------------------------------------------ helpers
    def event(self, event_id: str) -> Event:
        row = self.repo.one("SELECT * FROM events WHERE event_id=?", event_id)
        if not row:
            raise KeyError(event_id)
        return Event.from_row(row)

    def describe(self, ev: Event) -> tuple[str, str]:
        sec = self.repo.security(ev.isin) or {}
        sym = sec.get("symbol") or ev.isin
        if any(f.get("type") == "conflict" for f in ev.flags):
            return sym, ev.label.lower() + " (conflicting terms)"
        if any(ev.terms.get(k) is None for k in REQUIRED_TERMS[ev.type]):
            return sym, ev.label.lower()
        try:
            head = HANDLERS[ev.type].headline(ev, self.repo)
        except Exception:                                  # noqa: BLE001 - incomplete terms
            head = ev.label
        return sym, head

    def _title(self, ev: Event, suffix: str = "") -> str:
        sym, head = self.describe(ev)
        return f"{sym} · {head}" + (f" · {suffix}" if suffix else "")

    def _dates(self, ev: Event) -> str:
        parts = [f"ex {ev.ex_date}"]
        if ev.record_date:
            parts.append(f"record {ev.record_date}")
        if ev.pay_date:
            parts.append(f"pay {ev.pay_date}")
        return ", ".join(parts)

    def _sources(self, ev: Event) -> list[str]:
        return [r["source"] for r in self.repo.rows(
            "SELECT DISTINCT source FROM notices WHERE event_id=? ORDER BY source", ev.event_id)]

    # ------------------------------------------------------------------ ingestion
    def ingest(self, as_of: date | None = None) -> dict:
        as_of = as_of or self.today()
        stats = {"new": 0, "duplicate": 0, "skipped_non_ca": 0, "unparsed": 0, "events_touched": 0}
        for src in self.sources:
            res = src.fetch(as_of, self.repo.isin_for_symbol)
            stats["skipped_non_ca"] += len(res.skipped)
            for n in sorted(res.notices, key=lambda x: x.received_at):
                outcome = self.submit(n)
                stats[outcome] = stats.get(outcome, 0) + 1
                if outcome == "new":
                    stats["events_touched"] += 1
        return stats

    def submit(self, n: Notice) -> str:
        """Store one notice, fold it into its event's golden record, react. Returns
        'new' | 'duplicate' | 'unparsed'."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if not store_notice(self.conn, n):
                    self.conn.execute("COMMIT")
                    return "duplicate"
                if n.parse_error or not n.ca_type or not n.isin:
                    self.conn.execute("COMMIT")
                    self._notify_unparsed(n)
                    return "unparsed"
                eid, created = link_notice(self.conn, n)
                tr = recompute(self.conn, eid, created)
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self._on_transition(tr, n)
            return "new"

    def _notify_unparsed(self, n: Notice) -> None:
        raw = n.raw if len(n.raw) < 300 else n.raw[:300] + "…"
        self.notifier.send(Notification(
            kind="UNPARSED", severity="warning", title=f"{n.source}: could not interpret notice {n.source_ref}",
            happened=[f"Received {n.received_at}: {raw}"], impact=[f"Not applied. Reason: {n.parse_error}"],
            action_needed=["Open an election workflow for holders (voluntary event)." if "voluntary" in (n.parse_error or "")
                           else "Review the source document; add the security / mapping, or reject the notice."]))

    def _on_transition(self, tr: Transition, n: Notice | None) -> None:
        ev = self.event(tr.event_id)
        src = n.source if n else "ops"
        diff = [f"{k}: {tr.old_golden.get(k)} → {tr.new_golden.get(k)}" for k in tr.amended_fields]
        if tr.was_applied and (tr.new_status == Status.CANCELLED or (tr.terms_changed and tr.new_status == Status.CONFIRMED)):
            why = "cancelled" if tr.new_status == Status.CANCELLED else "amended"
            old_ev = replace(ev, version=max(ev.version - 1, 0), terms={k: v for k, v in tr.old_golden.items()
                                        if k not in ("ex_date", "record_date", "pay_date")})
            self._reverse(ev, f"event {why} by {src} after processing", new_status=tr.new_status, title_ev=old_ev)
            if tr.new_status == Status.CONFIRMED:
                self.notifier.send(Notification(
                    kind="AMENDED", severity="warning", event_id=ev.event_id, title=self._title(ev, f"amended → v{ev.version}"),
                    happened=[f"{src} amended the event after it had been processed."] + diff + tr.warnings,
                    impact=["Previous processing was reversed from the journal; the amended terms are re-applied now."]))
                self.run(only=ev.event_id)
            else:
                self.notifier.send(Notification(
                    kind="CANCELLED", severity="warning", event_id=ev.event_id, title=self._title(ev, "cancelled"),
                    happened=[f"{src} cancelled the event after it had been processed."],
                    impact=["All changes made for this event were reversed."]))
            return
        if tr.new_status == Status.CANCELLED and tr.old_status != Status.CANCELLED:
            self.notifier.send(Notification(kind="CANCELLED", severity="info", event_id=ev.event_id,
                                            title=self._title(ev, "cancelled"),
                                            happened=[f"Cancelled by {src} before processing; nothing to undo."]))
            return
        if tr.new_status == Status.EXCEPTION:
            if tr.old_status == Status.EXCEPTION and not tr.terms_changed and not tr.conflicts:
                return
            happened = [f"{LABELS[ev.type]} for {ev.isin}, {self._dates(ev)}. Sources: {', '.join(tr.sources)}."]
            impact = []
            for c in tr.conflicts:
                impact.append(f"Conflict on '{c['field']}': " + ", ".join(f"{s} says {v}" for s, v in c["values"].items()))
            if tr.missing:
                impact.append(f"Missing required fields: {', '.join(tr.missing)}")
            impact.append("Held: NOT applied to positions, prices or orders.")
            if tr.was_applied:
                impact.append("Previously applied version stays in place until resolved.")
            self.notifier.send(Notification(
                kind="EXCEPTION", severity="critical", event_id=ev.event_id, title=self._title(ev, "needs review"),
                happened=happened, impact=impact,
                action_needed=[f"Resolve: POST /api/events/{ev.event_id}/resolve with the trusted source or terms."]))
            return
        if tr.created:
            if tr.new_status == Status.CONFIRMED:
                status = "confirmed"
                impact = f"Scheduled: {', '.join(f'{PHASE_NAME[p]} on {d}' for p, d in HANDLERS[ev.type].phases(ev))}."
            elif tr.missing:
                status = "terms incomplete"
                impact = (f"Not enough detail to process yet (missing {', '.join(tr.missing)}); waiting for "
                          f"another source such as the custodian MT564 or the scheme document.")
            else:
                status = "awaiting a second source"
                impact = ("Single secondary source: will not be applied until confirmed by a primary source "
                          "or a second vendor.")
            self.notifier.send(Notification(
                kind="ANNOUNCED" if tr.new_status == Status.CONFIRMED else "PENDING", severity="info",
                event_id=ev.event_id, title=self._title(ev, status),
                happened=[f"{src} announced {LABELS[ev.type].lower()} for {ev.isin}: {self._dates(ev)}."],
                impact=[impact]))
            return
        if tr.old_status in (Status.PENDING_CONFIRMATION, Status.EXCEPTION) and tr.new_status == Status.CONFIRMED:
            self.notifier.send(Notification(
                kind="ANNOUNCED", severity="info", event_id=ev.event_id, title=self._title(ev, "confirmed"),
                happened=[f"Confirmed by {src}. Sources: {', '.join(tr.sources)}."] + diff + tr.warnings,
                impact=["Released for processing" + (" (dates already passed: applying now, late)."
                                                      if ev.ex_date and ev.ex_date <= self.today().isoformat() else ".")]))
            return
        if tr.terms_changed:
            self.notifier.send(Notification(
                kind="AMENDED", severity="info", event_id=ev.event_id, title=self._title(ev, f"amended → v{ev.version}"),
                happened=[f"{src} amended the event before processing."] + diff + tr.warnings))

    # ------------------------------------------------------------------ processing
    def run(self, as_of: date | None = None, only: str | None = None) -> list[PhaseResult]:
        as_of = (as_of or self.today()).isoformat()
        results = []
        with self.lock:
            rows = self.repo.rows("SELECT event_id FROM events WHERE status IN (?,?) ORDER BY ex_date, event_id",
                                  Status.CONFIRMED, Status.PARTIALLY_APPLIED)
            for r in rows:
                if only and r["event_id"] != only:
                    continue
                ev = self.event(r["event_id"])
                for phase, due in HANDLERS[ev.type].phases(ev):
                    if phase in ev.phases_done:
                        continue
                    if not due or due > as_of:
                        break
                    res = self.apply_phase(ev, phase, late=due < as_of)
                    results.append(res)
                    if not res.ok:
                        break
                    ev = self.event(ev.event_id)
            if not only:
                self._alert_stuck(as_of)
        return results

    def _alert_stuck(self, as_of: str) -> None:
        stuck = self.repo.rows("SELECT event_id, status FROM events WHERE status IN (?,?) AND ex_date <= ?",
                               Status.PENDING_CONFIRMATION, Status.EXCEPTION, as_of)
        for s in stuck:
            k = f"alert:{s['event_id']}:{s['status']}"
            if self.repo.get_kv(k):
                continue
            self.repo.set_kv(k, as_of)
            ev = self.event(s["event_id"])
            why = "still unconfirmed / incomplete" if s["status"] == Status.PENDING_CONFIRMATION \
                else "still in EXCEPTION"
            self.notifier.send(Notification(
                kind="EXCEPTION", severity="critical", event_id=ev.event_id, title=self._title(ev, "ex-date reached, NOT applied"),
                happened=[f"Ex-date {ev.ex_date} has arrived but the event is {why}."],
                impact=[f"{len(self.repo.positions(ev.isin))} positions, {len(self.repo.open_orders(ev.isin))} open orders "
                        "and the price history are unadjusted and may be wrong until this is resolved."],
                action_needed=["Confirm with the registrar / exchange, or resolve via the API. "
                               "It will be applied (late) automatically once confirmed."]))

    def apply_phase(self, ev: Event, phase: str, dry_run: bool = False, late: bool = False) -> PhaseResult:
        handler = HANDLERS[ev.type]
        rec = Recorder(self.conn)
        run_id = uuid.uuid4().hex[:10]
        res = PhaseResult(ev.event_id, phase, ok=False, dry_run=dry_run)
        t0 = time.perf_counter()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            handler.plan(rec, self.repo, ev, phase)
            t1 = time.perf_counter()
            checks = handler.verify(rec, self.repo, ev, phase)
            t2 = time.perf_counter()
            res.checks = [asdict(c) for c in checks]
            res.n_changes = rec.n_changes
            res.impacts = rec.impact_report()
            if dry_run:
                res.changes = [c.to_dict() for c in rec.changes[:500]]     # a sample, for preview
            failed = [c for c in checks if not c.passed]
            if failed:
                res.error = "verification failed: " + "; ".join(c.name for c in failed)
            if dry_run or failed:
                self.conn.execute("ROLLBACK")
            else:
                ts = now_iso()
                dumps = json.dumps
                self.conn.executemany(
                    """INSERT INTO journal(event_id, event_version, run_id, phase, op, tbl, key, field, before, after,
                       row, reason, at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    [(ev.event_id, ev.version, run_id, phase, c.op, c.tbl, dumps(c.key), c.field,
                      c.before, c.after, dumps(c.row) if c.row else None, c.reason, ts) for c in rec.changes])
                done = ev.phases_done + [phase]
                all_phases = [p for p, _ in handler.phases(ev)]
                status = Status.COMPLETED if all(p in done for p in all_phases) else Status.PARTIALLY_APPLIED
                self.conn.execute("UPDATE events SET phases_done=?, status=?, updated_at=? WHERE event_id=?",
                                  (json.dumps(done), status, ts, ev.event_id))
                self.conn.execute("COMMIT")
                res.ok = True
            t3 = time.perf_counter()
            res.timings_ms = {"plan_apply": round((t1 - t0) * 1e3, 2), "verify": round((t2 - t1) * 1e3, 2),
                              "journal_commit": round((t3 - t2) * 1e3, 2), "total": round((t3 - t0) * 1e3, 2)}
            if not dry_run:
                self.conn.execute(
                    "INSERT INTO phase_runs(event_id, phase, ok, n_changes, plan_ms, verify_ms, commit_ms, total_ms, at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (ev.event_id, phase, int(res.ok), res.n_changes, *res.timings_ms.values(), now_iso()))
        except (PlanError, StaleStateError, ValueError, KeyError, ArithmeticError) as exc:
            self.conn.execute("ROLLBACK")
            res.error = f"{type(exc).__name__}: {exc}"
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        if dry_run:
            res.ok = res.error is None
            return res
        if res.ok:
            self._notify_applied(ev, phase, rec, res, late, run_id)
        else:
            self.conn.execute("UPDATE events SET status=?, updated_at=? WHERE event_id=?",
                              (Status.EXCEPTION, now_iso(), ev.event_id))
            self.repo.set_kv(f"alert:{ev.event_id}:{Status.EXCEPTION.value}", self.today().isoformat())  # already alerted
            self.notifier.send(Notification(
                kind="EXCEPTION", severity="critical", event_id=ev.event_id,
                title=self._title(ev, f"{PHASE_NAME[phase]} FAILED, rolled back"),
                happened=[f"{LABELS[ev.type]} for {ev.isin} ({self._dates(ev)})."],
                impact=[res.error or "unknown error", "Nothing was changed (transaction rolled back)."],
                checks=res.checks,
                action_needed=["Fix the reference data (price / security master) or the event terms, then resolve."]))
        return res

    def _notify_applied(self, ev: Event, phase: str, rec: Recorder, res: PhaseResult, late: bool, run_id: str) -> None:
        sec = self.repo.security(ev.isin) or {}
        sym, head = self.describe(ev)
        flags = [f["text"] for f in ev.flags if f.get("type") == "warning"]
        happened = [f"{sec.get('name', ev.isin)} ({ev.isin}): {head}.",
                    f"{self._dates(ev)}. Golden record v{ev.version} from {', '.join(self._sources(ev))}."]
        happened += [f"Note: {w}" for w in flags]
        if late:
            due = dict(HANDLERS[ev.type].phases(ev))[phase]
            happened.append(f"Applied LATE: was due {due}, processed {self.today()}.")
        impact = [f"{n:,} {FRIENDLY.get(t, t)}{'s' if n != 1 else ''}" for t, n in rec.touched().items()]
        self.notifier.send(Notification(
            kind="APPLIED", severity="warning" if late or flags else "info", event_id=ev.event_id,
            title=self._title(ev, PHASE_NAME[phase] + f" ({rec.n_changes:,} changes in "
                                                      f"{res.timings_ms.get('total', 0):,.0f} ms, run {run_id})"),
            happened=happened, impact=["Touched: " + ", ".join(impact) if impact else "No holdings affected.",
                                       "Latency: " + ", ".join(f"{k} {v:,.1f} ms" for k, v in res.timings_ms.items())],
            fixed=res.impacts, checks=res.checks))

    # ------------------------------------------------------------------ reversal / resolution
    def _reverse(self, ev: Event, reason: str, new_status: str, title_ev: Event | None = None) -> list[str]:
        rows = self.repo.rows("SELECT * FROM journal WHERE event_id=? AND reversed_by IS NULL ORDER BY id DESC",
                              ev.event_id)
        run_id = "rev-" + uuid.uuid4().hex[:8]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            warnings = reverse_changes(self.conn, rows)
            self.conn.execute("UPDATE journal SET reversed_by=? WHERE event_id=? AND reversed_by IS NULL",
                              (run_id, ev.event_id))
            self.conn.execute("UPDATE events SET phases_done='[]', status=?, updated_at=? WHERE event_id=?",
                              (new_status, now_iso(), ev.event_id))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["tbl"]] = counts.get(r["tbl"], 0) + 1
        self.notifier.send(Notification(
            kind="REVERSED", severity="warning", event_id=ev.event_id,
            title=self._title(title_ev or ev, f"v{(title_ev or ev).version} reversed ({run_id})"),
            happened=[reason],
            impact=[f"Undid {len(rows)} journaled changes: " + ", ".join(f"{n} on {t}" for t, n in counts.items())],
            fixed={"Reversal warnings": warnings} if warnings else {},
            ))
        return warnings

    def reverse(self, event_id: str, reason: str = "manual reversal") -> list[str]:
        with self.lock:
            ev = self.event(event_id)
            if not ev.phases_done:
                raise ValueError("event has not been applied")
            w = self._reverse(ev, reason, new_status=Status.EXCEPTION)
            flags = ev.flags + [{"type": "warning", "text": f"manually reversed: {reason}"}]
            self.conn.execute("UPDATE events SET flags=?, resolution=? WHERE event_id=?",
                              (json.dumps(flags), json.dumps({"hold": True, "note": reason}), event_id))
            return w

    def resolve(self, event_id: str, source: str | None = None, terms: dict | None = None,
                note: str = "") -> Transition:
        """Ops decision for an EXCEPTION: trust `source`, and/or set field values explicitly."""
        with self.lock:
            res = {"source": source, "terms": terms or {}, "note": note, "at": now_iso()}
            self.conn.execute("UPDATE events SET resolution=? WHERE event_id=?", (json.dumps(res), event_id))
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                tr = recompute(self.conn, event_id)
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self._on_transition(tr, None)
            self.run(only=event_id)
            return tr

    def preview(self, event_id: str) -> list[PhaseResult]:
        """Dry run: what would every pending phase change? Nothing is written."""
        with self.lock:
            ev = self.event(event_id)
            return [self.apply_phase(ev, p, dry_run=True) for p, _ in HANDLERS[ev.type].phases(ev)
                    if p not in ev.phases_done][:1]
