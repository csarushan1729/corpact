from datetime import date
from pathlib import Path

import pytest

from corpact.models import CAType
from corpact.sources.mt564 import Mt564Source, parse_message, split_messages, swift_num
from corpact.sources.nse_csv import NseCsvSource, parse_purpose
from corpact.sources.vendor_json import VendorJsonSource

FEEDS = Path(__file__).resolve().parent.parent / "samples" / "feeds"
SYMS = {"RELIANCE": "INE002A01018", "MRF": "INE883A01011", "INFY": "INE009A01021", "TCS": "INE467B01029",
        "ITC": "INE154A01025", "BHARTIARTL": "INE397D01024"}


@pytest.mark.parametrize("purpose,fv,ca,terms", [
    ("Interim Dividend - Rs 10.50 Per Share", "5", CAType.CASH_DIVIDEND, {"amount": "10.5", "currency": "INR"}),
    ("Special Dividend - Rs 25 Per Share", "5", CAType.CASH_DIVIDEND, {"amount": "25", "currency": "INR", "special": True}),
    ("Bonus 1:1", "10", CAType.BONUS_ISSUE, {"ratio_new": "1", "ratio_old": "1"}),
    ("Bonus 2:4", "10", CAType.BONUS_ISSUE, {"ratio_new": "1", "ratio_old": "2"}),
    ("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", "10", CAType.STOCK_SPLIT,
     {"ratio_new": "5", "ratio_old": "1"}),
    ("Consolidation of shares From Rs 2/- To Rs 20/-", "2", CAType.REVERSE_SPLIT, {"ratio_new": "1", "ratio_old": "10"}),
    ("Rights 1:14 @ Premium Rs 553/-", "5", CAType.RIGHTS_ISSUE,
     {"ratio_new": "1", "ratio_old": "14", "subscription_price": "558"}),
    ("Demerger", "1", CAType.SPIN_OFF, {}),
])
def test_nse_purpose_parsing(purpose, fv, ca, terms):
    got_ca, got_terms = parse_purpose(purpose, fv)
    assert got_ca == ca and got_terms == terms


def test_nse_unknown_purpose_is_none():
    assert parse_purpose("Capital Reduction", "10") == (None, {})


def test_nse_file_respects_publication_date_and_skips_non_ca():
    src = NseCsvSource(FEEDS / "nse")
    early = src.fetch(date(2026, 12, 17), SYMS.get)
    assert early.notices == []
    res = src.fetch(date(2026, 12, 18), SYMS.get)
    types = {n.symbol: n.ca_type for n in res.notices}
    assert types["RELIANCE"] == "BONUS_ISSUE" and types["MRF"] == "STOCK_SPLIT"
    assert any("Annual General Meeting" in s for s in res.skipped)
    buyback = next(n for n in res.notices if n.symbol == "TCS")
    assert "voluntary" in buyback.parse_error


def test_swift_numbers():
    assert str(swift_num("21,5")) == "21.5" and str(swift_num("2,")) == "2" and str(swift_num("155,")) == "155"


def test_mt564_dividend_and_amendment():
    src = Mt564Source(FEEDS / "mt564")
    first = src.fetch(date(2026, 12, 18), SYMS.get).notices
    div = next(n for n in first if n.ca_type == "CASH_DIVIDEND")
    assert div.terms == {"currency": "INR", "amount": "21.5"}
    assert (div.ex_date, div.record_date, div.pay_date) == ("2026-12-22", "2026-12-22", "2026-12-29")
    later = src.fetch(date(2026, 12, 23), SYMS.get).notices
    repl = [n for n in later if n.function == "AMEND"]
    assert len(repl) == 1 and repl[0].terms["amount"] == "22" and repl[0].source_ref == div.source_ref


def test_mt564_spinoff_and_merger_take_delivered_security():
    notices = Mt564Source(FEEDS / "mt564").fetch(date(2026, 12, 21), SYMS.get).notices
    soff = next(n for n in notices if n.ca_type == "SPIN_OFF")
    assert soff.terms["new_isin"] == "INE379A01028" and soff.terms["new_symbol"] == "ITCHOTELS"
    assert (soff.terms["ratio_new"], soff.terms["ratio_old"]) == ("1", "10")
    mrg = next(n for n in notices if n.ca_type == "MERGER")
    assert mrg.terms["acquirer_isin"] == "INE092T01019"
    assert (mrg.terms["ratio_new"], mrg.terms["ratio_old"]) == ("31", "20")      # 155:100 reduced


def test_mt564_bonus_adex_vs_newo():
    base = ":16R:GENL\n:20C::CORP//X\n:23G:NEWM\n:22F::CAEV//BONU\n:16S:GENL\n:35B:ISIN INE002A01018\nRIL\n"
    p = parse_message(base + ":92D::ADEX//1,/1,\n")
    assert (p["terms"]["ratio_new"], p["terms"]["ratio_old"]) == ("1", "1")


def test_mt564_malformed_message_becomes_unparsed(tmp_path):
    (tmp_path / "20261218T0700_x.txt").write_text(":16R:GENL\n:23G:NEWM\n-}\n")
    res = Mt564Source(tmp_path).fetch(date(2026, 12, 18), SYMS.get)
    assert res.notices[0].parse_error.startswith("MT564: missing")


def test_split_messages_counts():
    text = (FEEDS / "mt564" / "20261218T0700_custodian.txt").read_text()
    assert len(split_messages(text)) == 3


def test_vendor_feed_filters_by_receipt_time_and_maps_fields():
    a = VendorJsonSource(FEEDS / "vendors" / "vendor_a.jsonl", "VENDOR_A")
    assert len(a.fetch(date(2026, 12, 18), SYMS.get).notices) == 2
    notices = a.fetch(date(2026, 12, 21), SYMS.get).notices
    rights = next(n for n in notices if n.ca_type == "RIGHTS_ISSUE")
    assert rights.isin == "INE397D01024"            # resolved from ticker
    assert rights.terms["subscription_price"] == "558" and rights.terms["ratio_old"] == "14"
