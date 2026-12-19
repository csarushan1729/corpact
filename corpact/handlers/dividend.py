"""Cash dividends (regular, interim, special).

Two phases, as in real processing:
  EX   (ex-date)  price history back-adjusted by (P - D) / P, entitlements booked
                  for every holder (gross, withholding tax, net) as receivables,
                  open BUY limits reduced by the dividend.
  PAY  (pay-date) receivables settled into cash.
"""
from __future__ import annotations

from datetime import date

from ..models import CAType
from ..money import pretty_money
from . import base
from .base import Check, D, Handler, PlanError, money, pretty_qty, to_tick


PAISE = "CAST(ROUND(CAST({x} AS REAL) * 100) AS INTEGER)"     # exact for |x| < 9e13
def paise_txt(e: str) -> str:
    return f"(CASE WHEN ({e}) < 0 THEN '-' ELSE '' END || printf('%d.%02d', abs({e}) / 100, abs({e}) % 100))"


# Income-tax Act s.194: no TDS when the dividends a company pays a resident individual in a financial
# year (April to March) total ₹10,000 or less (₹5,000 before 1 April 2025). Accounts with a 0% rate
# (funds, exempt holders) never have TDS; for the rest the year's total from this issuer decides.
TDS_THRESHOLD = 10000


def fy_bounds(ex_date: str) -> tuple[str, str]:
    y, m = int(ex_date[:4]), int(ex_date[5:7])
    start = y if m >= 4 else y - 1
    return f"{start}-04-01", f"{start + 1}-03-31"


def prior_fy_gross_sql(ev, acct: str = "p.account_id", isin: str = "p.isin") -> str:
    lo, hi = fy_bounds(ev.ex_date)
    eid = ev.event_id.replace("'", "''")
    return f"""(SELECT COALESCE(sum({PAISE.format(x="e2.gross")}), 0) FROM entitlements e2 JOIN events v ON v.event_id = e2.event_id
               WHERE e2.account_id = {acct} AND e2.isin = {isin} AND e2.event_id != '{eid}'
                 AND v.ex_date BETWEEN '{lo}' AND '{hi}')"""


INT_QTY = "p.quantity != '' AND p.quantity NOT GLOB '*[^0-9]*' AND length(p.quantity) <= 12"


