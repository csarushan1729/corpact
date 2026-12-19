from datetime import date
from decimal import Decimal as Dec

from conftest import notice, pos, snapshot

from corpact.app import build, run_demo
from corpact.handlers import HANDLERS, Check
from corpact.models import CAType

INFY, MRF = "INE009A01021", "INE883A01011"
SPLIT = {"ratio_new": "10", "ratio_old": "1"}


def div(amount, function="NEW", received="2026-12-18"):
    return notice("CUSTODIAN_MT564", 1, "INFYDIV", "CASH_DIVIDEND", INFY, "2026-12-22",
                  {"amount": amount, "currency": "INR"}, function=function, pay="2026-12-29", received=received)


def test_amendment_after_processing_reverses_and_reapplies(eng):
    eng.submit(div("21.5"))
    eng.set_clock(date(2026, 12, 22))
    eng.run()
    assert Dec(eng.repo.one("SELECT gross FROM entitlements WHERE account_id='ALPHA_FUND'")["gross"]) == 53750
    eng.set_clock(date(2026, 12, 23))
    eng.submit(div("22", "AMEND", "2026-12-23T08:00"))
    assert Dec(eng.repo.one("SELECT gross FROM entitlements WHERE account_id='ALPHA_FUND'")["gross"]) == 55000
    assert eng.repo.one("SELECT count(*) n FROM price_factors WHERE isin=?", INFY)["n"] == 1
    assert Dec(eng.repo.one("SELECT limit_price FROM orders WHERE order_id='ORD-1003'")["limit_price"]) == Dec("1558")
    j = eng.repo.one("SELECT count(*) n, sum(reversed_by IS NOT NULL) r FROM journal")
    assert j["r"] == 3 and j["n"] == 6       # factor + bulk entitlements insert + order, each way
    kinds = [r["kind"] for r in eng.repo.rows("SELECT kind FROM notifications ORDER BY id")]
    assert kinds[-3:] == ["REVERSED", "AMENDED", "APPLIED"]
    ev = eng.event(eng.repo.one("SELECT event_id FROM events")["event_id"])
    assert ev.version == 2 and ev.status == "PARTIALLY_APPLIED"


def test_cancellation_after_processing_restores_exact_state(eng):
    before = snapshot(eng)
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    assert snapshot(eng) != before
    eng.submit(notice(terms=SPLIT, function="CANCEL", received="2026-12-23T12:00"))
    assert snapshot(eng) == before
    assert eng.repo.one("SELECT status FROM events")["status"] == "CANCELLED"


def test_reversal_after_later_trade_removes_only_its_delta(eng):
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    eng.conn.execute("UPDATE positions SET quantity='200' WHERE account_id='ALPHA_FUND' AND isin=?", (MRF,))
    warnings = eng.reverse(eng.repo.one("SELECT event_id FROM events")["event_id"], "test")
    assert any("removed only this event's delta" in w for w in warnings)
    assert pos(eng, "ALPHA_FUND", MRF)["quantity"] == "65"        # 200 - (150 - 15)
    assert eng.repo.one("SELECT status FROM events")["status"] == "ON_HOLD"     # held after manual reversal


def test_running_twice_is_idempotent(eng):
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    n = eng.repo.one("SELECT count(*) n FROM journal")["n"]
    assert eng.run() == []
    assert eng.repo.one("SELECT count(*) n FROM journal")["n"] == n


def test_preview_is_a_dry_run(eng):
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    before = snapshot(eng)
    [p] = eng.preview(eng.repo.one("SELECT event_id FROM events")["event_id"])
    assert p.ok and p.dry_run and "Positions" in p.impacts
    assert snapshot(eng) == before and eng.repo.one("SELECT count(*) n FROM journal")["n"] == 0


def test_failed_verification_rolls_back(eng, monkeypatch):
    h = HANDLERS[CAType.STOCK_SPLIT]
    monkeypatch.setattr(h, "verify", lambda *a: [Check("forced failure", False)])
    before = snapshot(eng)
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    [r] = eng.run()
    assert not r.ok and "forced failure" in r.error
    assert snapshot(eng) == before
    assert eng.repo.one("SELECT status FROM events")["status"] == "EXCEPTION"


