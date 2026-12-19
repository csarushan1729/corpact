import pytest
from datetime import date
from decimal import Decimal as Dec

from conftest import notice, pos, snapshot

MRF, YES, INFY, BHARTI, ITC = "INE883A01011", "INE528G01035", "INE009A01021", "INE397D01024", "INE154A01025"
IDFC, IDFCB, ZOM = "INE043D01016", "INE092T01019", "INE758T01015"


def apply(eng, n, on="2026-12-23"):
    eng.submit(n)
    eng.set_clock(date.fromisoformat(on))
    return eng.run()


def order(eng, oid):
    return eng.repo.one("SELECT * FROM orders WHERE order_id=?", oid)


def test_forward_split(eng):
    res = apply(eng, notice(terms={"ratio_new": "10", "ratio_old": "1"}))
    assert res[0].ok, res[0].error
    assert pos(eng, "ALPHA_FUND", MRF) == {"quantity": "150", "cost_basis": "1800000"}
    assert pos(eng, "CLIENT_RAO", MRF)["quantity"] == "30"
    f = eng.repo.one("SELECT factor FROM price_factors WHERE isin=?", MRF)["factor"]
    assert Dec(f) == Dec("0.1")
    o = order(eng, "ORD-1004")
    assert (o["quantity"], Dec(o["limit_price"])) == ("30", Dec("14500"))
    sec = eng.repo.security(MRF)
    assert sec["shares_outstanding"] == "42411430" and sec["face_value"] == "1"
    # adjusted history is continuous: old close / 10
    s = eng.repo.price_series(MRF)
    assert Dec(s[-1]["adj_close"]) == Dec(s[-1]["close"]) / 10


def test_reverse_split_pays_cash_in_lieu_and_cancels_tiny_orders(eng):
    cash0 = Dec(eng.repo.one("SELECT balance FROM cash WHERE account_id='BETA_PMS'")["balance"])
    res = apply(eng, notice(ca_type="REVERSE_SPLIT", isin=YES, terms={"ratio_new": "1", "ratio_old": "10"}))
    assert res[0].ok, res[0].error
    assert pos(eng, "BETA_PMS", YES)["quantity"] == "1234"
    assert pos(eng, "CLIENT_RAO", YES)["quantity"] == "250"
    # 0.5 sh × (19.85 × 10) = 99.25
    assert Dec(eng.repo.one("SELECT balance FROM cash WHERE account_id='BETA_PMS'")["balance"]) - cash0 == Dec("99.25")
    assert order(eng, "ORD-1006")["status"] == "CANCELLED"         # 5 sh -> 0.5 sh
    o = order(eng, "ORD-1007")
    assert (o["quantity"], Dec(o["limit_price"])) == ("200", Dec("210"))
    assert all(c["passed"] for c in res[0].checks)


def test_bonus_issue_multiplier(eng):
    res = apply(eng, notice(ca_type="BONUS_ISSUE", isin="INE002A01018", ex="2026-12-22",
                            terms={"ratio_new": "1", "ratio_old": "1"}), on="2026-12-22")
    assert res[0].ok
    assert pos(eng, "ALPHA_FUND", "INE002A01018")["quantity"] == "2000"
    assert pos(eng, "BETA_PMS", "INE002A01018")["quantity"] == "666"
    o = order(eng, "ORD-1001")
    assert (o["quantity"], Dec(o["limit_price"])) == ("1000", Dec("750"))


def test_cash_dividend_ex_then_pay_with_tds(eng):
    eng.submit(notice("CUSTODIAN_MT564", 1, "d1", "CASH_DIVIDEND", INFY, "2026-12-22",
                      {"amount": "22", "currency": "INR"}, pay="2026-12-29"))
    eng.set_clock(date(2026, 12, 22))
    eng.run()
    ents = {e["account_id"]: e for e in eng.repo.rows("SELECT * FROM entitlements")}
    assert Dec(ents["ALPHA_FUND"]["gross"]) == 55000 and Dec(ents["ALPHA_FUND"]["tax"]) == 0
    # ₹3,300 is under the ₹10,000 yearly threshold (Income-tax Act s.194), so no TDS yet
    assert tuple(Dec(ents["CLIENT_RAO"][k]) for k in ("gross", "tax", "net")) == (3300, 0, 3300)
    assert Dec(order(eng, "ORD-1003")["limit_price"]) == Dec("1558")     # BUY limit lowered by dividend
    cash = lambda a: Dec(eng.repo.one("SELECT balance FROM cash WHERE account_id=?", a)["balance"])  # noqa: E731
    before = cash("CLIENT_RAO")
    assert eng.event(eng.repo.one("SELECT event_id FROM events")["event_id"]).status == "PARTIALLY_APPLIED"
    eng.set_clock(date(2026, 12, 29))
    eng.run()
    assert cash("CLIENT_RAO") - before == Dec("3300")
    assert {e["status"] for e in eng.repo.rows("SELECT status FROM entitlements")} == {"PAID"}
    assert eng.repo.one("SELECT status FROM events")["status"] == "COMPLETED"


