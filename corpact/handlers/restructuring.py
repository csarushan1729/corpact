"""Rights issues, spin-offs/demergers, mergers, symbol changes, delistings."""
from __future__ import annotations

from ..models import CAType
from ..money import pretty_money
from .base import Check, D, Handler, ONE, PlanError, floor_int, money, pretty_qty


class RightsIssueHandler(Handler):
    """n rights for every o held, subscription price S.
    Theoretical ex-rights price  TERP = (o·P + n·S) / (o + n);  factor = TERP / P.
    Holders are credited a separate RIGHTS entitlement security (tradeable, renounceable)."""
    types = (CAType.RIGHTS_ISSUE,)

    def headline(self, ev, repo):
        return f"rights issue {ev.terms.get('ratio_new')}:{ev.terms.get('ratio_old')} at ₹{ev.terms.get('subscription_price')}"

    def plan(self, rec, repo, ev, phase):
        sec = self.need_security(repo, ev.isin)
        n, o, S = self.t(ev, "ratio_new"), self.t(ev, "ratio_old"), self.t(ev, "subscription_price")
        last = self.need_prev_close(repo, ev.isin, ev.ex_date)
        P = last[1]
        terp = (o * P + n * S) / (o + n)
        f = terp / P
        r_isin = ev.terms.get("rights_isin") or ("IN9" + ev.isin[3:])
        r_sym = ev.terms.get("rights_symbol") or f"{sec['symbol']}-RE"
        self.add_price_factor(rec, repo, ev, ev.isin, f, last)
        rec.impact("Price history", f"TERP = ({o}×{P} + {n}×{S}) / {o + n} = {money(terp)}")
        if not repo.security(r_isin):
            so = floor_int(D(sec["shares_outstanding"] or 0) * n / o)
            rec.insert("securities", {"isin": r_isin, "symbol": r_sym, "name": f"{sec['name']} rights entitlement",
                                      "kind": "RIGHTS", "currency": sec["currency"], "shares_outstanding": so,
                                      "status": "ACTIVE", "tick_size": sec["tick_size"],
                                      "ref_price": money(max(terp - S, D(0)))}, "rights entitlement created")
            rec.impact("Security master", f"new RIGHTS instrument {r_sym} ({r_isin}), theoretical value "
                                          f"{money(max(terp - S, D(0)))}")
        snap, deltas = [], {}
        for pos in repo.positions(ev.isin):
            q = D(pos["quantity"])
            rq = floor_int(q * n / o)
            if rq > 0:
                deltas[(pos["account_id"], r_isin)] = {"quantity": rq}
            if rec.room("Positions"):
                rec.impact("Positions", f"{pos['account_id']}: holds {pretty_qty(q)} → credited {pretty_qty(rq)} "
                                    f"{r_sym} (can subscribe at {S})")
            snap.append((pos["account_id"], q, rq))
        rec.add_many("positions", deltas, {"isin": r_isin}, "rights entitlement", defaults={"cost_basis": "0"})
        self.adjust_orders_by_factor(rec, repo, ev.isin, f, ONE, D(sec["tick_size"]), "ex-rights price adjustment")
        rec.ctx.update(snap=snap, r_isin=r_isin, f=f, S=S, P=P)

    def verify(self, rec, repo, ev, phase):
        ok, now = True, self.positions_map(repo, rec.ctx["r_isin"])
        for acct, q, rq in rec.ctx["snap"]:
            row = now.get(acct)
            ok &= (D(row["quantity"]) if row else D(0)) >= rq
        f = rec.ctx["f"]
        return [Check("Rights credited = floor(holding × n/o)", ok),
                Check("Factor < 1 when subscription below market", (f < 1) == (rec.ctx["S"] < rec.ctx["P"]),
                      f"{f:.6f}")]


