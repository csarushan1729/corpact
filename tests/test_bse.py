"""BSE as a second live exchange: parsing BSE's own wording, cross-checking NSE, and failure modes."""
from datetime import date
from decimal import Decimal as Dec

import pytest
from conftest import notice, pos
from fake_nse import FakeNse

from corpact.app import build_live
from corpact.http import HttpClient, SourceUnavailable
from corpact.sources.bse_live import CA_URL, BseCorporateActionsApi
from corpact.sources.nse_csv import parse_purpose

AS_OF = date(2026, 12, 21)


def boot(tmp_path, fake=None, **kw):
    fake = fake or FakeNse(AS_OF)
    kw.setdefault("rate_per_host", 1000.0)
    cl = HttpClient(archive_dir=tmp_path / "raw", transport=fake.transport(), sleep=lambda s: None, **kw)
    engine, runner = build_live(":memory:", client=cl)
    runner.bootstrap(AS_OF)
    return fake, engine, runner


def sources_of(engine, event_id):
    return {r["source"] for r in engine.repo.rows("SELECT DISTINCT source FROM notices WHERE event_id=?", event_id)}


# ---------------------------------------------------------------- BSE wording (strings as BSE prints them)
@pytest.mark.parametrize("text, ca_type, terms", [
    ("Final Dividend - Rs. - 1.6000", "CASH_DIVIDEND", {"amount": "1.6"}),
    ("Interim Dividend - Rs. - 5.0000", "CASH_DIVIDEND", {"amount": "5"}),
    ("Special Dividend - Rs. - 10.0000", "CASH_DIVIDEND", {"amount": "10", "special": True}),
    ("Dividend - Rs. - 35", "CASH_DIVIDEND", {"amount": "35"}),
    ("Final Dividend - Rs. 1.6000", "CASH_DIVIDEND", {"amount": "1.6"}),
    ("Bonus issue 3:1", "BONUS_ISSUE", {"ratio_new": "3", "ratio_old": "1"}),
    ("Bonus issue 1:2", "BONUS_ISSUE", {"ratio_new": "1", "ratio_old": "2"}),       # 1 new for every 2 held
    ("Stock Split From Rs.10/- to Rs.2/-", "STOCK_SPLIT", {"ratio_new": "5", "ratio_old": "1"}),
    ("Stock Split From Rs.10 to Rs.5", "STOCK_SPLIT", {"ratio_new": "2", "ratio_old": "1"}),
    ("Right Issue of Equity Shares", "RIGHTS_ISSUE", {}),                           # terms come from NSE
    ("Amalgamation", "MERGER", {}),
    # NSE wording still reads the same
    ("Bonus 1:1", "BONUS_ISSUE", {"ratio_new": "1", "ratio_old": "1"}),
    ("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 1/- Per Share", "STOCK_SPLIT",
     {"ratio_new": "10", "ratio_old": "1"}),
])
def test_parses_exchange_wording(text, ca_type, terms):
    t, got = parse_purpose(text, "10")
    assert t is not None and t.value == ca_type
    assert {k: got.get(k) for k in terms} == terms


def test_buyback_is_not_auto_processed():
    assert parse_purpose("Buy Back of Shares", "10") == (None, {})


# ---------------------------------------------------------------- the two exchanges, cross-checked
def test_nse_and_bse_agree_and_are_merged(tmp_path):
    fake, engine, _ = boot(tmp_path)
    for eid in ("CA-20261218-RELIANCE-BONUS", "CA-20261221-INFY-DIV", "CA-20261222-ITC-DIV",
                "CA-20261223-MRF-SPLIT"):
        assert sources_of(engine, eid) == {"NSE_API", "BSE_API"}, eid
        assert engine.event(eid).status != "EXCEPTION", eid
    # NSE prints ITC's dividend on one line, BSE as two rows: same payment, same terms
    itc = engine.event("CA-20261222-ITC-DIV")
    assert itc.terms["amount"] == "16.25" and itc.terms["special"] is True
    assert itc.terms["components"] == "interim 6.25 + special 10"
    assert engine.repo.one("SELECT count(*) n FROM events WHERE isin='INE154A01025'")["n"] == 1


def test_real_disagreement_between_exchanges_waits_for_a_person(tmp_path):
    fake = FakeNse(AS_OF)
    fake.bse[1]["Purpose"] = "Final Dividend - Rs. - 25.0000"            # BSE says 25, NSE says 21.50
    _, engine, _ = boot(tmp_path, fake)
    ev = engine.event("CA-20261221-INFY-DIV")
    assert ev.status == "EXCEPTION"
    assert not ev.phases_done                                            # nothing applied while they disagree
    assert engine.repo.one("SELECT count(*) n FROM entitlements WHERE event_id=?", ev.event_id)["n"] == 0
    engine.resolve(ev.event_id, source="NSE_API", note="checked the company's filing: ₹21.50")
    engine.approve(ev.event_id, "ok") if engine.event(ev.event_id).status == "AWAITING_APPROVAL" else None
    assert engine.event(ev.event_id).terms["amount"] == "21.5"
    assert engine.event(ev.event_id).phases_done == ["EX"]


