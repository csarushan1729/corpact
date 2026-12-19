"""Live integration: resilient HTTP client, NSE adapters, live runner, end to end."""
from datetime import date
from decimal import Decimal as Dec

import httpx
import pytest
from fake_nse import FakeNse

from corpact.app import build_live
from corpact.http import HttpClient, NotFound, SourceUnavailable
from corpact.sources.nse_live import (BHAV_URL, MASTER_URL, NseCorporateActionsApi, parse_bhavcopy,
                                      sync_prices, sync_security_master)

AS_OF = date(2026, 12, 21)        # a Monday


def client(fake, tmp_path, **kw):
    kw.setdefault("rate_per_host", 1000.0)              # the real limiter sleeps; tests shouldn't
    return HttpClient(mode=kw.pop("mode", "live"), archive_dir=tmp_path / "raw", transport=fake.transport(),
                      sleep=lambda s: None, **kw)


# ---------------------------------------------------------------- HTTP client
def test_warmup_cookie_then_api(tmp_path):
    fake = FakeNse(AS_OF)
    src = NseCorporateActionsApi(client(fake, tmp_path))
    rows = src.fetch_raw(AS_OF)
    assert len(rows) == 7
    assert fake.calls[:3] == ["www.nseindia.com/", "www.nseindia.com/companies-listing/corporate-filings-actions",
                              "www.nseindia.com/api/corporates-corporateActions"]


def test_retries_transient_errors_and_honours_retry_after(tmp_path):
    fake = FakeNse(AS_OF)
    slept = []
    c = HttpClient(archive_dir=tmp_path, transport=fake.transport(), sleep=slept.append, rate_per_host=1000.0)
    fake.fail_next = [503, ("429", "3"), "timeout"]
    assert c.get(MASTER_URL).status_code == 200
    h = c.health()["nsearchives.nseindia.com"]
    assert h["retries"] == 3 and h["ok"] == 1 and h["failed"] == 0
    assert slept[1] == 3.0                              # Retry-After respected


def test_reauth_on_401_when_cookie_expires(tmp_path):
    fake = FakeNse(AS_OF)
    c = client(fake, tmp_path)
    src = NseCorporateActionsApi(c)
    src.fetch_raw(AS_OF)
    c.client.cookies.clear()                            # session expired
    assert len(src.fetch_raw(AS_OF)) == 7
    assert fake.calls.count("www.nseindia.com/") == 2   # warmed up again


def test_circuit_breaker_opens_and_fails_fast(tmp_path):
    fake = FakeNse(AS_OF)
    fake.block = True
    c = client(fake, tmp_path, max_attempts=1)
    for _ in range(5):
        with pytest.raises(SourceUnavailable):
            c.get(MASTER_URL)
    n = len(fake.calls)
    with pytest.raises(SourceUnavailable, match="circuit open"):
        c.get(MASTER_URL)
    assert len(fake.calls) == n                          # no request was made
    assert c.health()["nsearchives.nseindia.com"]["breaker"] == "open"


def test_404_is_not_a_host_failure(tmp_path):
    fake = FakeNse(AS_OF)
    c = client(fake, tmp_path)
    for _ in range(8):
        with pytest.raises(NotFound):
            c.get(BHAV_URL.format(d="20261219"))         # Saturday
    assert c.health()["nsearchives.nseindia.com"]["breaker"] == "closed"


def test_record_then_replay_without_network(tmp_path):
    fake = FakeNse(AS_OF)
    rec = client(fake, tmp_path, mode="record")
    live_rows = NseCorporateActionsApi(rec).fetch_raw(AS_OF)
    dead = httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("network used in replay")))
    rep = HttpClient(mode="replay", archive_dir=tmp_path / "raw", transport=dead)
    assert NseCorporateActionsApi(rep).fetch_raw(AS_OF) == live_rows
    meta = next((tmp_path / "raw" / "www.nseindia.com").glob("*.meta.json")).read_text()
    assert '"sha256"' in meta and "corporates-corporateActions" in meta


