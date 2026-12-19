"""Uploading your own holdings: checking the file, all-or-nothing, and recalculating every action."""
from datetime import date
from decimal import Decimal as Dec

from fastapi.testclient import TestClient

from corpact.api import create_app
from corpact.book import TEMPLATE, parse_book
from corpact.db import Repo, connect
from corpact.seed import seed


def repo():
    conn = connect(":memory:")
    seed(conn)
    return Repo(conn)


def errors(text):
    return [(e["row"], e["column"]) for e in parse_book(text, repo()).errors]


# ---------------------------------------------------------------- reading the file
def test_template_is_valid():
    b = parse_book(TEMPLATE, repo())
    assert not b.errors and len(b.holdings) == 3 and b.accounts == ["MY_FUND", "RAO_FAMILY"]
    assert b.tds == {"MY_FUND": 0, "RAO_FAMILY": Dec("0.1")}


def test_loose_headers_symbols_and_isins():
    text = ("Portfolio;Ticker;Qty;Avg Price;TDS %\n"
            "Fund A;NSE:RELIANCE;1,000;₹1,450.50;0\n"
            "Fund A;INE009A01021;250;;0%\n"
            "Fund A;ITC.NS;10;400;\n"
            "Fund B;zomato;5;;\n")                     # old ticker still resolves (security master history)
    b = parse_book(text, repo())
    assert not b.errors, b.errors
    assert [(h.symbol, h.quantity, h.avg_cost) for h in b.holdings][:2] == [("RELIANCE", 1000, Dec("1450.50")),
                                                                         ("INFY", 250, None)]


def test_every_problem_reported_with_its_row():
    text = ("account,symbol,quantity,avg_cost,tds_rate\n"
            "A,RELIANCEE,10,,\n"          # 2 typo -> suggestion
            "A,INFY,-5,,\n"               # 3 short
            "A,ITC,10.5,,\n"              # 4 fraction
            "A,MRF,10,abc,\n"             # 5 bad cost
            "B,TCS,10,,0.1\n"             # 6 TDS written as a fraction
            "B,INFY,10,,10\n"             # 7 fine
            "B,ITC,10,,20\n"              # 8 second rate for B
            "B,INFY,5,,10\n"              # 9 duplicate of row 7
            ",TCS,1,,\n"                  # 10 no account
            "A,INE000000000,1,,\n")       # 11 unknown ISIN
    assert errors(text) == [(2, "symbol"), (3, "quantity"), (4, "quantity"), (5, "avg_cost"), (6, "tds_rate"),
                            (8, "tds_rate"), (9, "symbol"), (10, "account"), (11, "symbol")]
    msg = parse_book(text, repo()).errors[0]["message"]
    assert "Did you mean RELIANCE" in msg


def test_missing_columns_and_empty():
    assert parse_book("name,ticker\nA,INFY\n", repo()).errors[0]["message"].startswith("The header row needs columns for")
    assert parse_book("", repo()).errors[0]["message"] == "The file is empty."
    assert parse_book("account,symbol,quantity\n", repo()).errors[0]["message"] == "No holdings found below the header row."


# ---------------------------------------------------------------- loading it
BOOK = ("account,symbol,quantity,avg_cost,tds_rate\n"
        "MY_FUND,RELIANCE,100,1400,0\n"
        "RAO_FAMILY,INFY,1000,1500,10\n")


def demo(tmp_path):
    c = TestClient(create_app(str(tmp_path / "b.db")))
    c.post("/api/demo/reset")
    return c


def test_invalid_upload_changes_nothing(tmp_path):
    c = demo(tmp_path)
    before = c.get("/api/positions").json()
    r = c.post("/api/book", json={"csv": BOOK + "MY_FUND,NOPE,1,,\n"})
    assert r.status_code == 422 and r.json()["detail"]["errors"][0]["row"] == 4
    assert c.get("/api/positions").json() == before
    assert c.post("/api/book/check", json={"csv": BOOK}).json()["ok"] is True