class CashDividendHandler(Handler):
    types = (CAType.CASH_DIVIDEND,)

    def phases(self, ev):
        return [("EX", ev.ex_date), ("PAY", ev.expected_pay_date)]

    def headline(self, ev, repo):
        kind = "special dividend" if str(ev.terms.get("special", "")).lower() in ("1", "true") else "dividend"
        ccy = ev.terms.get("currency", "INR")
        return f"{kind} {pretty_money(ev.terms.get('amount', 0), ccy)}/sh"

    @staticmethod
    def conn_rates(repo, bps: dict) -> None:
        repo.c.execute("CREATE TEMP TABLE IF NOT EXISTS rate_bp(tax_rate TEXT PRIMARY KEY, bp INTEGER)")
        repo.c.execute("DELETE FROM temp.rate_bp")
        repo.c.executemany("INSERT INTO temp.rate_bp VALUES(?,?)", [(r, int(v)) for r, v in bps.items()])

    def plan(self, rec, repo, ev, phase):
        sec = self.need_security(repo, ev.isin)
        amt = self.t(ev, "amount")
        ccy = ev.terms.get("currency") or sec["currency"]
        if phase == "EX":
            last = self.need_prev_close(repo, ev.isin, ev.ex_date)
            if amt <= 0 or amt >= last[1]:
                raise PlanError(f"dividend {amt} is not plausible against last close {last[1]}")
            f = (last[1] - amt) / last[1]
            self.add_price_factor(rec, repo, ev, ev.isin, f, last)
            pd = date.fromisoformat(ev.expected_pay_date)
            pay = f"{'by ' if ev.pay_estimated else ''}{pd.day} {pd:%b %Y}"
            amt_p = amt * 100
            fast_n, fast_where = 0, "0"
            rates = [r["r"] for r in repo.rows(
                """SELECT DISTINCT COALESCE(a.tax_rate, '0') r FROM positions p LEFT JOIN accounts a USING(account_id)
                   WHERE p.isin=?""", ev.isin)]
            bps = {r: D(r) * 10000 for r in rates}
            # FAST PATH: whole-paise dividend, basis-point tax rates, integer holdings ->
            # gross/tax/net in exact integer paise inside SQLite, tax rounded half-up.
            if base.FAST_PATH and amt_p == amt_p.to_integral_value() and all(v == v.to_integral_value() for v in bps.values()) \
                    and int(amt_p) < 10**7:
                self.conn_rates(repo, bps)
                g = f"(CAST(p.quantity AS INTEGER) * {int(amt_p)})"
                t = (f"(CASE WHEN r.bp = 0 OR {g} + {prior_fy_gross_sql(ev)} <= {TDS_THRESHOLD * 100} THEN 0 "
                     f"ELSE ({g} * r.bp + 5000) / 10000 END)")
                fast_where = f"{INT_QTY} AND CAST(p.quantity AS INTEGER) != 0"
                fast_n, bid = rec.sql_insert(
                    "entitlements", ["event_id", "account_id", "isin", "eligible_qty", "gross", "tax", "net", "currency",
                                     "status"],
                    f"""SELECT ? AS event_id, p.account_id, p.isin, p.quantity AS eligible_qty,
                               {paise_txt(g)} AS gross, {paise_txt(t)} AS tax, {paise_txt(f"{g} - {t}")} AS net,
                               ? AS currency, 'PENDING' AS status
                        FROM positions p LEFT JOIN accounts a USING(account_id)
                        JOIN temp.rate_bp r ON r.tax_rate = COALESCE(a.tax_rate, '0')
                        WHERE p.isin = ? AND {fast_where}""", [ev.event_id, ccy, ev.isin], "dividend entitlement")
                for e in repo.rows("""SELECT e.*, COALESCE(a.tax_rate, '0') tax_rate FROM entitlements e
                                      LEFT JOIN accounts a USING(account_id) WHERE e.event_id=? LIMIT 25""", ev.event_id):
                    rate = D(e["tax_rate"])
                    tax_txt = (f" − {pretty_money(e['tax'], ccy)} TDS @ {rate * 100:.0f}%" if D(e["tax"]) else
                               f" (no TDS: ₹{TDS_THRESHOLD:,} yearly threshold not crossed)" if rate else "")
                    if rec.room("Entitlements"):
                        rec.impact("Entitlements", f"{e['account_id']}: {pretty_qty(e['eligible_qty'])} sh × {amt} = "
                                                   f"{pretty_money(e['gross'], ccy)}{tax_txt} → "
                                                   f"{pretty_money(e['net'], ccy)} receivable, paid {pay}{' (expected)' if ev.pay_estimated else ''}")
                if fast_n > 25:
                    rec.overflow["Entitlements"] = rec.overflow.get("Entitlements", 0) + fast_n - 25
            ents = []
            holders = repo.rows(f"""SELECT p.account_id, p.quantity, COALESCE(a.tax_rate, '0') tax_rate,
                                          {prior_fy_gross_sql(ev)} AS prior_paise
                                   FROM positions p LEFT JOIN accounts a USING(account_id)
                                   WHERE p.isin=? AND CAST(p.quantity AS REAL) != 0 AND NOT ({fast_where})
                                   ORDER BY p.account_id""", ev.isin)
            for h in holders:
                q, rate = D(h["quantity"]), D(h["tax_rate"])
                gross = money(q * amt)
                below = gross + D(h["prior_paise"]) / 100 <= TDS_THRESHOLD
                tax = D("0.00") if (rate == 0 or below) else money(gross * rate)
                net = gross - tax
                ents.append({"event_id": ev.event_id, "account_id": h["account_id"], "isin": ev.isin,
                             "eligible_qty": q, "gross": gross, "tax": tax, "net": net, "currency": ccy,
                             "status": "PENDING"})
                tax_txt = (f" − {pretty_money(tax, ccy)} TDS @ {rate * 100:.0f}%" if tax else
                           f" (no TDS: ₹{TDS_THRESHOLD:,} yearly threshold not crossed)" if rate and below else "")
                if rec.room("Entitlements"):
                    rec.impact("Entitlements", f"{h['account_id']}: {pretty_qty(q)} sh × {amt} = "
                                               f"{pretty_money(gross, ccy)}{tax_txt} → {pretty_money(net, ccy)} "
                                               f"receivable, paid {pay}{' (expected)' if ev.pay_estimated else ''}")
            rec.insert_many("entitlements", ents, "dividend entitlement on ex-date holding")
            n = len(ents) + fast_n
            # NYSE/Nasdaq style: reduce BUY limits by the dividend; sells untouched.
            tick = D(sec["tick_size"])
            px = []
            for o in repo.open_orders(ev.isin):
                if o["side"] != "BUY":
                    continue
                p_old = D(o["limit_price"])
                p_new = to_tick(p_old - amt, tick)
                if p_new > 0:
                    px.append(({"order_id": o["order_id"]}, o["limit_price"], p_new))
                    if rec.room("Open orders"):
                        rec.impact("Open orders", f"{o['order_id']} BUY {pretty_qty(o['quantity'])} @ {p_old} → {p_new} "
                                              f"(limit reduced by dividend)")
            rec.set_many("orders", "limit_price", px, "ex-dividend adjustment")
            rec.ctx.update(n=n, amt=amt, f=f)
        else:  # PAY
            bound = repo.one("""SELECT count(*) n FROM entitlements e LEFT JOIN cash c
                                 ON c.account_id = e.account_id AND c.currency = e.currency
                                 WHERE e.event_id = ? AND e.status = 'PENDING'
                                   AND (abs(CAST(COALESCE(c.balance, '0') AS REAL)) >= 9e12
                                        OR e.net GLOB '*.[0-9][0-9][0-9]*')""", ev.event_id)["n"]
            if bound == 0 and base.FAST_PATH:
                # FAST PATH: credit every receivable in one set-based upsert, exact paise
                bal = PAISE.format(x="COALESCE(c.balance, '0')")
                net = PAISE.format(x="e.net")
                n_cash, _ = rec.sql_set("cash", "balance", f"""
                    SELECT e.account_id AS k1, e.currency AS k2, {paise_txt(f"{bal} + {net}")} AS v
                    FROM entitlements e LEFT JOIN cash c ON c.account_id = e.account_id AND c.currency = e.currency
                    WHERE e.event_id = ? AND e.status = 'PENDING'""", [ev.event_id], f"dividend {ev.event_id} paid")
                for e in repo.rows("SELECT * FROM entitlements WHERE event_id=? AND status='PENDING' LIMIT 25", ev.event_id):
                    if rec.room("Cash"):
                        rec.impact("Cash", f"{e['account_id']}: +{pretty_money(e['net'], e['currency'])} credited "
                                           f"(receivable cleared)")
                n_paid, _ = rec.sql_set("entitlements", "status", """SELECT event_id AS k1, account_id AS k2, 'PAID' AS v
                                        FROM entitlements WHERE event_id = ? AND status = 'PENDING'""",
                                        [ev.event_id], "pay-date settlement")
                if n_paid > 25:
                    rec.overflow["Cash"] = rec.overflow.get("Cash", 0) + n_paid - 25
                total = D(repo.one("SELECT COALESCE(sum(CAST(ROUND(CAST(net AS REAL)*100) AS INTEGER)),0) s "
                                   "FROM entitlements WHERE event_id=?", ev.event_id)["s"]) / 100
                pend = [None] * n_paid
                rec.ctx.update(paid=n_paid, total=total)
                return
            pend = repo.rows(
                "SELECT * FROM entitlements WHERE event_id=? AND status='PENDING' ORDER BY account_id", ev.event_id)
            total, by_ccy, status = D(0), {}, []
            for e in pend:
                by_ccy.setdefault(e["currency"], {})[e["account_id"]] = D(e["net"])
                status.append(({"event_id": ev.event_id, "account_id": e["account_id"]}, e["status"], "PAID"))
                if rec.room("Cash"):
                    rec.impact("Cash", f"{e['account_id']}: +{pretty_money(e['net'], e['currency'])} credited "
                                       f"(receivable cleared)")
                total += D(e["net"])
            for c, amounts in by_ccy.items():
                self.credit_cash_many(rec, c, amounts, f"dividend {ev.event_id} paid")
            rec.set_many("entitlements", "status", status, "pay-date settlement")
            rec.ctx.update(paid=len(pend), total=total)

    def verify(self, rec, repo, ev, phase):
        ctx = rec.ctx
        P = lambda c: PAISE.format(x=c)  # noqa: E731
        agg = repo.one(f"""SELECT count(*) n,
                COALESCE(sum({P("gross")}), 0) g,
                COALESCE(sum({P("gross")} - {P("tax")} != {P("net")}), 0) bad_net,
                COALESCE(sum(status = 'PAID'), 0) paid
              FROM entitlements WHERE event_id = ?""", ev.event_id)
        if phase == "EX":
            amt = ctx["amt"]
            amt_p = amt * 100
            bad_gross = 0
            if amt_p == amt_p.to_integral_value():        # integer holdings: exact identity in SQL
                bad_gross = repo.one(f"""SELECT count(*) n FROM entitlements WHERE event_id = ?
                    AND eligible_qty NOT GLOB '*[^0-9]*'
                    AND CAST(eligible_qty AS INTEGER) * {int(amt_p)} != {P("gross")}""", ev.event_id)["n"]
            for e in repo.rows("SELECT eligible_qty, gross FROM entitlements WHERE event_id=? "
                               "AND (eligible_qty GLOB '*[^0-9]*' OR ?)", ev.event_id, int(amt_p != amt_p.to_integral_value())):
                bad_gross += money(D(e["eligible_qty"]) * amt) != D(e["gross"])
            return [
                Check("Entitlement for every holder", agg["n"] == ctx["n"], f"{agg['n']:,} booked"),
                Check("gross = eligible qty × rate (every row, exact paise)", bad_gross == 0,
                      f"Σ gross {money(D(agg['g']) / 100)}"),
                Check("net = gross − tax (every row)", agg["bad_net"] == 0),
                Check("Adjustment factor in (0, 1)", D(0) < ctx["f"] < D(1), f"{ctx['f']:.6f}"),
            ]
        paid_net = D(repo.one(f"SELECT COALESCE(sum({P('net')}), 0) s FROM entitlements WHERE event_id=? "
                              "AND status='PAID'", ev.event_id)["s"]) / 100
        return [
            Check("All entitlements settled", agg["paid"] == agg["n"], f"{agg['paid']:,} paid"),
            Check("Cash credited = Σ net entitlements", paid_net == money(ctx["total"]) or ctx["paid"] == 0,
                  f"{money(paid_net)}"),
        ]
