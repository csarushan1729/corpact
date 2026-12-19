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
from .describe import source_name
from .models import LABELS, REQUIRED_TERMS, CAType, Event, Notice, Status
from .money import D
from .notify import Notification, Notifier

PHASE_NAME = {"EX": "ex-date processing", "PAY": "payment"}

# What may be applied automatically and what a person must approve first. Stored in kv
# ("policy"), editable from the desk. An Engine without a policy applies everything (unit tests).
DEFAULT_POLICY = {
    "enabled": True,
    "structural": ["MERGER", "SPIN_OFF", "RIGHTS_ISSUE", "REVERSE_SPLIT", "DELISTING", "STOCK_DIVIDEND"],
    "special_dividends": True,          # special dividends always need sign-off
    "max_dividend_yield_pct": 5,        # dividend bigger than this % of the last price needs sign-off
    "late_days": 1,                     # ex-date passed more than N days ago: prices already moved
    "max_auto_value": 5_000_000,        # holdings affected worth more than ₹ this need sign-off
}
STRUCTURAL_WORDS = {"MERGER": "a merger", "SPIN_OFF": "a demerger", "RIGHTS_ISSUE": "a rights issue",
                    "REVERSE_SPLIT": "a share consolidation", "DELISTING": "a delisting",
                    "STOCK_DIVIDEND": "a stock dividend", "BONUS_ISSUE": "a bonus issue", "STOCK_SPLIT": "a stock split",
                    "CASH_DIVIDEND": "a cash dividend", "SYMBOL_CHANGE": "a ticker change"}


def _inr_big(v: float) -> str:
    """Indian style: ₹53.8 lakh, ₹19.59 crore."""
    if v >= 1e7:
        return f"₹{v / 1e7:,.2f} crore"
    return f"₹{v / 1e5:,.1f} lakh".replace(".0 lakh", " lakh")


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
    rows: dict = field(default_factory=dict)          # structured before → after (preview only)


