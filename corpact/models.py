"""Domain vocabulary: corporate action types, event states, notices."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum


class CAType(str, Enum):
    CASH_DIVIDEND = "CASH_DIVIDEND"
    STOCK_DIVIDEND = "STOCK_DIVIDEND"
    BONUS_ISSUE = "BONUS_ISSUE"
    STOCK_SPLIT = "STOCK_SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    RIGHTS_ISSUE = "RIGHTS_ISSUE"
    SPIN_OFF = "SPIN_OFF"
    MERGER = "MERGER"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    DELISTING = "DELISTING"


LABELS = {
    CAType.CASH_DIVIDEND: "Cash dividend",
    CAType.STOCK_DIVIDEND: "Stock dividend",
    CAType.BONUS_ISSUE: "Bonus issue",
    CAType.STOCK_SPLIT: "Stock split",
    CAType.REVERSE_SPLIT: "Reverse split / consolidation",
    CAType.RIGHTS_ISSUE: "Rights issue",
    CAType.SPIN_OFF: "Spin-off / demerger",
    CAType.MERGER: "Merger / amalgamation",
    CAType.SYMBOL_CHANGE: "Symbol / name change",
    CAType.DELISTING: "Delisting",
}


class Status(str, Enum):
    PENDING_CONFIRMATION = "PENDING_CONFIRMATION"  # one low-trust source only
    CONFIRMED = "CONFIRMED"                        # golden record is good to apply
    AWAITING_APPROVAL = "AWAITING_APPROVAL"        # policy says a person must sign it off first
    PARTIALLY_APPLIED = "PARTIALLY_APPLIED"        # e.g. ex-date done, pay-date pending
    COMPLETED = "COMPLETED"
    EXCEPTION = "EXCEPTION"                        # conflict / missing data / failed check
    ON_HOLD = "ON_HOLD"                            # undone by a person; stays off until re-applied
    NOT_HELD = "NOT_HELD"                          # security outside our universe: recorded, nothing to change
    CANCELLED = "CANCELLED"


class Function(str, Enum):
    NEW = "NEW"
    AMEND = "AMEND"
    CANCEL = "CANCEL"


class Tier(int, Enum):
    """Source trust tier. Tier 1 = primary (exchange, custodian/depository)."""
    PRIMARY = 1
    SECONDARY = 2


# Terms each type needs before it can be applied.
REQUIRED_TERMS: dict[CAType, tuple[str, ...]] = {
    CAType.CASH_DIVIDEND: ("amount",),
    CAType.STOCK_DIVIDEND: ("ratio_new", "ratio_old"),
    CAType.BONUS_ISSUE: ("ratio_new", "ratio_old"),
    CAType.STOCK_SPLIT: ("ratio_new", "ratio_old"),
    CAType.REVERSE_SPLIT: ("ratio_new", "ratio_old"),
    CAType.RIGHTS_ISSUE: ("ratio_new", "ratio_old", "subscription_price"),
    CAType.SPIN_OFF: ("ratio_new", "ratio_old", "new_isin", "new_symbol"),
    CAType.MERGER: ("acquirer_isin", "ratio_new", "ratio_old"),
    CAType.SYMBOL_CHANGE: ("new_symbol",),
    CAType.DELISTING: (),
}


@dataclass
class Notice:
    """One announcement as received from one source, already normalised."""
    source: str
    tier: int
    source_ref: str
    function: str
    received_at: str                 # ISO date or datetime
    ca_type: str | None
    isin: str | None
    symbol: str | None = None
    ex_date: str | None = None
    record_date: str | None = None
    pay_date: str | None = None
    terms: dict = field(default_factory=dict)
    raw: str = ""
    parse_error: str | None = None

    @property
    def notice_id(self) -> str:
        return "N-" + self.content_hash[:12]

    @property
    def content_hash(self) -> str:
        h = hashlib.sha256()
        h.update(json.dumps([self.source, self.source_ref, self.function, self.raw], sort_keys=True).encode())
        return h.hexdigest()

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Event:
    event_id: str
    ca_type: str
    isin: str
    status: str
    version: int
    ex_date: str | None
    record_date: str | None
    pay_date: str | None
    terms: dict
    phases_done: list
    resolution: dict | None = None
    flags: list = field(default_factory=list)

    @classmethod
    def from_row(cls, r: dict) -> "Event":
        return cls(
            event_id=r["event_id"], ca_type=r["ca_type"], isin=r["isin"], status=r["status"],
            version=r["version"], ex_date=r["ex_date"], record_date=r["record_date"],
            pay_date=r["pay_date"], terms=json.loads(r["terms"] or "{}"),
            phases_done=json.loads(r["phases_done"] or "[]"),
            resolution=json.loads(r["resolution"]) if r.get("resolution") else None,
            flags=json.loads(r["flags"] or "[]") if r.get("flags") else [],
        )

    @property
    def type(self) -> CAType:
        return CAType(self.ca_type)

    # Exchanges publish ex- and record dates but not the payment date. Indian companies must pay a
    # declared dividend within 30 days (Companies Act 2013, s.127), and the record date falls after
    # the declaration, so record date + 30 days is the latest payment can be expected. Used only when
    # no source gives the real date; a real date from any source replaces it.
    PAY_DEADLINE_DAYS = 30

    @property
    def pay_estimated(self) -> bool:
        return not self.pay_date and bool(self.record_date or self.ex_date)

    @property
    def expected_pay_date(self) -> str | None:
        if self.pay_date:
            return self.pay_date
        base = self.record_date or self.ex_date
        if not base:
            return None
        from datetime import date, timedelta
        return (date.fromisoformat(base) + timedelta(days=self.PAY_DEADLINE_DAYS)).isoformat()

    @property
    def label(self) -> str:
        return LABELS[self.type]