def test_load_book_then_run_the_week(tmp_path):
    c = demo(tmp_path)
    c.post("/api/clock/today")
    out = c.post("/api/book", json={"csv": BOOK, "label": "Rao family office"}).json()
    assert out["holdings"] == 2 and out["accounts"] == 2
    pos = {(p["account_id"], p["isin"]): p for p in c.get("/api/positions").json()}
    assert set(pos) == {("MY_FUND", "INE002A01018"), ("RAO_FAMILY", "INE009A01021")}     # sample book gone
    assert c.get("/api/orders").json() == []
    feed = c.get("/api/notifications").json()
    assert feed[-1]["kind"] == "BOOK" and "Rao family office" in feed[-1]["body"]          # the feed starts here
    evs = {e["event_id"]: e["status"] for e in c.get("/api/events").json()}
    assert evs["CA-20261223-MRF-SPLIT"] == "NOT_HELD" and evs["CA-20261223-TCS-DIV"] == "NOT_HELD"   # dispute: not ours
    for _ in range(7):                                                                    # -> 29 Dec
        c.post("/api/clock/advance")
        for e in c.get("/api/events").json():
            if e["status"] == "AWAITING_APPROVAL":
                c.post(f"/api/events/{e['event_id']}/approve", json={"note": "ok"})
    evs = {e["event_id"]: e["status"] for e in c.get("/api/events").json()}
    assert evs["CA-20261224-IDFC-MERGER"] == "NOT_HELD" and evs["CA-20261224-ITC-SPINOFF"] == "NOT_HELD"  # announced later
    pos = {(p["account_id"], p["isin"]): p for p in c.get("/api/positions").json()}
    assert pos[("MY_FUND", "INE002A01018")]["quantity"] == "200"                         # bonus 1:1
    assert Dec(pos[("MY_FUND", "INE002A01018")]["cost_basis"]) == Dec("140000")          # cost unchanged
    ent = c.get("/api/events/CA-20261222-INFY-DIV").json()
    assert ent["event"]["status"] == "COMPLETED"
    cash = {r["account_id"]: Dec(r["balance"]) for r in c.get("/api/cash").json()}
    # 1,000 × ₹22 = ₹22,000: over the ₹10,000 yearly threshold, so 10% TDS -> ₹19,800 credited
    assert cash["RAO_FAMILY"] == Dec("19800")


def test_reload_undoes_the_previous_book_exactly(tmp_path):
    c = demo(tmp_path)
    c.post("/api/clock/today")
    secs_before = {s["isin"]: s for s in c.get("/api/securities").json()}
    for _ in range(3):                                                                    # apply a few actions
        c.post("/api/clock/advance")
        for e in c.get("/api/events").json():
            if e["status"] == "AWAITING_APPROVAL":
                c.post(f"/api/events/{e['event_id']}/approve", json={"note": "ok"})
    assert c.get("/api/prices/INE002A01018").json()["factors"]                           # bonus applied
    c.post("/api/book", json={"csv": "account,symbol,quantity\nX,TCS,10\n"})
    secs_after = {s["isin"]: s for s in c.get("/api/securities").json()}
    # the sample book's actions are undone: MRF's split (not in the new book) leaves no trace
    assert secs_after["INE883A01011"] == secs_before["INE883A01011"]
    assert not c.get("/api/prices/INE883A01011").json()["factors"]
    assert not c.get("/api/prices/INE002A01018").json()["factors"]
    assert {e["status"] for e in c.get("/api/events").json() if e["isin"] != "INE467B01029"} == {"NOT_HELD"}


def test_unheld_disputes_dont_ask_for_decisions(eng):
    """With a real book, a disagreement about a company nobody holds is not your problem."""
    from conftest import notice
    eng.conn.execute("DELETE FROM positions WHERE isin='INE467B01029'")
    eng.conn.execute("DELETE FROM orders WHERE isin='INE467B01029'")
    eng.submit(notice("VENDOR_A", 2, "a", "CASH_DIVIDEND", "INE467B01029", "2026-12-23", {"amount": "24"}))
    eng.submit(notice("VENDOR_B", 2, "b", "CASH_DIVIDEND", "INE467B01029", "2026-12-23", {"amount": "42"}))
    ev = eng.repo.one("SELECT event_id, status FROM events WHERE isin='INE467B01029'")
    assert ev["status"] == "NOT_HELD"
    assert not eng.repo.rows("SELECT 1 FROM notifications WHERE event_id=?", ev["event_id"])
    eng.set_clock(date(2026, 12, 23))
    eng.run()
    assert eng.repo.one("SELECT status FROM events WHERE event_id=?", ev["event_id"])["status"] == "NOT_HELD"