# ---------------------------------------------------------------- adapters
def test_nse_feed_parsing(tmp_path):
    fake = FakeNse(AS_OF)
    res = NseCorporateActionsApi(client(fake, tmp_path)).fetch(AS_OF, lambda s: None)
    by = {n.symbol: n for n in res.notices}
    assert by["RELIANCE"].ca_type == "BONUS_ISSUE" and by["RELIANCE"].ex_date == "2026-12-18"
    assert by["INFY"].ca_type == "CASH_DIVIDEND" and by["INFY"].terms["amount"] == "21.5"     # "AGM/Dividend"
    assert by["ITC"].terms["amount"] == "16.25" and by["ITC"].terms["special"] is True          # summed
    assert (by["MRF"].terms["ratio_new"], by["MRF"].terms["ratio_old"]) == ("10", "1")
    assert "voluntary" in by["TCS"].parse_error
    assert any("HDFCBANK" in s for s in res.skipped)


def test_source_down_is_reported_not_raised(tmp_path):
    fake = FakeNse(AS_OF)
    fake.block = True
    res = NseCorporateActionsApi(client(fake, tmp_path, max_attempts=2)).fetch(AS_OF, lambda s: None)
    assert res.notices == [] and "403" in res.errors[0]


def test_master_and_bhavcopy(tmp_path):
    from corpact.db import connect
    fake = FakeNse(AS_OF, holidays={date(2026, 12, 16)})
    c = client(fake, tmp_path)
    conn = connect(":memory:")
    assert sync_security_master(c, conn)["added"] == 6
    r = sync_prices(c, conn, AS_OF, trading_days=5)
    assert r["sessions"] == ["2026-12-21", "2026-12-18", "2026-12-17", "2026-12-15", "2026-12-14"]  # 16th holiday
    assert r["prices_loaded"] == 30                       # ETF row ignored
    rows = parse_bhavcopy(fake_bhav := __import__("fake_nse").bhavcopy_zip(AS_OF))
    assert {x["series"] for x in rows} == {"EQ"} and len(rows) == 6 and fake_bhav


# ---------------------------------------------------------------- live runner end to end
def test_live_bootstrap_end_to_end(tmp_path):
    fake = FakeNse(AS_OF)
    engine, runner = build_live(":memory:", client=client(fake, tmp_path))
    rep = runner.bootstrap(AS_OF)
    assert rep["security_master"]["added"] == 6
    assert rep["book"]["stocks_in_book"] == 6            # every announced stock, incl. AGM-only and buyback
    ev = {r["event_id"]: r["status"] for r in engine.repo.rows("SELECT event_id, status FROM events")}
    # policy: routine + today = automatic; late, special or large = waits for a person
    # routine dividend, ex-date today: applied automatically. NSE publishes no payment date; BSE's
    # actual payment date (ex + 21 days here) fills it, so the cash stays receivable until then
    assert ev["CA-20261221-INFY-DIV"] == "PARTIALLY_APPLIED"
    infy = engine.event("CA-20261221-INFY-DIV")
    assert infy.pay_date == "2027-01-11" and not infy.pay_estimated
    assert {r["status"] for r in engine.repo.rows(
        "SELECT status FROM entitlements WHERE event_id='CA-20261221-INFY-DIV'")} == {"PENDING"}
    assert ev["CA-20261218-RELIANCE-BONUS"] == "AWAITING_APPROVAL"       # ex-date 3 days ago: prices already moved
    assert ev["CA-20261222-ITC-DIV"] == "AWAITING_APPROVAL"              # special dividend
    assert ev["CA-20261223-MRF-SPLIT"] == "AWAITING_APPROVAL"            # ₹19 crore of holdings affected
    kinds = [r["kind"] for r in engine.repo.rows("SELECT kind FROM notifications")]
    assert kinds.count("APPROVAL") == 3
    tds = engine.repo.one("SELECT gross, tax FROM entitlements WHERE account_id='CLIENT_RAO'")
    assert Dec(tds["gross"]) == Dec("1010.50") and Dec(tds["tax"]) == 0      # under the ₹10,000 yearly TDS threshold
    assert engine.approve("CA-20261218-RELIANCE-BONUS", "checked the NSE circular") == "COMPLETED"
    q = engine.repo.one("SELECT quantity FROM positions WHERE account_id='ALPHA_FUND' AND isin='INE002A01018'")
    assert q["quantity"] == "2000"
    assert engine.reject("CA-20261223-MRF-SPLIT", "waiting for the scheme") == "ON_HOLD"
    runner.poll(date(2026, 12, 23))
    assert engine.event("CA-20261223-MRF-SPLIT").status == "ON_HOLD"          # rejected stays off
    assert engine.approve("CA-20261223-MRF-SPLIT", "scheme received") == "COMPLETED"   # …until approved