def test_bse_blocked_nse_keeps_working(tmp_path):
    fake = FakeNse(AS_OF)
    fake.block_hosts = {"api.bseindia.com"}
    _, engine, runner = boot(tmp_path, fake, max_attempts=1)
    runner.poll(AS_OF)
    kinds = [r["kind"] for r in engine.repo.rows("SELECT kind FROM notifications")]
    assert kinds.count("SOURCE_DOWN") == 1                               # BSE only, once
    assert engine.source_states()["BSE_API"]["state"] == "DOWN"
    assert engine.source_states()["NSE_API"]["state"] == "UP"
    infy = engine.event("CA-20261221-INFY-DIV")
    assert infy.status == "PARTIALLY_APPLIED"                            # NSE alone still drives processing
    assert infy.pay_estimated                                            # no BSE: back to the estimate


def test_bse_needs_browser_referer(tmp_path):
    fake = FakeNse(AS_OF)
    cl = HttpClient(archive_dir=tmp_path, transport=fake.transport(), sleep=lambda s: None, rate_per_host=1000.0,
                    max_attempts=1)
    with pytest.raises(SourceUnavailable):
        cl.get_json(CA_URL, {"Fdate": "20261211", "TDate": "20270219"})             # bare request: Akamai 403
    assert len(BseCorporateActionsApi(cl).fetch_raw(AS_OF)) == len(fake.bse)      # with BSE's headers: 200


def test_unknown_scrip_code_is_reported_not_guessed(tmp_path):
    fake = FakeNse(AS_OF)
    fake.bse.append({**fake.bse[0], "scrip_code": 999999, "short_name": "RELIANCE"})   # code not in BSE's list
    _, engine, _ = boot(tmp_path, fake)
    bad = engine.repo.rows("SELECT parse_error FROM notices WHERE source='BSE_API' AND parse_error LIKE '%999999%'")
    assert bad and "not in BSE's securities list" in bad[0]["parse_error"]


def test_bse_only_company_is_not_held(tmp_path):
    _, engine, _ = boot(tmp_path)
    ev = engine.repo.one("SELECT status FROM events WHERE isin='INE998Z01013'")
    assert ev["status"] == "NOT_HELD"


# ---------------------------------------------------------------- matching and same-day actions
def test_two_dividends_three_weeks_apart_stay_separate(eng):
    eng.submit(notice("NSE", 1, "i", "CASH_DIVIDEND", "INE009A01021", "2026-12-22", {"amount": "5"}))
    eng.submit(notice("CUSTODIAN_MT564", 1, "f", "CASH_DIVIDEND", "INE009A01021", "2027-01-12", {"amount": "8"}))
    eng.submit(notice("VENDOR_A", 2, "f2", "CASH_DIVIDEND", "INE009A01021", "2027-01-12", {"amount": "8"}))
    evs = eng.repo.rows("SELECT ex_date, status, terms FROM events WHERE isin='INE009A01021' ORDER BY ex_date")
    assert [e["ex_date"] for e in evs] == ["2026-12-22", "2027-01-12"]
    assert all(e["status"] != "EXCEPTION" for e in evs)


def test_bonus_and_split_on_the_same_day_compound(eng):
    """Bosch, Dec 2026: bonus 3:1 and split Rs 10 -> Rs 2, same ex-date: 1 share becomes 4 × 5 = 20."""
    eng.set_policy({"enabled": False})
    ril = "INE002A01018"
    before = Dec(pos(eng, "ALPHA_FUND", ril)["cost_basis"])
    eng.submit(notice("NSE", 1, "b", "BONUS_ISSUE", ril, "2026-12-23", {"ratio_new": "3", "ratio_old": "1"}))
    eng.submit(notice("NSE", 1, "s", "STOCK_SPLIT", ril, "2026-12-23", {"ratio_new": "5", "ratio_old": "1"}))
    eng.set_clock(date(2026, 12, 23))
    res = eng.run()
    assert all(r.ok for r in res) and len(res) == 2
    assert pos(eng, "ALPHA_FUND", ril)["quantity"] == "20000"
    assert Dec(pos(eng, "ALPHA_FUND", ril)["cost_basis"]) == before
    f = [Dec(r["factor"]) for r in eng.repo.rows("SELECT factor FROM price_factors WHERE isin=?", ril)]
    assert f[0] * f[1] == Dec(1) / 20