class SpinOffHandler(Handler):
    """Parent holders receive n child shares per o parent shares.
    Cost basis is apportioned between parent and child (company-announced
    percentage, else fair-value split using the child's reference price)."""
    types = (CAType.SPIN_OFF,)

    def headline(self, ev, repo):
        return f"demerger of {ev.terms.get('new_symbol')} ({ev.terms.get('ratio_new')} for every {ev.terms.get('ratio_old')})"

    def plan(self, rec, repo, ev, phase):
        parent = self.need_security(repo, ev.isin)
        n, o = self.t(ev, "ratio_new"), self.t(ev, "ratio_old")
        child_ref = self.t(ev, "child_ref_price")
        pct = self.t(ev, "cost_alloc_child_pct")
        last = self.need_prev_close(repo, ev.isin, ev.ex_date)
        P = last[1]
        if pct is not None:
            share = pct / 100
            child_ref = child_ref if child_ref is not None else P * share * o / n
        elif child_ref is not None:
            share = (n / o) * child_ref / P
        else:
            raise PlanError("spin-off needs child_ref_price or cost_alloc_child_pct")
        if not (D(0) < share < D(1)):
            raise PlanError(f"implausible child value share {share}")
        f = ONE - share
        c_isin, c_sym = ev.terms["new_isin"], ev.terms["new_symbol"]
        ccy = parent["currency"]
        self.add_price_factor(rec, repo, ev, ev.isin, f, last)
        if not repo.security(c_isin):
            rec.insert("securities", {"isin": c_isin, "symbol": c_sym, "name": ev.terms.get("new_name") or c_sym,
                                      "kind": "EQUITY", "currency": ccy, "face_value": parent["face_value"],
                                      "shares_outstanding": floor_int(D(parent["shares_outstanding"] or 0) * n / o),
                                      "status": "ACTIVE", "tick_size": parent["tick_size"],
                                      "ref_price": money(child_ref)}, "spun-off company listed")
            rec.impact("Security master", f"new security {c_sym} ({c_isin}) created, reference price {money(child_ref)}")
        snap, parent_cost, child, cil_cash = [], [], {}, {}
        for pos in repo.positions(ev.isin):
            q, cost = D(pos["quantity"]), D(pos["cost_basis"] or 0)
            raw = q * n / o
            cq = floor_int(raw)
            frac = raw - cq
            child_cost_all = cost * share
            frac_cost = child_cost_all * frac / raw if raw else D(0)
            child_cost = child_cost_all - frac_cost
            cil = money(frac * child_ref)
            parent_cost.append(({"account_id": pos["account_id"], "isin": ev.isin}, pos["cost_basis"],
                                cost - child_cost_all))
            if cq > 0:
                child[(pos["account_id"], c_isin)] = {"quantity": cq, "cost_basis": child_cost}
            if cil > 0:
                cil_cash[pos["account_id"]] = cil
            if rec.room("Positions"):
                line = (f"{pos['account_id']}: {pretty_qty(q)} {parent['symbol']} → +{pretty_qty(cq)} {c_sym}; "
                        f"cost {pretty_money(cost, ccy)} split {pretty_money(cost - child_cost_all, ccy)} / "
                        f"{pretty_money(child_cost, ccy)}")
                if cil > 0:
                    line += f" + {pretty_money(cil, ccy)} cash-in-lieu"
                rec.impact("Positions", line)
            snap.append(dict(acct=pos["account_id"], cost=cost, cq=cq, frac_cost=frac_cost))
        rec.set_many("positions", "cost_basis", parent_cost, f"{share * 100:.2f}% of cost moved to {c_sym}")
        rec.add_many("positions", child, {"isin": c_isin}, "spin-off shares + apportioned cost",
                     defaults={"cost_basis": "0", "quantity": "0"})
        self.credit_cash_many(rec, ccy, cil_cash, f"cash in lieu of fractional {c_sym}")
        self.adjust_orders_by_factor(rec, repo, ev.isin, f, ONE, D(parent["tick_size"]), "ex-demerger adjustment")
        rec.ctx.update(snap=snap, c_isin=c_isin, f=f)

    def verify(self, rec, repo, ev, phase):
        worst, qty_ok = D(0), True
        pm, cm = self.positions_map(repo, ev.isin), self.positions_map(repo, rec.ctx["c_isin"])
        for s in rec.ctx["snap"]:
            p, c = pm[s["acct"]], cm.get(s["acct"])
            c_cost = D(c["cost_basis"]) if c else D(0)
            worst = max(worst, abs(s["cost"] - (D(p["cost_basis"]) + c_cost + s["frac_cost"])))
            qty_ok &= (D(c["quantity"]) if c else D(0)) >= s["cq"]
        return [Check("Cost basis conserved across parent + child", worst <= D("0.000001"), f"max diff {worst:.6f}"),
                Check("Child shares credited", qty_ok),
                Check("Parent factor in (0, 1)", D(0) < rec.ctx["f"] < 1, f"{rec.ctx['f']:.6f}")]