def test_live_source_outage_alerts_once_and_recovers(tmp_path):
    fake = FakeNse(AS_OF)
    engine, runner = build_live(":memory:", client=client(fake, tmp_path, max_attempts=1))
    runner.bootstrap(AS_OF)
    fake.block = True
    for _ in range(3):
        runner.poll(AS_OF)
    kinds = [r["kind"] for r in engine.repo.rows("SELECT kind FROM notifications")]
    assert kinds.count("SOURCE_DOWN") == 2                      # one message per source (NSE, BSE), not per poll
    assert engine.source_states()["NSE_API"]["consecutive_failures"] == 3
    assert engine.source_states()["BSE_API"]["consecutive_failures"] == 3
    fake.block = False
    runner.client.breakers.clear()
    runner.poll(AS_OF)
    assert [r["kind"] for r in engine.repo.rows("SELECT kind FROM notifications")].count("SOURCE_RECOVERED") == 2


def test_rate_limiter_spaces_requests():
    import time
    from corpact.http import TokenBucket
    b = TokenBucket(rate=20.0, burst=2)
    t0 = time.perf_counter()
    for _ in range(6):
        b.take()
    assert time.perf_counter() - t0 >= 0.18              # 2 burst + 4 at 20/s


def test_security_outside_our_universe_is_recorded_not_flagged(tmp_path):
    fake = FakeNse(AS_OF)
    engine, runner = build_live(":memory:", client=client(fake, tmp_path))
    runner.bootstrap(AS_OF)
    ev = engine.repo.one("SELECT * FROM events WHERE isin='INE999Z01011'")
    assert ev["status"] == "NOT_HELD"
    # listed under "Not in our books", but silent: the exchanges list hundreds of these a window
    assert not engine.repo.rows("SELECT * FROM notifications WHERE event_id=?", ev["event_id"])


def test_failed_apply_can_be_retried_after_data_is_fixed(tmp_path):
    from conftest import notice
    from corpact.db import connect
    from corpact.engine import Engine
    from corpact.notify import Notifier
    from corpact.seed import seed
    conn = connect(":memory:")
    seed(conn)
    e = Engine(conn, [], Notifier(conn))
    conn.execute("DELETE FROM prices WHERE isin='INE883A01011'")
    e.submit(notice(terms={"ratio_new": "10", "ratio_old": "1"}))
    e.set_clock(date(2026, 12, 23))
    e.run()
    eid = e.repo.one("SELECT event_id FROM events")["event_id"]
    assert e.event(eid).status == "EXCEPTION"
    summ = e.repo.one("SELECT details FROM notifications WHERE kind='EXCEPTION'")["details"]
    assert "PlanError" not in summ.split('"summary"')[1][:200]           # plain words, no exception class
    conn.execute("INSERT INTO prices VALUES('INE883A01011','2026-12-22','141000')")
    assert e.retry(eid) == "COMPLETED"