@pytest.mark.parametrize("fast", [True, False])
def test_tds_starts_once_the_years_dividends_cross_10000(eng, monkeypatch, fast):
    """CLIENT_RAO (10% TDS) holds 150 INFY. ₹40/sh = ₹6,000: under ₹10,000, no TDS. A second ₹40 in the
    same financial year takes the year's total to ₹12,000, so TDS is deducted on that payment. A dividend
    in the next financial year starts the count again."""
    from corpact.handlers import base as hbase
    monkeypatch.setattr(hbase, "FAST_PATH", fast)
    ents = lambda ref: eng.repo.one(  # noqa: E731
        "SELECT gross, tax FROM entitlements e JOIN events v USING(event_id) WHERE e.account_id='CLIENT_RAO' "
        "AND v.ex_date=?", ref)
    for ref, ex in (("a", "2026-12-22"), ("b", "2027-02-15"), ("c", "2027-04-15")):
        eng.submit(notice("CUSTODIAN_MT564", 1, ref, "CASH_DIVIDEND", INFY, ex, {"amount": "40", "currency": "INR"}, pay=ex))
        eng.set_clock(date.fromisoformat(ex))
        eng.run()
    assert (Dec(ents("2026-12-22")["gross"]), Dec(ents("2026-12-22")["tax"])) == (6000, 0)
    assert (Dec(ents("2027-02-15")["gross"]), Dec(ents("2027-02-15")["tax"])) == (6000, 600)
    assert Dec(ents("2027-04-15")["tax"]) == 0                          # new financial year


def test_rights_issue_terp_and_entitlement(eng):
    res = apply(eng, notice("NSE", 1, "r", "RIGHTS_ISSUE", BHARTI, "2026-12-24",
                            {"ratio_new": "1", "ratio_old": "14", "subscription_price": "558"}), on="2026-12-24")
    assert res[0].ok, res[0].error
    terp = (14 * Dec("1985.6") + 558) / 15
    f = Dec(eng.repo.one("SELECT factor FROM price_factors WHERE isin=?", BHARTI)["factor"])
    assert abs(f - terp / Dec("1985.6")) < Dec("1e-9")
    assert pos(eng, "ALPHA_FUND", "IN9397D01024")["quantity"] == "142"  # floor(2000/14)
    assert eng.repo.security("IN9397D01024")["kind"] == "RIGHTS"


def test_spin_off_conserves_cost_basis(eng):
    res = apply(eng, notice("CUSTODIAN_MT564", 1, "s", "SPIN_OFF", ITC, "2026-12-24",
                            {"ratio_new": "1", "ratio_old": "10", "new_isin": "INE379A01028",
                             "new_symbol": "ITCHOTELS", "child_ref_price": "150"}), on="2026-12-24")
    assert res[0].ok, res[0].error
    parent, child = pos(eng, "ALPHA_FUND", ITC), pos(eng, "ALPHA_FUND", "INE379A01028")
    assert child["quantity"] == "1000" and parent["quantity"] == "10005"
    share = Dec("0.1") * 150 / Dec("412.35")
    total = Dec("3801900")
    frac_cost = total * share * Dec("0.5") / Dec("1000.5")
    assert abs(Dec(parent["cost_basis"]) + Dec(child["cost_basis"]) + frac_cost - total) < Dec("1e-6")
    assert all(c["passed"] for c in res[0].checks)


def test_merger(eng):
    res = apply(eng, notice("CUSTODIAN_MT564", 1, "m", "MERGER", IDFC, "2026-12-24",
                            {"acquirer_isin": IDFCB, "ratio_new": "155", "ratio_old": "100", "cash_per_share": "0"}),
                on="2026-12-24")
    assert res[0].ok, res[0].error
    assert pos(eng, "ALPHA_FUND", IDFC) is None
    assert pos(eng, "ALPHA_FUND", IDFCB)["quantity"] == "51666"
    assert pos(eng, "BETA_PMS", IDFCB)["quantity"] == "29134"          # 10,000 already held + 19,134
    assert order(eng, "ORD-1005")["status"] == "CANCELLED"
    assert eng.repo.security(IDFC)["status"] == "DELISTED"


def test_symbol_change_keeps_old_ticker_resolvable(eng):
    res = apply(eng, notice("CUSTODIAN_MT564", 1, "c", "SYMBOL_CHANGE", ZOM, "2026-12-22",
                            {"new_symbol": "ETERNAL", "new_name": "Eternal Ltd"}), on="2026-12-22")
    assert res[0].ok
    assert eng.repo.isin_for_symbol("ETERNAL") == ZOM == eng.repo.isin_for_symbol("ZOMATO")
    assert pos(eng, "ALPHA_FUND", ZOM)["quantity"] == "5000"


def test_delisting_cancels_orders(eng):
    res = apply(eng, notice("NSE", 1, "x", "DELISTING", YES, "2026-12-23", {}))
    assert res[0].ok
    assert eng.repo.open_orders(YES) == [] and eng.repo.security(YES)["status"] == "DELISTED"


def test_missing_price_rolls_back_and_raises_exception(eng):
    eng.conn.execute("DELETE FROM prices WHERE isin=?", (MRF,))
    before = snapshot(eng)
    res = apply(eng, notice(terms={"ratio_new": "10", "ratio_old": "1"}))
    assert not res[0].ok and "no closing price" in res[0].error
    assert snapshot(eng) == before
    assert eng.repo.one("SELECT status FROM events")["status"] == "EXCEPTION"
    assert eng.repo.one("SELECT count(*) n FROM notifications WHERE kind='EXCEPTION'")["n"] == 1


def test_consolidation_one_for_seven_is_exact_without_fast_path(eng, monkeypatch):
    """Regression: 14 × (1/7) in 34-digit Decimal is 1.999…; flooring gave 1 share."""
    from corpact.handlers import base
    monkeypatch.setattr(base, "FAST_PATH", False)
    eng.conn.execute("UPDATE positions SET quantity='14' WHERE account_id='BETA_PMS' AND isin=?", (YES,))
    res = apply(eng, notice(ca_type="REVERSE_SPLIT", isin=YES, terms={"ratio_new": "1", "ratio_old": "7"}))
    assert res[0].ok, res[0].error
    assert pos(eng, "BETA_PMS", YES)["quantity"] == "2"
