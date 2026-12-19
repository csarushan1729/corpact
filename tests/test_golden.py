from conftest import notice

DIV = dict(ca_type="CASH_DIVIDEND", isin="INE467B01029", ex="2026-12-23", pay="2026-12-29")


def status(eng, eid=None):
    r = eng.repo.one("SELECT * FROM events" + (" WHERE event_id=?" if eid else ""), *([eid] if eid else []))
    return r["status"]


def test_single_secondary_source_waits(eng):
    eng.submit(notice("VENDOR_A", 2, "a1", terms={"amount": "24"}, **DIV))
    assert status(eng) == "PENDING_CONFIRMATION"


def test_two_agreeing_vendors_confirm(eng):
    eng.submit(notice("VENDOR_A", 2, "a1", terms={"amount": "24"}, **DIV))
    eng.submit(notice("VENDOR_B", 2, "b1", terms={"amount": "24.00"}, **DIV))   # 24 == 24.00
    assert status(eng) == "CONFIRMED"


def test_vendor_conflict_goes_to_exception_and_is_not_applied(eng):
    eng.submit(notice("VENDOR_A", 2, "a1", terms={"amount": "24"}, **DIV))
    eng.submit(notice("VENDOR_B", 2, "b1", terms={"amount": "42"}, **DIV))
    assert status(eng) == "EXCEPTION"
    eng.set_clock(__import__("datetime").date(2026, 12, 23))
    assert eng.run() == []
    assert not eng.repo.rows("SELECT * FROM price_factors WHERE isin='INE467B01029'")


def test_primary_source_overrides_secondary_with_warning(eng):
    eng.submit(notice("VENDOR_A", 2, "a1", terms={"amount": "42"}, **DIV))
    eng.submit(notice("CUSTODIAN_MT564", 1, "c1", terms={"amount": "24"}, **DIV))
    ev = eng.event(eng.repo.one("SELECT event_id FROM events")["event_id"])
    assert ev.status == "CONFIRMED" and ev.terms["amount"] == "24"
    assert any("primary source" in f.get("text", "") for f in ev.flags)


def test_field_level_merge_across_sources(eng):
    spin = dict(ca_type="SPIN_OFF", isin="INE154A01025", ex="2026-12-24")
    eng.submit(notice("NSE", 1, "n1", terms={}, **spin))
    assert status(eng) == "PENDING_CONFIRMATION"           # incomplete
    eng.submit(notice("CUSTODIAN_MT564", 1, "c1", terms={"ratio_new": "1", "ratio_old": "10",
               "new_isin": "INE379A01028", "new_symbol": "ITCHOTELS", "child_ref_price": "150"}, **spin))
    assert status(eng) == "CONFIRMED"
    assert eng.repo.one("SELECT count(*) n FROM events")["n"] == 1


def test_ratios_normalised_before_comparison(eng):
    from corpact.money import reduce_ratio
    assert reduce_ratio("10", "5") == reduce_ratio("2", "1") == ("2", "1")


def test_duplicate_notice_is_idempotent(eng):
    n = notice("NSE", 1, "n1", terms={"ratio_new": "10", "ratio_old": "1"})
    assert eng.submit(n) == "new"
    assert eng.submit(n) == "duplicate"
    assert eng.repo.one("SELECT count(*) n FROM notices")["n"] == 1


def test_secondary_cancel_ignored_primary_cancel_wins(eng):
    t = {"ratio_new": "10", "ratio_old": "1"}
    eng.submit(notice("NSE", 1, "n1", terms=t))
    eng.submit(notice("VENDOR_A", 2, "a1", terms=t))
    eng.submit(notice("VENDOR_A", 2, "a1", terms=t, function="CANCEL", received="2026-12-19"))
    assert status(eng) == "CONFIRMED"
    eng.submit(notice("NSE", 1, "n1", terms=t, function="CANCEL", received="2026-12-19"))
    assert status(eng) == "CANCELLED"


def test_amendment_before_processing_bumps_version(eng):
    eng.submit(notice("CUSTODIAN_MT564", 1, "c1", terms={"amount": "20"}, **DIV))
    eng.submit(notice("CUSTODIAN_MT564", 1, "c1", terms={"amount": "21"}, function="AMEND",
                      received="2026-12-19T10:00", **DIV))
    ev = eng.event(eng.repo.one("SELECT event_id FROM events")["event_id"])
    assert ev.version == 2 and ev.terms["amount"] == "21" and ev.status == "CONFIRMED"
    assert eng.repo.one("SELECT count(*) n FROM notifications WHERE kind='AMENDED'")["n"] == 1


def test_manual_resolution(eng):
    eng.submit(notice("VENDOR_A", 2, "a1", terms={"amount": "24"}, **DIV))
    eng.submit(notice("VENDOR_B", 2, "b1", terms={"amount": "42"}, **DIV))
    eid = eng.repo.one("SELECT event_id FROM events")["event_id"]
    eng.resolve(eid, source="VENDOR_A", note="checked with IR")
    ev = eng.event(eid)
    assert ev.status == "CONFIRMED" and ev.terms["amount"] == "24"