def test_late_confirmation_is_applied_and_flagged(eng):
    t = {"ratio_new": "1", "ratio_old": "10"}
    eng.submit(notice("VENDOR_A", 2, "v", "REVERSE_SPLIT", "INE528G01035", terms=t))
    eng.set_clock(date(2026, 12, 23))
    assert eng.run() == []
    assert eng.repo.one("SELECT count(*) n FROM notifications WHERE title LIKE '%NOT applied%'")["n"] == 1
    eng.set_clock(date(2026, 12, 24))
    eng.submit(notice("CUSTODIAN_MT564", 1, "c", "REVERSE_SPLIT", "INE528G01035", terms=t, received="2026-12-24"))
    eng.run()
    body = eng.repo.one("SELECT body FROM notifications WHERE kind='APPLIED'")["body"]
    assert "Applied LATE" in body


def test_full_demo_week():
    eng = build(":memory:")
    run_demo(eng)
    statuses = {r["event_id"]: r["status"] for r in eng.repo.rows("SELECT event_id, status FROM events")}
    assert len(statuses) == 9 and set(statuses.values()) == {"COMPLETED"}
    assert eng.repo.one("SELECT count(*) n FROM positions WHERE CAST(quantity AS REAL) < 0")["n"] == 0
    assert eng.repo.one("SELECT count(*) n FROM journal WHERE reversed_by IS NOT NULL")["n"] == 3
    kinds = {r["kind"] for r in eng.repo.rows("SELECT DISTINCT kind FROM notifications")}
    assert {"APPLIED", "EXCEPTION", "AMENDED", "REVERSED", "UNPARSED", "PENDING"} <= kinds
    # every applied notification passed every verification check
    import json
    for r in eng.repo.rows("SELECT details FROM notifications WHERE kind='APPLIED'"):
        assert all(c["passed"] for c in json.loads(r["details"])["checks"])


def test_undo_message_lists_what_was_restored_and_reapply_rebuilds_same_state(eng):
    eng.submit(notice(terms=SPLIT))
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    applied = snapshot(eng)
    eid = eng.repo.one("SELECT event_id FROM events")["event_id"]
    eng.reverse(eid, "registrar says terms are wrong")
    assert eng.event(eid).status == "ON_HOLD"
    msg = eng.repo.one("SELECT * FROM notifications WHERE kind='REVERSED'")
    det = __import__("json").loads(msg["details"])
    assert "Undone by a person: registrar says terms are wrong" in det["happened"][0]
    assert any("ALPHA_FUND MRF: quantity 150 → 15" in x for x in det["fixed"]["Positions"])
    assert any("removed; history back to raw prices" in x for x in det["fixed"]["Price history"])
    assert "WHAT I UNDID" in msg["body"]
    assert eng.run() == []                                    # held: not re-applied by the scheduler
    eng.submit(notice("VENDOR_A", 2, "va", terms=SPLIT))     # new source info doesn't lift a human hold
    assert eng.event(eid).status == "ON_HOLD"
    eng.reapply(eid)
    assert eng.event(eid).status == "COMPLETED"
    assert snapshot(eng) == applied


def test_undo_keeps_earlier_ops_decision(eng):
    tcs = dict(ca_type="CASH_DIVIDEND", isin="INE467B01029", ex="2026-12-23", pay="2026-12-29")
    eng.submit(notice("VENDOR_A", 2, "a", terms={"amount": "24"}, **tcs))
    eng.submit(notice("VENDOR_B", 2, "b", terms={"amount": "42"}, **tcs))
    eid = eng.repo.one("SELECT event_id FROM events")["event_id"]
    eng.set_clock(date(2026, 12, 23))
    eng.resolve(eid, source="VENDOR_A")
    eng.reverse(eid, "test")
    eng.reapply(eid)
    assert eng.event(eid).terms["amount"] == "24" and eng.event(eid).status == "PARTIALLY_APPLIED"


