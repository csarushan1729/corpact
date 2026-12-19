from __future__ import annotations

from dataclasses import dataclass

from ..db import Repo
from ..ledger import Recorder
from ..models import Event
from ..money import D, ONE, floor_int, money, pretty_money, pretty_qty, to_tick


# Set-based SQL fast paths for the exact-integer cases. Switching this off forces
# the per-row Decimal path everywhere; tests run both and require identical results.
FAST_PATH = True


class PlanError(RuntimeError):
    """The event cannot be applied safely (missing price, unknown security, ...)."""


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


class Handler:
    """One handler per corporate action type.

    phases()  - which processing steps the event has and on which date each is due
    plan()    - make the changes through the Recorder (inside a transaction)
    verify()  - re-read the new state and prove the invariants hold
    headline()- one line describing the action in plain words
    """

    types: tuple = ()

    def phases(self, ev: Event) -> list[tuple[str, str]]:
        return [("EX", ev.ex_date)]

    def plan(self, rec: Recorder, repo: Repo, ev: Event, phase: str) -> None:
        raise NotImplementedError

    def verify(self, rec: Recorder, repo: Repo, ev: Event, phase: str) -> list[Check]:
        return []

    def headline(self, ev: Event, repo: Repo) -> str:
        return ev.label

    # shared helpers ---------------------------------------------------------------------
    @staticmethod
    def t(ev: Event, name: str, default=None):
        v = ev.terms.get(name, default)
        return D(v) if v is not None and name not in NON_NUMERIC else v

    @staticmethod
    def need_security(repo: Repo, isin: str) -> dict:
        sec = repo.security(isin)
        if not sec:
            raise PlanError(f"security {isin} is not in the security master")
        return sec

    @staticmethod
    def need_prev_close(repo: Repo, isin: str, ex_date: str) -> tuple[str, D]:
        pc = repo.prev_close(isin, ex_date)
        if not pc:
            raise PlanError(f"no closing price for {isin} before {ex_date}; cannot compute adjustment")
        return pc

    @staticmethod
    def adjust_orders_by_factor(rec: Recorder, repo: Repo, isin: str, price_factor: D,
                                qty_multiplier: D, tick: D, why: str, int_ratio: tuple | None = None) -> None:
        """Exchange-style open-order adjustment: price x factor (buy rounds down,
        sell rounds up, so the client is never filled at a worse level), quantity x
        multiplier rounded down; orders that round to zero shares are cancelled.

        With an integer ratio (splits, bonus) this runs set-based in SQLite in exact
        integer paise; prices are capped at 12 digits so nothing can overflow int64."""
        tick_p = tick * 100
        if FAST_PATH and int_ratio and tick_p == tick_p.to_integral_value():
            num, den, tp = int_ratio[0], int_ratio[1], int(tick_p)
            ok = ("status='OPEN' AND quantity != '' AND quantity NOT GLOB '*[^0-9]*' AND length(quantity) <= 12 "
                  "AND length(limit_price) <= 15 AND limit_price GLOB '[0-9]*' AND limit_price NOT GLOB '*.[0-9][0-9][0-9]*'")
            lp = "CAST(ROUND(CAST(limit_price AS REAL) * 100) AS INTEGER)"
            q_new = f"(CAST(quantity AS INTEGER) * {num} / {den})"
            buy = f"(({lp} * {den}) / ({num} * {tp})) * {tp}"
            sell = f"((({lp} * {den}) + {num} * {tp} - 1) / ({num} * {tp})) * {tp}"
            p_new = f"(CASE side WHEN 'SELL' THEN {sell} ELSE {buy} END)"
            p_txt = f"printf('%d.%02d', {p_new} / 100, {p_new} % 100)"
            nc, bc = rec.sql_set("orders", "status", f"SELECT order_id AS k1, 'CANCELLED' AS v FROM orders "
                                                     f"WHERE isin=? AND {ok} AND {q_new} < 1", [isin],
                                 why + " (rounds to 0 shares)")
            # Order matters: every filter below reads `quantity`, so price goes first and
            # quantity last; otherwise rows changed by one statement get re-filtered.
            npx, bp = rec.sql_set("orders", "limit_price", f"SELECT order_id AS k1, {p_txt} AS v FROM orders "
                                                           f"WHERE isin=? AND {ok} AND {q_new} >= 1", [isin], why)
            nq, bq = rec.sql_set("orders", "quantity", f"SELECT order_id AS k1, CAST({q_new} AS TEXT) AS v FROM orders "
                                                       f"WHERE isin=? AND {ok} AND {q_new} >= 1", [isin], why)
            if nc:
                for r in rec.sample(bc, 10):
                    if rec.room("Open orders"):
                        rec.impact("Open orders", f"{r['k1']} → CANCELLED (rounds to 0 shares)")
            if npx:
                q_before = {r["k1"]: r["before"] for r in rec.sample(bq, 25)} if nq else {}
                for r in rec.sample(bp, 25):
                    if rec.room("Open orders"):
                        o = repo.one("SELECT side, quantity FROM orders WHERE order_id=?", r["k1"])
                        rec.impact("Open orders", f"{r['k1']} {o['side']} {pretty_qty(q_before.get(r['k1'], o['quantity']))}"
                                                  f" @ {r['before']} → {pretty_qty(o['quantity'])} @ {r['after']}")
                if npx > 25:
                    rec.overflow["Open orders"] = rec.overflow.get("Open orders", 0) + npx - 25
            rest = repo.rows(f"SELECT * FROM orders WHERE isin=? AND status='OPEN' AND NOT ({ok})", isin)
        else:
            rest = repo.open_orders(isin)
        qty, px, status = [], [], []
        for o in rest:
            q_old, p_old = D(o["quantity"]), D(o["limit_price"])
            if int_ratio:     # exact: multiply first, divide once
                q_new = floor_int(q_old * int_ratio[0] / int_ratio[1])
            else:
                q_new = floor_int(q_old * qty_multiplier)
            key = {"order_id": o["order_id"]}
            if q_new < 1:
                status.append((key, o["status"], "CANCELLED"))
                if rec.room("Open orders"):
                    rec.impact("Open orders", f"{o['order_id']} {o['side']} {pretty_qty(q_old)} @ {p_old} "
                                          f"→ CANCELLED (would be {pretty_qty(q_old * qty_multiplier)} sh)")
                continue
            p_new = to_tick(p_old * int_ratio[1] / int_ratio[0] if int_ratio else p_old * price_factor,
                            tick, up=(o["side"] == "SELL"))
            qty.append((key, o["quantity"], q_new))
            px.append((key, o["limit_price"], p_new))
            if rec.room("Open orders"):
                rec.impact("Open orders", f"{o['order_id']} {o['side']} {pretty_qty(q_old)} @ {p_old} "
                                      f"→ {pretty_qty(q_new)} @ {p_new}")
        rec.set_many("orders", "status", status, why + " (rounds to 0 shares)")
        rec.set_many("orders", "quantity", qty, why)
        rec.set_many("orders", "limit_price", px, why)

    @staticmethod
    def cancel_orders(rec: Recorder, repo: Repo, isin: str, why: str) -> int:
        items = []
        for o in repo.open_orders(isin):
            items.append(({"order_id": o["order_id"]}, o["status"], "CANCELLED"))
            if rec.room("Open orders"):
                rec.impact("Open orders", f"{o['order_id']} {o['side']} {pretty_qty(o['quantity'])} @ "
                                      f"{o['limit_price']} → CANCELLED ({why})")
        return rec.set_many("orders", "status", items, why)

    @staticmethod
    def add_price_factor(rec: Recorder, repo: Repo, ev: Event, isin: str, factor: D,
                         last_close: tuple[str, D]) -> None:
        rec.insert("price_factors", {"isin": isin, "ex_date": ev.ex_date, "event_id": ev.event_id,
                                     "factor": factor.quantize(D("0.0000000001"))},
                   "back-adjust history before ex-date")
        n = repo.bars_before(isin, ev.ex_date)
        d, p = last_close
        rec.impact("Price history", f"{n} bars before {ev.ex_date} back-adjusted × {factor:.6f} "
                                    f"(close {d}: {p} → adj {money(p * factor)})")

    @staticmethod
    def credit_cash(rec: Recorder, account_id: str, ccy: str, amount: D, reason: str) -> None:
        rec.add("cash", {"account_id": account_id, "currency": ccy}, "balance", money(amount), reason,
                defaults={"balance": "0"})

    @staticmethod
    def credit_cash_many(rec: Recorder, ccy: str, amounts: dict, reason: str) -> None:
        """amounts: {account_id: amount}; one pre-read + one executemany."""
        deltas = {(a, ccy): {"balance": money(x)} for a, x in amounts.items() if money(x) != 0}
        rec.add_many("cash", deltas, {"currency": ccy}, reason, defaults={"balance": "0"})

    @staticmethod
    def positions_map(repo: Repo, isin: str) -> dict:
        """account_id -> row, one query (verification uses this instead of per-row SELECTs)."""
        return {r["account_id"]: r for r in repo.rows("SELECT * FROM positions WHERE isin=?", isin)}


NON_NUMERIC = {"currency", "new_isin", "new_symbol", "new_name", "acquirer_isin", "rights_isin",
               "rights_symbol", "special", "dividend_type", "components"}

__all__ = ["Handler", "PlanError", "Check", "D", "ONE", "floor_int", "money", "pretty_money",
           "pretty_qty", "to_tick"]