class Engine:
    def __init__(self, conn: sqlite3.Connection, sources=None, notifier: Notifier | None = None):
        self.conn = conn
        self.repo = Repo(conn)
        self.sources = sources or []
        self.notifier = notifier or Notifier(conn)
        self.notifier.clock = lambda: self.today().isoformat()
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
        sym = self.display(ev)[1]
        if any(f.get("type") == "conflict" for f in ev.flags):
            return sym, ev.label.lower() + " (conflicting terms)"
        if any(ev.terms.get(k) is None for k in REQUIRED_TERMS[ev.type]):
            return sym, ev.label.lower()
        try:
            head = HANDLERS[ev.type].headline(ev, self.repo)
        except Exception:                                  # noqa: BLE001 - incomplete terms
            head = ev.label
        return sym, head

    def display(self, ev: Event) -> tuple[str, str]:
        """(name, ticker) from the security master, else from the source's own notice."""
        sec = self.repo.security(ev.isin) or {}
        if sec:
            return sec.get("name") or sec.get("symbol") or ev.isin, sec.get("symbol") or ev.isin
        n = self.repo.one("SELECT symbol FROM notices WHERE event_id=? AND symbol IS NOT NULL ORDER BY received_at DESC "
                          "LIMIT 1", ev.event_id)
        sym = (n or {}).get("symbol")
        return (sym or ev.isin), (sym or ev.isin)

    def who(self, ev: Event) -> tuple[str, str]:
        """(company, action) in plain words, e.g. ("Reliance Industries Ltd", "bonus 1:1")."""
        return self.display(ev)[0], self.describe(ev)[1]

    def _title(self, ev: Event, suffix: str = "") -> str:
        sym, head = self.describe(ev)
        return f"{sym} · {head}" + (f" · {suffix}" if suffix else "")

    def _dates(self, ev: Event) -> str:
        parts = [f"ex-date {self._d(ev.ex_date)}"]
        if ev.record_date and ev.record_date != ev.ex_date:
            parts.append(f"record date {self._d(ev.record_date)}")
        if ev.pay_date and ev.pay_date != ev.ex_date:
            parts.append(f"payment {self._d(ev.pay_date)}")
        elif ev.ca_type == "CASH_DIVIDEND" and ev.pay_estimated:
            parts.append(f"payment date not published (expected by {self._d(ev.expected_pay_date)})")
        return ", ".join(parts)

    def _sources(self, ev: Event) -> list[str]:
        return [r["source"] for r in self.repo.rows(
            "SELECT DISTINCT source FROM notices WHERE event_id=? ORDER BY source", ev.event_id)]

    # ------------------------------------------------------------------ ingestion
    def ingest(self, as_of: date | None = None) -> dict:
        as_of = as_of or self.today()
        stats = {"new": 0, "duplicate": 0, "skipped_non_ca": 0, "unparsed": 0, "events_touched": 0,
                 "source_errors": {}}
        for src in self.sources:
            t0 = time.perf_counter()
            res = src.fetch(as_of, self.repo.isin_for_symbol)
            self._source_state(src.name, res.errors, (time.perf_counter() - t0) * 1e3, len(res.notices))
            if res.errors:
                stats["source_errors"][src.name] = res.errors
            stats["skipped_non_ca"] += len(res.skipped)
            for n in sorted(res.notices, key=lambda x: x.received_at):
                outcome = self.submit(n)
                stats[outcome] = stats.get(outcome, 0) + 1
                if outcome == "new":
                    stats["events_touched"] += 1
        return stats

    def _source_state(self, name: str, errors: list, ms: float, n: int) -> None:
        """Track each source's up/down state; alert once when it goes down and once on recovery."""
        key = f"source:{name}"
        prev = json.loads(self.repo.get_kv(key, "{}"))
        state = "DOWN" if errors else "UP"
        info = {"state": state, "last_poll": now_iso(), "poll_ms": round(ms, 1), "notices": n,
                "last_error": errors[0] if errors else prev.get("last_error"),
                "last_ok": now_iso() if not errors else prev.get("last_ok"),
                "consecutive_failures": (prev.get("consecutive_failures", 0) + 1) if errors else 0}
        self.repo.set_kv(key, json.dumps(info))
        if prev.get("state", "UP") != state:
            if state == "DOWN":
                self.notifier.send(Notification(
                    kind="SOURCE_DOWN", severity="critical", title=f"{name} unreachable",
                    summary=f"{source_name(name)} can't be reached; retrying automatically. Other sources keep working.",
                    happened=[errors[0]],
                    impact=["Announcements from this source are not being received. Events already confirmed by "
                            "other sources still process; events that depend on this source will wait."],
                    action_needed=["Retries with backoff and a circuit breaker are active; check network / IP "
                                   "blocking, or switch the source to replay of its last recording."]))
            elif prev:
                self.notifier.send(Notification(kind="SOURCE_RECOVERED", severity="info",
                                                title=f"{name} reachable again",
                                                summary=f"{source_name(name)} is reachable again.",
                                                happened=[f"Polled in {ms:.0f} ms, {n} notices."]))

    def source_states(self) -> dict:
        return {r["k"][7:]: json.loads(r["v"]) for r in self.repo.rows("SELECT k, v FROM kv WHERE k LIKE 'source:%'")}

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
            summary=(f"{source_name(n.source)} sent a voluntary event ({n.symbol or n.isin}) that needs holder "
                     f"elections, so it was not applied automatically." if "voluntary" in (n.parse_error or "") else
                     f"Couldn't read a notice from {source_name(n.source)}: {n.parse_error}. Nothing was applied."),
            happened=[f"Received {n.received_at}: {raw}"], impact=[f"Not applied. Reason: {n.parse_error}"],
            action_needed=["Open an election workflow for holders (voluntary event)." if "voluntary" in (n.parse_error or "")
                           else "Review the source document; add the security / mapping, or reject the notice."]))

    def _on_transition(self, tr: Transition, n: Notice | None) -> None:
        ev = self.event(tr.event_id)
        if not tr.was_applied and tr.new_status != Status.CANCELLED and self._outside_universe(ev):
            if not ev.phases_done:
                self._mark_not_held(ev)       # nobody here holds it: no message, no decision to ask for
            return
        src = n.source if n else "ops"
        diff = [f"{k}: {tr.old_golden.get(k)} → {tr.new_golden.get(k)}" for k in tr.amended_fields]
        if tr.was_applied and (tr.new_status == Status.CANCELLED or (tr.terms_changed and tr.new_status == Status.CONFIRMED)):
            why = "cancelled" if tr.new_status == Status.CANCELLED else "amended"
            src = src if n is not None else "ops (changed decision)"
            old_ev = replace(ev, version=max(ev.version - 1, 0), terms={k: v for k, v in tr.old_golden.items()
                                        if k not in ("ex_date", "record_date", "pay_date")})
            self._reverse(ev, f"Event {why} by {source_name(src) if n else 'you (changed decision)'} after it was applied",
                          new_status=tr.new_status, title_ev=old_ev)
            if tr.new_status == Status.CONFIRMED:
                self.notifier.send(Notification(
                    kind="AMENDED", severity="warning", event_id=ev.event_id, title=self._title(ev, f"amended → v{ev.version}"),
                    summary=(f"You changed the decision on {self.who(ev)[0]}'s {self.who(ev)[1]} after it was applied: "
                             f"the old version was undone and the new one is applied now." if n is None else
                             f"{source_name(src)} corrected {self.who(ev)[0]}'s {self.who(ev)[1]} after it was applied"
                             + (f" ({self._diff_words(tr)})" if tr.amended_fields else "")
                             + ": the old version was undone and the corrected one is applied now."),
                    happened=[f"{source_name(src) if n else 'You'} amended the event after it had been processed."] + diff + tr.warnings,
                    impact=["Previous processing was reversed from the journal; the amended terms are re-applied now."]))
                self.run(only=ev.event_id)
            else:
                self.notifier.send(Notification(
                    kind="CANCELLED", severity="warning", event_id=ev.event_id, title=self._title(ev, "cancelled"),
                    summary=f"{source_name(src)} cancelled {self.who(ev)[0]}'s {self.who(ev)[1]} after it was applied; "
                            f"every change was undone.",
                    happened=[f"{src} cancelled the event after it had been processed."],
                    impact=["All changes made for this event were reversed."]))
            return
        if tr.new_status == Status.CANCELLED and tr.old_status != Status.CANCELLED:
            self.notifier.send(Notification(kind="CANCELLED", severity="info", event_id=ev.event_id,
                                            title=self._title(ev, "cancelled"),
                                            summary=f"{source_name(src)} cancelled {self.who(ev)[0]}'s "
                                                    f"{self.who(ev)[1]} before it applied. Nothing to undo.",
                                            happened=[f"Cancelled by {src} before processing; nothing to undo."]))
            return
        if tr.new_status == Status.EXCEPTION:
            if tr.old_status == Status.EXCEPTION and not tr.terms_changed and not tr.conflicts:
                return
            happened = [f"{LABELS[ev.type]} for {self.who(ev)[0]}, ex-date {self._d(ev.ex_date)}. "
                        f"Reported by {' and '.join(source_name(x) for x in tr.sources)}."]
            impact = []
            for c in tr.conflicts:
                impact.append(f"They disagree on the {c['field'].replace('_', ' ')}: "
                              + "; ".join(f"{source_name(s_)} says {self._val(c['field'], v)}" for s_, v in c["values"].items()) + ".")
            if tr.missing:
                impact.append(f"Missing: {', '.join(tr.missing)}.")
            impact.append("On hold: holdings, prices and orders are not touched until this is resolved.")
            if tr.was_applied:
                impact.append("The version applied earlier stays in place until then.")
            co, act = self.who(ev)
            if tr.conflicts:
                c = tr.conflicts[0]
                says = " and ".join(f"{source_name(s_)} says {self._val(c['field'], v)}" for s_, v in c["values"].items())
                summ = f"Sources disagree on {co}'s {LABELS[ev.type].lower()}: {says}. Nothing is applied until you decide."
            else:
                summ = f"{co}'s {LABELS[ev.type].lower()} is missing {', '.join(tr.missing)}; it is on hold."
            self.notifier.send(Notification(
                kind="EXCEPTION", severity="critical", event_id=ev.event_id, title=self._title(ev, "needs review"),
                summary=summ, happened=happened, impact=impact,
                action_needed=["Open the event and choose which source is correct (or enter the right value). "
                               "Nothing is applied until you decide."]))
            return
        if tr.new_status == Status.CONFIRMED and not tr.was_applied and self.approval_reasons(ev) \
                and not self._approved(ev):
            return          # the approval request (sent by run) is the announcement for these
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
            co, act = self.who(ev)
            if tr.new_status == Status.CONFIRMED:
                summ = (f"{source_name(src)} announced {co}'s {act}. It is trusted and will apply automatically on "
                        f"{self._d(ev.ex_date)}." if (ev.ex_date or "") > self.today().isoformat() else
                        f"{source_name(src)} announced {co}'s {act}. It is trusted, and its ex-date "
                        f"({self._d(ev.ex_date)}) has passed, so it is processed now.")
            elif tr.missing:
                summ = (f"{source_name(src)} announced a {LABELS[ev.type].lower()} for {co}, without the full terms. "
                        f"Waiting for the details from another source.")
            else:
                summ = (f"{source_name(src)} announced {co}'s {act}. A single data vendor isn't enough on its own, "
                        f"so it waits for confirmation.")
            self.notifier.send(Notification(
                kind="ANNOUNCED" if tr.new_status == Status.CONFIRMED else "PENDING", severity="info",
                event_id=ev.event_id, title=self._title(ev, status), summary=summ,
                happened=[f"{source_name(src)} announced a {LABELS[ev.type].lower()} for {self.who(ev)[0]} ({ev.isin}): {self._dates(ev)}."],
                impact=[impact]))
            return
        if tr.old_status == Status.ON_HOLD and tr.new_status == Status.CONFIRMED:
            self.notifier.send(Notification(
                kind="RESUMED", severity="info", event_id=ev.event_id, title=self._title(ev, "hold lifted"),
                summary=f"You re-applied {self.who(ev)[0]}'s {self.who(ev)[1]}.",
                happened=[f"A person released the manual hold ({(ev.resolution or {}).get('note') or 'no note'})."],
                impact=["Re-applying now from the current golden record; a fresh APPLIED message follows."]))
            return
        if tr.new_status == Status.ON_HOLD:
            return
        if tr.old_status in (Status.PENDING_CONFIRMATION, Status.EXCEPTION) and tr.new_status == Status.CONFIRMED:
            if n is None:
                happened = [self._decision_text(ev)] + diff
                title = self._title(ev, "decision recorded")
            else:
                happened = [f"Confirmed by {source_name(src)}. Reported by {' and '.join(source_name(x) for x in tr.sources)}."] + diff
                title = self._title(ev, "confirmed")
            co, act = self.who(ev)
            summ = (f"Decision recorded: {co}'s {act} uses {source_name((ev.resolution or {}).get('source') or '')}'s "
                    f"values. {self._when_text(ev)}" if n is None else
                    f"{source_name(src)} confirmed {co}'s {act}. {self._when_text(ev)}")
            self.notifier.send(Notification(
                kind="ANNOUNCED", severity="info", event_id=ev.event_id, title=title, summary=summ,
                happened=happened, impact=[self._when_text(ev)]))
            return
        if tr.terms_changed:
            self.notifier.send(Notification(
                kind="AMENDED", severity="info", event_id=ev.event_id,
                title=self._title(ev, "decision changed" if n is None else f"amended → v{ev.version}"),
                summary=(f"Decision changed: {self.who(ev)[0]}'s {self.who(ev)[1]} now uses "
                         f"{source_name((ev.resolution or {}).get('source') or '')}'s values. {self._when_text(ev)}"
                         if n is None else
                         f"{source_name(src)} corrected {self.who(ev)[0]}'s {LABELS[ev.type].lower()}"
                         + (f" ({self._diff_words(tr)})" if tr.amended_fields else "") + f". {self._when_text(ev)}"),
                happened=([self._decision_text(ev)] if n is None else [f"{src} amended the event before processing."])
                + diff + ([] if n is None else tr.warnings),
                impact=[self._when_text(ev)]))

    @staticmethod
    def _d(iso: str | None) -> str:
        if not iso:
            return "—"
        d = date.fromisoformat(iso)
        return f"{d.day} {d:%b %Y}"                      # portable (no %-d on Windows)

    @staticmethod
    def _val(field: str, v) -> str:
        return f"₹{v}" if field in ("amount", "subscription_price", "cash_per_share", "child_ref_price") else str(v)

    def _diff_words(self, tr) -> str:
        names = {"amount": "amount", "ex_date": "ex-date", "pay_date": "payment date", "record_date": "record date"}
        return "; ".join(f"{names.get(k, k.replace('_', ' '))} {self._val(k, tr.old_golden.get(k))} → "
                         f"{self._val(k, tr.new_golden.get(k))}" for k in tr.amended_fields)

    def _decision_text(self, ev: Event) -> str:
        r = ev.resolution or {}
        what = f"use {r['source']}'s values" if r.get("source") else \
            "use " + ", ".join(f"{k}={v}" for k, v in (r.get("terms") or {}).items()) if r.get("terms") else "confirm"
        return f"Ops decided to {what}" + (f" — note: \"{r['note']}\"" if r.get("note") else "") + "."

    def _when_text(self, ev: Event) -> str:
        today = self.today().isoformat()
        phases = HANDLERS[ev.type].phases(ev)
        todo = [(p, d) for p, d in phases if p not in ev.phases_done]
        if not todo:
            return "Already fully applied."
        p, d = todo[0]
        if d and d <= today:
            return f"Its {PHASE_NAME[p]} date ({self._d(d)}) has arrived, so it applies now."
        more = f", then {PHASE_NAME[todo[1][0]]} on {self._d(todo[1][1])}" if len(todo) > 1 else ""
        return f"Nothing changes yet: {PHASE_NAME[p]} runs automatically on {self._d(d)}{more}."

    # ------------------------------------------------------------------ processing
    def run(self, as_of: date | None = None, only: str | None = None) -> list[PhaseResult]:
        as_of = (as_of or self.today()).isoformat()
        results = []
        with self.lock:
            for r in self.repo.rows("SELECT event_id FROM events WHERE status IN (?,?) AND phases_done='[]'",
                                    Status.PENDING_CONFIRMATION, Status.EXCEPTION):
                if (only is None or r["event_id"] == only) and self._outside_universe(self.event(r["event_id"])):
                    self._mark_not_held(self.event(r["event_id"]))      # unconfirmed or disputed, but nobody holds it
            rows = self.repo.rows("SELECT event_id FROM events WHERE status IN (?,?) ORDER BY ex_date, event_id",
                                  Status.CONFIRMED, Status.PARTIALLY_APPLIED)
            for r in rows:
                if only and r["event_id"] != only:
                    continue
                ev = self.event(r["event_id"])
                if not ev.phases_done:
                    if self._outside_universe(ev):
                        self._mark_not_held(ev)
                        continue
                    if self._needs_approval(ev, as_of):
                        continue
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

    # ------------------------------------------------------------------ approval policy
    def policy(self) -> dict | None:
        v = self.repo.get_kv("policy")
        return json.loads(v) if v else None

    def set_policy(self, changes: dict) -> dict:
        cur = self.policy() or dict(DEFAULT_POLICY)
        for k, v in changes.items():
            if k not in DEFAULT_POLICY:
                raise ValueError(f"unknown rule {k}")
            if k == "structural" and not set(v) <= {t.value for t in CAType}:
                raise ValueError("unknown corporate action type in structural")
            cur[k] = v
        self.repo.set_kv("policy", json.dumps(cur))
        return cur

    def exposure(self, ev: Event) -> float:
        """Market value of all holdings in the security, at the latest close."""
        q = self.repo.one("SELECT COALESCE(sum(CAST(quantity AS REAL)), 0) q FROM positions WHERE isin=?", ev.isin)["q"]
        pc = self.repo.one("SELECT close FROM prices WHERE isin=? ORDER BY date DESC LIMIT 1", ev.isin)
        return float(q) * float(pc["close"]) if pc else 0.0

    def approval_reasons(self, ev: Event, as_of: str | None = None) -> list[str]:
        pol = self.policy()
        if not pol or not pol.get("enabled"):
            return []
        as_of = as_of or self.today().isoformat()
        out = []
        if ev.ca_type in pol.get("structural", []):
            out.append(f"it is {STRUCTURAL_WORDS.get(ev.ca_type, 'a structural action')}, which changes what holders own")
        if ev.type == CAType.CASH_DIVIDEND:
            if pol.get("special_dividends") and str(ev.terms.get("special", "")).lower() in ("1", "true"):
                out.append("it is a special dividend")
            pc = self.repo.prev_close(ev.isin, ev.ex_date or as_of)
            if pc and ev.terms.get("amount") and pc[1] > 0:
                y = float(D(ev.terms["amount"]) / pc[1] * 100)
                if y > pol.get("max_dividend_yield_pct", 100):
                    out.append(f"the dividend is {y:.1f}% of the share price (limit {pol['max_dividend_yield_pct']}%)")
        if ev.ex_date and pol.get("late_days") is not None:
            late = (date.fromisoformat(as_of) - date.fromisoformat(ev.ex_date)).days
            if late > pol["late_days"]:
                out.append(f"its ex-date was {late} days ago, so prices have already moved")
        val = self.exposure(ev)
        if val > pol.get("max_auto_value", float("inf")):
            out.append(f"it affects holdings worth {_inr_big(val)} (limit {_inr_big(pol['max_auto_value'])})")
        return out

    def _approved(self, ev: Event) -> bool:
        a = (ev.resolution or {}).get("approved")
        return bool(a) and a.get("version") == ev.version

    def _needs_approval(self, ev: Event, as_of: str) -> bool:
        reasons = self.approval_reasons(ev, as_of)
        if not reasons or self._approved(ev):
            return False
        self.conn.execute("UPDATE events SET status=?, updated_at=? WHERE event_id=?",
                          (Status.AWAITING_APPROVAL, now_iso(), ev.event_id))
        key = f"approval:{ev.event_id}:v{ev.version}"
        if not self.repo.get_kv(key):
            self.repo.set_kv(key, as_of)
            co, act = self.who(ev)
            again = (ev.resolution or {}).get("approved")
            n = self.repo.one("SELECT source FROM notices WHERE event_id=? ORDER BY received_at DESC LIMIT 1", ev.event_id)
            when = (f"before it is applied on {self._d(ev.ex_date)}" if (ev.ex_date or "") > as_of
                    else "before it is applied")
            self.notifier.send(Notification(
                kind="APPROVAL", severity="warning", event_id=ev.event_id, title=self._title(ev, "needs approval"),
                summary=(f"{co}'s {act} was corrected, so it needs your approval again {when}." if again else
                         f"{source_name(n['source']) if n else 'A source'} announced {co}'s {act}. "
                         f"It needs your approval {when}, because {reasons[0]}."),
                happened=[f"{LABELS[ev.type]} for {co}: {self._dates(ev)}."],
                impact=[f"Waiting for approval because {r}." for r in reasons] +
                       ["Nothing is changed until someone approves it."],
                action_needed=["Open it, check the preview of what will change, then approve or reject."]))
        return True

    def approve(self, event_id: str, note: str = "", by: str = "ops") -> str:
        with self.lock:
            ev = self.event(event_id)
            if ev.status not in (Status.AWAITING_APPROVAL, Status.ON_HOLD):
                raise ValueError(f"nothing to approve: it is {ev.status}")
            res = {k: v for k, v in (ev.resolution or {}).items() if k not in ("hold", "rejected")}
            res["approved"] = {"version": ev.version, "note": note, "by": by, "at": now_iso()}
            self.conn.execute("UPDATE events SET status=?, resolution=?, updated_at=? WHERE event_id=?",
                              (Status.CONFIRMED, json.dumps(res), now_iso(), event_id))
            ev = self.event(event_id)
            co, act = self.who(ev)
            self.notifier.send(Notification(
                kind="APPROVED", severity="info", event_id=event_id, title=self._title(ev, "approved"),
                summary=f"You approved {co}'s {act}" + (f" (“{note}”)" if note else "") + f". {self._when_text(ev)}",
                happened=[f"Approved by {by}" + (f": {note}" if note else ".")]))
            self.run(only=event_id)
            return self.event(event_id).status

    def reject(self, event_id: str, note: str = "", by: str = "ops") -> str:
        with self.lock:
            ev = self.event(event_id)
            if ev.status != Status.AWAITING_APPROVAL:
                raise ValueError(f"nothing to reject: it is {ev.status}")
            keep = {k: v for k, v in (ev.resolution or {}).items() if k in ("source", "terms")}
            self.conn.execute("UPDATE events SET status=?, resolution=?, updated_at=? WHERE event_id=?",
                              (Status.ON_HOLD, json.dumps({**keep, "hold": True, "rejected": True, "note": note,
                                                           "by": by}), now_iso(), event_id))
            co, act = self.who(ev)
            self.notifier.send(Notification(
                kind="REJECTED", severity="warning", event_id=event_id, title=self._title(ev, "rejected"),
                summary=f"You rejected {co}'s {act}" + (f" (“{note}”)" if note else "") +
                        ". It will not be applied; you can still approve it later.",
                happened=[f"Rejected by {by}" + (f": {note}" if note else ".")]))
            return Status.ON_HOLD

    def _outside_universe(self, ev: Event) -> bool:
        """An exchange feed covers every listed company; a book holds a few. If nobody here holds
        the security or has an open order in it, there is nothing to change: it is recorded under
        "Not in our books" instead of filling the desk. (Loading a new book re-checks every action.)"""
        held = self.repo.one("SELECT (SELECT count(*) FROM positions WHERE isin=?) + "
                             "(SELECT count(*) FROM orders WHERE isin=? AND status='OPEN') n", ev.isin, ev.isin)["n"]
        return held == 0

    def _mark_not_held(self, ev: Event) -> None:
        """Silent on purpose: the exchanges list hundreds of actions a window, and a message for each
        one nobody holds would bury the ones that matter. They are listed under "Not in our books"."""
        self.conn.execute("UPDATE events SET status=?, updated_at=? WHERE event_id=?",
                          (Status.NOT_HELD, now_iso(), ev.event_id))

    # ------------------------------------------------------------------ loading someone's own book
    def load_book(self, book, book_date: str, as_of: date | None = None, label: str = "your holdings") -> dict:
        """Replace the book with `book` (corpact.book.Book, already validated) as of `book_date`, then
        recalculate every corporate action against it.

        1. Everything applied to the previous book is undone, newest change first, from the journal,
           so securities, prices and cash are back to their state before any action.
        2. Accounts, holdings, open orders, cash and entitlements are replaced by the new book.
        3. Every action is reconciled again. Decisions about which source to trust are kept (they are
           about the data); approvals and holds are cleared (they were given for a different book).
        4. Everything due by today is applied to the new book; the approval rules run as usual."""
        if book.errors:
            raise ValueError("book has errors")
        with self.lock:
            last_id = self.repo.one("SELECT COALESCE(max(id), 0) n FROM notifications")["n"]
            rows = self.repo.rows("SELECT * FROM journal WHERE reversed_by IS NULL ORDER BY id DESC")
            undone = {r["event_id"] for r in rows}
            disputes: list = []
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                reverse_changes(self.conn, rows)
                for t in ("journal_bulk", "journal", "phase_runs", "entitlements", "positions", "orders", "cash",
                          "accounts"):
                    self.conn.execute(f"DELETE FROM {t}")
                for a in book.accounts:
                    rate = book.tds.get(a, D(0))
                    self.conn.execute("INSERT INTO accounts(account_id, name, tax_rate) VALUES(?,?,?)",
                                      (a, a, str(rate.normalize()) if rate else "0"))
                    self.conn.execute("INSERT INTO cash(account_id, currency, balance) VALUES(?, 'INR', '0')", (a,))
                priced = 0
                nxt = (date.fromisoformat(book_date).toordinal() + 1)
                for h in book.holdings:
                    cost = h.avg_cost
                    if cost is None:
                        pc = self.repo.prev_close(h.isin, date.fromordinal(nxt).isoformat()) or \
                            self.repo.prev_close(h.isin, "9999-12-31")
                        cost = pc[1] if pc else D(0)
                        priced += 1
                    self.conn.execute("INSERT INTO positions(account_id, isin, quantity, cost_basis) VALUES(?,?,?,?)",
                                      (h.account, h.isin, str(h.quantity), str((cost * h.quantity).quantize(D("0.01")))))
                for e in self.repo.rows("SELECT event_id, resolution FROM events WHERE status != ?", Status.CANCELLED):
                    res = json.loads(e["resolution"]) if e["resolution"] else {}
                    keep = {k: v for k, v in res.items() if k in ("source", "terms", "note", "at")
                            and not res.get("hold")} if res.get("source") or res.get("terms") else {}
                    self.conn.execute("UPDATE events SET phases_done='[]', resolution=?, status=?, updated_at=? "
                                      "WHERE event_id=?", (json.dumps(keep) if keep else None,
                                                           Status.PENDING_CONFIRMATION, now_iso(), e["event_id"]))
                    tr = recompute(self.conn, e["event_id"])
                    if tr.new_status == Status.EXCEPTION:
                        disputes.append(tr)
                self.repo.set_kv("book", json.dumps({"label": label, "loaded_at": now_iso(), "as_of": book_date,
                                                     "accounts": len(book.accounts), "holdings": len(book.holdings)}))
                self.repo.set_kv("feed_from", str(last_id))
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            for k in [r["k"] for r in self.repo.rows("SELECT k FROM kv WHERE k LIKE 'alert:%' OR k LIKE 'approval:%'")]:
                self.conn.execute("DELETE FROM kv WHERE k=?", (k,))
            for tr in disputes:                       # the new feed needs the "sources disagree, decide" messages
                if not self._outside_universe(self.event(tr.event_id)):
                    self._on_transition(tr, None)
            results = self.run(as_of)
            st = {r["status"]: r["n"] for r in self.repo.rows("SELECT status, count(*) n FROM events GROUP BY status")}
            mine = sum(n for s, n in st.items() if s not in (Status.NOT_HELD, Status.CANCELLED))
            done = sum(n for s, n in st.items() if s in (Status.COMPLETED, Status.PARTIALLY_APPLIED))
            parts = [f"{n} {w}" for n, w in ((done, "applied"),
                                             (st.get(Status.AWAITING_APPROVAL, 0), "waiting for your approval"),
                                             (st.get(Status.EXCEPTION, 0), "waiting for your decision"),
                                             (st.get(Status.PENDING_CONFIRMATION, 0), "waiting for confirmation"),
                                             (st.get(Status.CONFIRMED, 0), "scheduled")) if n]
            plural = lambda n, w: f"{n} {w}{'' if n == 1 else 's'}"  # noqa: E731
            summary = (f"Loaded {label}: {plural(len(book.holdings), 'holding')} in "
                       f"{plural(len(book.accounts), 'account')}, held from {self._d(book_date)}. "
                       + (f"{plural(mine, 'corporate action')} affect{'s' if mine == 1 else ''} it: {', '.join(parts)}."
                          if mine else "No corporate action in the window affects it.")
                       + (f" {st[Status.NOT_HELD]} other{'s' if st[Status.NOT_HELD] != 1 else ''} don't concern it."
                          if st.get(Status.NOT_HELD) else ""))
            self.notifier.send(Notification(
                kind="BOOK", severity="info", event_id=None, title="Holdings loaded", summary=summary,
                happened=[f"{label} replaced the previous book ({len(undone)} corporate action"
                          f"{'s' if len(undone) != 1 else ''} undone on the old book first)."],
                impact=[f"{priced} holding{'s' if priced != 1 else ''} had no average cost: valued at the closing price "
                        f"on {self._d(book_date)}." if priced else "Average cost taken from the file."]))
            return {"summary": summary, "statuses": st, "applied": sum(r.ok for r in results),
                    "holdings": len(book.holdings), "accounts": len(book.accounts), "priced_from_close": priced}

    def retry(self, event_id: str) -> str:
        """Re-reconcile and try again after a failure (e.g. a missing price was loaded)."""
        with self.lock:
            ev = self.event(event_id)
            if ev.status != Status.EXCEPTION or any(f.get("type") == "conflict" for f in ev.flags):
                raise ValueError("only a failed corporate action without a disagreement can be retried")
            self.conn.execute("UPDATE events SET status=? WHERE event_id=?", (Status.CONFIRMED, event_id))
            self.conn.execute("DELETE FROM kv WHERE k=?", (f"alert:{event_id}:{Status.EXCEPTION.value}",))
            self.run(only=event_id)
            return self.event(event_id).status

    def _alert_stuck(self, as_of: str) -> None:
        stuck = self.repo.rows("SELECT event_id, status FROM events WHERE status IN (?,?,?) AND ex_date <= ?",
                               Status.PENDING_CONFIRMATION, Status.EXCEPTION, Status.AWAITING_APPROVAL, as_of)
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
                summary=(f"{self.who(ev)[0]}'s {self.who(ev)[1]} reached its ex-date ({self._d(ev.ex_date)}) but "
                         + ("is still unconfirmed" if s["status"] == Status.PENDING_CONFIRMATION else
                            "is still waiting for approval" if s["status"] == Status.AWAITING_APPROVAL else
                            "still needs your decision")
                         + ". Holdings and prices are not adjusted yet."),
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
                from .describe import Describer                              # format before rollback
                res.rows = Describer(self.repo).rows([c.to_dict() for c in rec.changes])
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
                summary=(f"Couldn't apply {self.who(ev)[0]}'s {self.who(ev)[1]}: "
                         f"{(res.error or 'unknown error').split(': ', 1)[-1]}. Nothing was changed; fix the data and try again."),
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
                    f"{self._dates(ev)}. Terms from {' and '.join(source_name(x) for x in self._sources(ev))}."]
        if (ev.resolution or {}).get("source"):
            happened.append(f"Figures chosen by you: {source_name(ev.resolution['source'])}.")
        elif flags:
            happened.append("Where sources differed, the official source's figures were used.")
        if late:
            due = dict(HANDLERS[ev.type].phases(ev))[phase]
            happened.append(f"Applied LATE: was due {due}, processed {self.today()}.")
        touched = rec.touched()
        impact = [f"{n:,} {FRIENDLY.get(t, t)}{'s' if n != 1 else ''}" for t, n in touched.items()]
        co, act = self.who(ev)
        ok = sum(1 for c in res.checks if c["passed"])
        if phase == "PAY":
            paid = self.repo.one("SELECT count(*) n, COALESCE(sum(CAST(net AS REAL)), 0) s FROM entitlements "
                                 "WHERE event_id=? AND status='PAID'", ev.event_id)
            summ = f"Paid {co}'s {act}: ₹{paid['s']:,.2f} credited to {paid['n']} account{'s' if paid['n'] != 1 else ''}."
        else:
            words = {"positions": "holding", "orders": "open order", "entitlements": "dividend entitlement",
                     "cash": "cash balance"}
            parts = [f"{touched[t]:,} {words[t]}{'s' if touched[t] != 1 else ''}"
                     for t in ("positions", "entitlements", "cash", "orders") if t in touched]
            if "price_factors" in touched:
                parts.append("the price history")
            if "securities" in touched:
                parts.append("the security master")
            summ = f"Applied {co}'s {act}: updated " + (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1
                                                          else parts[0] if parts else "nothing (no holders)") + "."
        summ += f" {ok} of {len(res.checks)} checks passed." if res.checks else ""
        if late:
            summ += f" Applied late: it was due {self._d(dict(HANDLERS[ev.type].phases(ev))[phase])}."
        self.notifier.send(Notification(
            kind="APPLIED", severity="warning" if late or flags else "info", event_id=ev.event_id,
            title=self._title(ev, PHASE_NAME[phase]), summary=summ, run_id=run_id,
            meta={"phase": phase, "changes": rec.n_changes, "timings_ms": res.timings_ms, "version": ev.version},
            happened=happened, impact=["Touched: " + ", ".join(impact) if impact else "No holdings affected."],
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
        undone, n_changes = self._describe_reversal(rows)
        if warnings:
            undone["Needs review (state moved on since the event)"] = warnings[:25]
        touched = ", ".join(k.lower() for k in undone if not k.startswith("Needs"))
        co, act = self.who(title_ev or ev)
        if reason.startswith("Undone by a person"):
            summ = f"You undid {co}'s {act}: all {n_changes:,} changes were restored. It stays on hold until you re-apply it."
        else:
            summ = f"Undid {co}'s {act} ({n_changes:,} changes restored) because the event was " + \
                   ("cancelled." if new_status == Status.CANCELLED else "corrected after it was applied.")
        if warnings:
            summ += f" {len(warnings)} item(s) need review: they changed after the event."
        self.notifier.send(Notification(
            kind="REVERSED", severity="warning", event_id=ev.event_id, summary=summ, run_id=run_id,
            title=self._title(title_ev or ev, "undone"),
            happened=[reason, f"Every change this event made was replayed backwards from the journal "
                              f"(version v{(title_ev or ev).version})."],
            impact=[f"Restored {n_changes:,} field-level changes across {touched}.",
                    "Positions, prices, orders and cash are back exactly as they were before the event"
                    + (", except where noted below." if warnings else ".")],
            fixed=undone))
        return warnings

    def _describe_reversal(self, rows: list[dict]) -> tuple[dict, int]:
        """Readable 'what I put back' lines from journal rows (newest first)."""
        sym = lambda isin: (self.repo.security(isin) or {}).get("symbol", isin)  # noqa: E731

        def v(x):
            try:
                d = D(x)
                return f"{int(d):,}" if d == d.to_integral_value() and abs(d) >= 10_000 else x
            except (ValueError, TypeError, ArithmeticError):
                return x
        out: dict[str, list[str]] = {}
        n_total = 0

        def add(cat, line):
            lst = out.setdefault(cat, [])
            if len(lst) < 25:
                lst.append(line)
            elif len(lst) == 25:
                lst.append("… more in the journal")

        for r in rows:
            key = json.loads(r["key"]) if isinstance(r["key"], str) else r["key"]
            row = json.loads(r["row"]) if r.get("row") else {}
            t, f, b, a = r["tbl"], r["field"], r["before"], r["after"]
            if r["op"].startswith("BULK"):
                cnt = row.get("count", 0)
                n_total += cnt
                cat = {"positions": "Positions", "entitlements": "Entitlements", "cash": "Cash",
                       "orders": "Open orders"}.get(t, t)
                if r["op"] == "BULK_INSERT":
                    add(cat, f"{cnt:,} {t} created by the event removed")
                    continue
                samples = self.repo.rows("SELECT k1, k2, before, after FROM journal_bulk WHERE bulk_id=? LIMIT 10",
                                         key["bulk_id"])
                for smp in samples:
                    who = f"{smp['k1']} {sym(smp['k2'])}" if t == "positions" else smp["k1"]
                    add(cat, f"{who}: {f} {v(smp['after'])} → {v(smp['before']) if smp['before'] is not None else '(removed)'}")
                if cnt > len(samples):
                    add(cat, f"… and {cnt - len(samples):,} more {t} rows restored in bulk")
                continue
            n_total += 1
            if t == "positions":
                who = f"{key['account_id']} {sym(key['isin'])}"
                if r["op"] == "SET":
                    add("Positions", f"{who}: {f} {v(a)} → {v(b)}")
                elif r["op"] == "INSERT":
                    add("Positions", f"{who}: position created by the event removed")
                else:
                    add("Positions", f"{who}: position restored ({row.get('quantity')} sh)")
            elif t == "orders":
                add("Open orders", f"{key['order_id']}: {f} {a} → {b}")
            elif t == "price_factors":
                add("Price history", f"{sym(key['isin'])}: adjustment ×{float(row.get('factor', 1)):.6f} for ex-date "
                                     f"{key['ex_date']} removed; history back to raw prices")
            elif t == "cash":
                add("Cash", f"{key['account_id']} {key['currency']}: balance {v(a)} → {v(b)}")
            elif t == "securities":
                if r["op"] == "INSERT":
                    add("Security master", f"{row.get('symbol')} ({key['isin']}) created by the event removed")
                else:
                    add("Security master", f"{sym(key['isin'])}: {f.replace('_', ' ')} {v(a)} → {v(b)}")
            elif t == "entitlements":
                add("Entitlements", f"{key['account_id']}: entitlement " +
                    ("removed" if r["op"] == "INSERT" else f"{f} {a} → {b}"))
            elif t == "symbol_history":
                add("Security master", f"old symbol record {key['symbol']} removed")
        return out, n_total

    def reverse(self, event_id: str, reason: str = "manual reversal") -> list[str]:
        with self.lock:
            ev = self.event(event_id)
            if not ev.phases_done:
                raise ValueError("event has not been applied")
            keep = {k: v for k, v in (ev.resolution or {}).items() if k in ("source", "terms")}
            self.conn.execute("UPDATE events SET resolution=? WHERE event_id=?",
                              (json.dumps({**keep, "hold": True, "note": reason}), event_id))
            w = self._reverse(ev, f"Undone by a person: {reason}", new_status=Status.ON_HOLD)
            flags = [f for f in ev.flags if "manually reversed" not in f.get("text", "")] + \
                [{"type": "warning", "text": f"manually reversed: {reason}"}]
            self.conn.execute("UPDATE events SET flags=? WHERE event_id=?", (json.dumps(flags), event_id))
            return w

    def reapply(self, event_id: str, note: str = "re-applied after manual undo") -> Transition:
        """Lift a manual hold: the event is reconciled again and applied if due."""
        with self.lock:
            ev = self.event(event_id)
            if ev.status != Status.ON_HOLD:
                raise ValueError(f"event is {ev.status}, not ON_HOLD")
            prev = ev.resolution or {}
            return self.resolve(event_id, source=prev.get("source"), terms=prev.get("terms"), note=note)

    def resolve(self, event_id: str, source: str | None = None, terms: dict | None = None,
                note: str = "") -> Transition:
        """Ops decision for an EXCEPTION: trust `source`, and/or set field values explicitly."""
        with self.lock:
            prev = (self.event(event_id).resolution or {})
            res = {"source": source, "terms": terms or {}, "note": note, "at": now_iso()}
            if prev.get("approved"):
                res["approved"] = prev["approved"]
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