def test_change_decision_before_and_after_application(eng):
    from decimal import Decimal as D_
    tcs = dict(ca_type="CASH_DIVIDEND", isin="INE467B01029", ex="2026-12-23", pay="2026-12-29")
    eng.submit(notice("VENDOR_A", 2, "a", terms={"amount": "24"}, **tcs))
    eng.submit(notice("VENDOR_B", 2, "b", terms={"amount": "42"}, **tcs))
    eid = eng.repo.one("SELECT event_id FROM events")["event_id"]
    eng.resolve(eid, source="VENDOR_B", note="first look")              # 18 Dec: before ex-date
    assert eng.event(eid).status == "CONFIRMED" and eng.event(eid).terms["amount"] == "42"
    msg = eng.repo.one("SELECT details FROM notifications ORDER BY id DESC LIMIT 1")["details"]
    assert "Nothing changes yet" in msg and "runs automatically on 23 Dec 2026" in msg
    eng.resolve(eid, source="VENDOR_A", note="checked filing")          # change of mind, still not applied
    assert eng.event(eid).terms["amount"] == "24"
    assert eng.repo.one("SELECT title FROM notifications ORDER BY id DESC LIMIT 1")["title"].endswith("decision changed")
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    g = lambda: D_(eng.repo.one("SELECT gross FROM entitlements WHERE account_id='ALPHA_FUND'")["gross"])  # noqa: E731
    assert g() == 800 * 24
    eng.resolve(eid, source="VENDOR_B", note="registrar corrected it")  # after application
    assert g() == 800 * 42 and eng.event(eid).status == "PARTIALLY_APPLIED"
    kinds = [r["kind"] for r in eng.repo.rows("SELECT kind FROM notifications ORDER BY id")][-3:]
    assert kinds == ["REVERSED", "AMENDED", "APPLIED"]



def test_approval_policy_gates_and_correction_needs_reapproval(eng):
    eng.set_policy({})                                            # default rules
    t = {"acquirer_isin": "INE092T01019", "ratio_new": "155", "ratio_old": "100", "cash_per_share": "0"}
    eng.submit(notice("CUSTODIAN_MT564", 1, "m", "MERGER", "INE043D01016", "2026-12-24", t))
    eid = eng.repo.one("SELECT event_id FROM events")["event_id"]
    eng.run()
    assert eng.event(eid).status == "AWAITING_APPROVAL"         # structural -> needs a person, ahead of time
    msg = eng.repo.one("SELECT * FROM notifications WHERE kind='APPROVAL'")
    assert "needs your approval before it is applied on 24 Dec 2026" in msg["body"]
    assert not eng.repo.rows("SELECT 1 FROM notifications WHERE kind='ANNOUNCED'")   # no misleading "automatic"
    eng.approve(eid, "checked the scheme")
    assert eng.event(eid).status == "CONFIRMED"
    eng.set_clock(date(2026, 12, 24))
    eng.run()
    assert eng.event(eid).status == "COMPLETED"
    # a correction after application: undone, then waits for approval again
    eng.submit(notice("CUSTODIAN_MT564", 1, "m", "MERGER", "INE043D01016", "2026-12-24",
                      {**t, "ratio_new": "160"}, function="AMEND", received="2026-12-24T12:00"))
    assert eng.event(eid).status == "AWAITING_APPROVAL"
    assert eng.repo.one("SELECT quantity FROM positions WHERE account_id='ALPHA_FUND' AND isin='INE043D01016'")
    body = eng.repo.one("SELECT body FROM notifications WHERE kind='APPROVAL' ORDER BY id DESC")["body"]
    assert "corrected, so it needs your approval again" in body
    eng.approve(eid, "new ratio confirmed")
    assert eng.event(eid).status == "COMPLETED"


def test_routine_action_is_automatic_under_policy(eng):
    eng.set_policy({})
    eng.submit(notice(ca_type="BONUS_ISSUE", isin="INE002A01018", ex="2026-12-22",
                      terms={"ratio_new": "1", "ratio_old": "1"}))
    eng.set_clock(date(2026, 12, 22))
    eng.run()
    assert eng.repo.one("SELECT status FROM events")["status"] == "COMPLETED"
    assert not eng.repo.rows("SELECT 1 FROM notifications WHERE kind='APPROVAL'")