class MergerHandler(Handler):
    """Target holders receive ratio acquirer shares (+ optional cash) per target share.
    Target positions are closed, target orders cancelled, target delisted; cost
    basis carries over to the acquirer shares; fractions paid as cash-in-lieu."""
    types = (CAType.MERGER,)

    def headline(self, ev, repo):
        acq = repo.security(ev.terms.get("acquirer_isin", "")) or {}
        cash = ev.terms.get("cash_per_share")
        s = (f"merger into {acq.get('name') or acq.get('symbol', ev.terms.get('acquirer_isin'))} "
             f"({ev.terms.get('ratio_new')} for every {ev.terms.get('ratio_old')})")
        return s + (f" plus ₹{cash} cash per share" if cash and D(cash) else "")

    def plan(self, rec, repo, ev, phase):
        tgt = self.need_security(repo, ev.isin)
        acq_isin = ev.terms["acquirer_isin"]
        acq = self.need_security(repo, acq_isin)
        r = self.t(ev, "ratio_new") / self.t(ev, "ratio_old")
        cash_ps = self.t(ev, "cash_per_share") or D(0)
        _, pa = self.need_prev_close(repo, acq_isin, ev.ex_date)
        ccy = acq["currency"]
        snap, issued, acq_d, cash_d = [], D(0), {}, {}
        acq_now = self.positions_map(repo, acq_isin)
        tgt_rows = repo.positions(ev.isin)
        for pos in tgt_rows:
            q, cost = D(pos["quantity"]), D(pos["cost_basis"] or 0)
            raw = q * r
            nq = floor_int(raw)
            frac = raw - nq
            frac_cost = cost * frac / raw if raw else D(0)
            cil = money(frac * pa)
            cash = money(q * cash_ps)
            before_acq = acq_now.get(pos["account_id"])
            if nq > 0:
                acq_d[(pos["account_id"], acq_isin)] = {"quantity": nq, "cost_basis": cost - frac_cost}
            if cil + cash > 0:
                cash_d[pos["account_id"]] = cil + cash
            if rec.room("Positions"):
                line = f"{pos['account_id']}: {pretty_qty(q)} {tgt['symbol']} → {pretty_qty(nq)} {acq['symbol']}"
                if cash:
                    line += f" + {pretty_money(cash, ccy)} cash"
                if cil:
                    line += f" + {pretty_money(cil, ccy)} cash-in-lieu ({frac.normalize()} sh)"
                rec.impact("Positions", line)
            issued += nq
            snap.append(dict(acct=pos["account_id"], cost=cost, frac_cost=frac_cost, nq=nq,
                             acq_q0=D(before_acq["quantity"]) if before_acq else D(0),
                             acq_c0=D(before_acq["cost_basis"] or 0) if before_acq else D(0)))
        rec.add_many("positions", acq_d, {"isin": acq_isin}, "merger consideration + carried-over cost",
                     defaults={"cost_basis": "0", "quantity": "0"})
        rec.delete_many("positions", [dict(p) for p in
                                      repo.rows("SELECT * FROM positions WHERE isin=?", ev.isin)],
                        "target shares extinguished")
        self.credit_cash_many(rec, ccy, cash_d, "merger cash / cash-in-lieu")
        self.cancel_orders(rec, repo, ev.isin, "target ceased to exist")
        rec.set("securities", {"isin": ev.isin}, "status", "DELISTED", "merged into " + acq["symbol"])
        rec.impact("Security master", f"{tgt['symbol']} marked DELISTED")
        if tgt["shares_outstanding"] and acq["shares_outstanding"]:
            new_so = D(acq["shares_outstanding"]) + floor_int(D(tgt["shares_outstanding"]) * r)
            rec.set("securities", {"isin": acq_isin}, "shares_outstanding", new_so, "shares issued to target holders")
            rec.impact("Security master", f"{acq['symbol']} shares outstanding {pretty_qty(acq['shares_outstanding'])} "
                                          f"→ {pretty_qty(new_so)}")
        rec.ctx.update(snap=snap, acq_isin=acq_isin)

    def verify(self, rec, repo, ev, phase):
        left = repo.positions(ev.isin)
        worst, qty_ok = D(0), True
        am = self.positions_map(repo, rec.ctx["acq_isin"])
        for s in rec.ctx["snap"]:
            a = am.get(s["acct"])
            aq, ac = (D(a["quantity"]), D(a["cost_basis"] or 0)) if a else (D(0), D(0))
            qty_ok &= aq - s["acq_q0"] == s["nq"]
            worst = max(worst, abs((ac - s["acq_c0"]) + s["frac_cost"] - s["cost"]))
        orders = repo.open_orders(ev.isin)
        return [Check("No target positions remain", not left),
                Check("Acquirer shares credited = floor(q × ratio)", qty_ok),
                Check("Cost basis carried over", worst <= D("0.000001"), f"max diff {worst:.6f}"),
                Check("No open orders on target", not orders),
                Check("Target delisted", repo.security(ev.isin)["status"] == "DELISTED")]


