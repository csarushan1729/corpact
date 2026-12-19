"""Splits, reverse splits/consolidations, bonus issues, stock dividends.

All four multiply every holding by the same number m:
    split n:o            m = n / o          (2:1 split -> 2 shares for 1)
    reverse split n:o    m = n / o          (1:10 -> 1 share for 10)
    bonus / stock div n:o m = (o + n) / o   (1:1 bonus -> 1 extra for each 1 held)
and the price history before ex-date by 1/m. Fractions are paid as cash-in-lieu.
"""
from __future__ import annotations

from ..models import CAType
from ..money import fmt, pretty_money
from . import base
from .base import Check, D, Handler, ONE, floor_int, money, pretty_qty


INT_QTY = "quantity != '' AND quantity NOT GLOB '*[^0-9]*'"      # non-negative integer text


class ShareDistributionHandler(Handler):
    types = (CAType.STOCK_SPLIT, CAType.REVERSE_SPLIT, CAType.BONUS_ISSUE, CAType.STOCK_DIVIDEND)

    def multiplier(self, ev) -> D:
        n, o = self.t(ev, "ratio_new"), self.t(ev, "ratio_old")
        if n <= 0 or o <= 0:
            raise ValueError("ratio must be positive")
        if ev.type in (CAType.BONUS_ISSUE, CAType.STOCK_DIVIDEND):
            return (o + n) / o
        return n / o

    def int_ratio(self, ev) -> tuple[int, int] | None:
        """m as an exact integer fraction num/den, or None if the terms aren't integers."""
        n, o = self.t(ev, "ratio_new"), self.t(ev, "ratio_old")
        if n != n.to_integral_value() or o != o.to_integral_value():
            return None
        n, o = int(n), int(o)
        return (o + n, o) if ev.type in (CAType.BONUS_ISSUE, CAType.STOCK_DIVIDEND) else (n, o)

    def headline(self, ev, repo):
        n, o = ev.terms.get("ratio_new"), ev.terms.get("ratio_old")
        word = {CAType.BONUS_ISSUE: "bonus issue", CAType.STOCK_DIVIDEND: "stock dividend",
                CAType.STOCK_SPLIT: "split", CAType.REVERSE_SPLIT: "consolidation"}[ev.type]
        return f"{word} {n}:{o}"

    def plan(self, rec, repo, ev, phase):
        sec = self.need_security(repo, ev.isin)
        ir = self.int_ratio(ev)
        if ir:   # exact fraction: never form 1/7 and invert it (that gives 6.999…, flooring wrong)
            num, den = D(ir[0]), D(ir[1])
            m, f = num / den, den / num
        else:
            m = self.multiplier(ev)
            num, den = m, ONE
            f = ONE / m
        last = self.need_prev_close(repo, ev.isin, ev.ex_date)
        p_adj = last[1] * den / num
        ccy = sec["currency"]
        why = f"{ev.label} {ev.terms['ratio_new']}:{ev.terms['ratio_old']}"

        self.add_price_factor(rec, repo, ev, ev.isin, f, last)

        # FAST PATH: holdings that divide exactly (every holding, for a forward split or
        # a 1:1 bonus) are recomputed inside SQLite with exact 64-bit integer arithmetic
        # in one statement. Cost basis and cash don't change for them.
        fast_n, fast_bid, exact = 0, None, "0"
        if ir and base.FAST_PATH:
            exact = f"{INT_QTY} AND length(quantity) <= 12 AND (CAST(quantity AS INTEGER) * {ir[0]}) % {ir[1]} = 0"
        # Partition BEFORE writing anything: a fast-path result (2 -> 3 on a 3:2 split)
        # may itself fail the exactness test and must not be processed a second time.
        rest = repo.rows(f"SELECT * FROM positions WHERE isin=? AND CAST(quantity AS REAL) != 0 AND NOT ({exact})",
                         ev.isin)
        if ir and base.FAST_PATH:
            num_i, den_i = ir
            fast_n, fast_bid = rec.sql_set(
                "positions", "quantity",
                f"""SELECT account_id AS k1, isin AS k2, CAST(CAST(quantity AS INTEGER) * {num_i} / {den_i} AS TEXT) AS v
                    FROM positions WHERE isin = ? AND {exact}""", [ev.isin], why)
            for r in (rec.sample(fast_bid, 25) if fast_n else []):
                if rec.room("Positions"):
                    rec.impact("Positions", f"{r['k1']}: {pretty_qty(r['before'])} → {pretty_qty(r['after'])} sh")
            if fast_n > 25:
                rec.overflow["Positions"] = rec.overflow.get("Positions", 0) + fast_n - 25
        # SLOW PATH: the remainder (fractional entitlements -> cash in lieu, cost split)
        snap, qty_items, cost_items, cil_cash = [], [], [], {}
        for pos in rest:
            q, cost = D(pos["quantity"]), D(pos["cost_basis"] or 0)
            raw = q * num / den
            q_new = floor_int(raw)
            frac = raw - q_new
            cost_frac = (cost * frac / raw) if raw else D(0)
            cil = money(frac * p_adj)
            key = {"account_id": pos["account_id"], "isin": ev.isin}
            qty_items.append((key, pos["quantity"], q_new))
            if cost_frac:
                cost_items.append((key, pos["cost_basis"], cost - cost_frac))
            if cil > 0:
                cil_cash[pos["account_id"]] = cil
            if rec.room("Positions"):
                line = f"{pos['account_id']}: {pretty_qty(q)} → {pretty_qty(q_new)} sh"
                if cil > 0:
                    line += f" + {pretty_money(cil, ccy)} cash-in-lieu for {frac.normalize()} fractional sh"
                if cost:
                    avg_old, avg_new = cost / q, (cost - cost_frac) / q_new if q_new else D(0)
                    line += f"; avg cost {money(avg_old)} → {money(avg_new)}"
                rec.impact("Positions", line)
            snap.append((pos["account_id"], q, q_new, cost, cost_frac, cil))
        rec.set_many("positions", "quantity", qty_items, why)
        rec.set_many("positions", "cost_basis", cost_items, why + ": cost of fractional share sold")
        self.credit_cash_many(rec, ccy, cil_cash, "cash in lieu of fractional shares")

        self.adjust_orders_by_factor(rec, repo, ev.isin, f, m, D(sec["tick_size"]), why, int_ratio=ir)

        key = {"isin": ev.isin}
        if sec["shares_outstanding"]:
            so_new = floor_int(D(sec["shares_outstanding"]) * num / den)
            rec.set("securities", key, "shares_outstanding", so_new, why)
            rec.impact("Security master", f"shares outstanding {pretty_qty(sec['shares_outstanding'])} → {pretty_qty(so_new)}")
        if sec["face_value"] and ev.type in (CAType.STOCK_SPLIT, CAType.REVERSE_SPLIT):
            fv_new = D(sec["face_value"]) * den / num
            rec.set("securities", key, "face_value", fv_new, why)
            rec.impact("Security master", f"face value {sec['face_value']} → {fmt(fv_new)}")
        rec.ctx.update(m=m, f=f, P=last[1], p_adj=p_adj, snap=snap, so_old=sec["shares_outstanding"],
                       fast_n=fast_n, fast_bid=fast_bid, ratio=ir, num=num, den=den)
        rec.impact("Processing", f"{fast_n:,} holdings via set-based exact-integer path, "
                                 f"{len(snap):,} via per-row path (fractions / non-integer)")

    def verify(self, rec, repo, ev, phase):
        ctx, checks = rec.ctx, []
        worst_val, worst_cost, qty_ok = D(0), D(0), True
        from ..ledger import fetch_keys
        now = {r["account_id"]: r for r in fetch_keys(repo.c, "positions", [(a, ev.isin) for a, *_ in ctx["snap"]])}
        P, p_adj = ctx["P"], ctx["p_adj"]
        for acct, q, q_new, cost, cost_frac, cil in ctx["snap"]:
            row = now[acct]
            q_now = D(row["quantity"])
            qty_ok &= q_now == q_new
            worst_val = max(worst_val, abs(q * P - (q_now * P * ctx["den"] / ctx["num"] + cil)))
            worst_cost = max(worst_cost, abs(cost - (D(row["cost_basis"] or 0) + cost_frac)))
        if ctx["fast_n"]:
            num, den = ctx["ratio"]
            bad = repo.one(f"""SELECT count(*) n FROM journal_bulk jb JOIN positions p
                               ON p.account_id = jb.k1 AND p.isin = jb.k2
                               WHERE jb.bulk_id = ? AND CAST(p.quantity AS INTEGER) * {den}
                                     != CAST(jb.before AS INTEGER) * {num}""", ctx["fast_bid"])["n"]
            qty_ok &= bad == 0          # new × den == old × num exactly => value conserved exactly
        checks.append(Check("Quantities = floor(old × m)", qty_ok, f"m = {fmt(ctx['m'])}; "
                                                                    f"{ctx['fast_n'] + len(ctx['snap']):,} holdings"))
        checks.append(Check("Holding value conserved (shares × adj price + cash-in-lieu)",
                            worst_val <= D("0.01"), f"max diff {money(worst_val)}"))
        checks.append(Check("Cost basis conserved", worst_cost <= D("0.000001"), f"max diff {worst_cost:.6f}"))
        neg = repo.one("SELECT count(*) n FROM positions WHERE isin=? AND CAST(quantity AS REAL) < 0", ev.isin)["n"]
        checks.append(Check("No negative positions", neg == 0))
        if ctx["so_old"]:
            so = D(repo.security(ev.isin)["shares_outstanding"])
            checks.append(Check("Shares outstanding scaled", so == floor_int(D(ctx["so_old"]) * ctx["num"] / ctx["den"])))
        return checks