class SymbolChangeHandler(Handler):
    """Ticker/name change. Holdings and orders are keyed by ISIN so they carry
    over untouched; the old symbol is kept in symbol_history so feeds that still
    use it resolve correctly."""
    types = (CAType.SYMBOL_CHANGE,)

    def headline(self, ev, repo):
        return f"ticker change to {ev.terms.get('new_symbol')}"

    def plan(self, rec, repo, ev, phase):
        sec = self.need_security(repo, ev.isin)
        old, new = sec["symbol"], ev.terms["new_symbol"]
        key = {"isin": ev.isin}
        rec.set("securities", key, "symbol", new, "symbol change")
        rec.impact("Security master", f"symbol {old} → {new}")
        if ev.terms.get("new_name") and ev.terms["new_name"] != sec["name"]:
            rec.set("securities", key, "name", ev.terms["new_name"], "name change")
            rec.impact("Security master", f"name '{sec['name']}' → '{ev.terms['new_name']}'")
        if not repo.one("SELECT 1 FROM symbol_history WHERE isin=? AND symbol=?", ev.isin, old):
            rec.insert("symbol_history", {"isin": ev.isin, "symbol": old, "valid_to": ev.ex_date},
                       "keep old ticker resolvable")
        npos, nord = len(repo.positions(ev.isin)), len(repo.open_orders(ev.isin))
        rec.impact("Positions", f"{npos} positions and {nord} open orders keyed by ISIN: carried over, no change needed")
        rec.ctx.update(old=old, new=new)

    def verify(self, rec, repo, ev, phase):
        return [Check(f"'{rec.ctx['new']}' resolves to {ev.isin}", repo.isin_for_symbol(rec.ctx["new"]) == ev.isin),
                Check(f"old '{rec.ctx['old']}' still resolves to {ev.isin}", repo.isin_for_symbol(rec.ctx["old"]) == ev.isin)]


class DelistingHandler(Handler):
    types = (CAType.DELISTING,)

    def headline(self, ev, repo):
        return "delisting"

    def plan(self, rec, repo, ev, phase):
        sec = self.need_security(repo, ev.isin)
        rec.set("securities", {"isin": ev.isin}, "status", "DELISTED", "delisted")
        rec.impact("Security master", f"{sec['symbol']} status {sec['status']} → DELISTED")
        self.cancel_orders(rec, repo, ev.isin, "security delisted")
        for p in repo.positions(ev.isin):
            rec.impact("Positions", f"{p['account_id']}: {pretty_qty(p['quantity'])} sh now illiquid; flagged for "
                                    f"exit-offer / write-down review")

    def verify(self, rec, repo, ev, phase):
        return [Check("No open orders", not repo.open_orders(ev.isin)),
                Check("Status DELISTED", repo.security(ev.isin)["status"] == "DELISTED")]
