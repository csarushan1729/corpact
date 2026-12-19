from fastapi.testclient import TestClient

from corpact.api import create_app


def test_api_walkthrough(tmp_path):
    c = TestClient(create_app(str(tmp_path / "t.db")))
    assert c.get("/").status_code == 200
    assert c.post("/api/demo/reset").json()["clock"] == "2026-12-18"
    r = c.post("/api/clock/today").json()
    assert r["ingest"]["new"] == 9
    for _ in range(3):                                         # -> 23 Dec
        c.post("/api/clock/advance")
    evs = {e["event_id"]: e for e in c.get("/api/events").json()}
    assert evs["CA-20261223-TCS-DIV"]["status"] == "EXCEPTION"   # API never auto-resolves
    tr = c.post("/api/events/CA-20261223-TCS-DIV/resolve", json={"source": "VENDOR_A", "note": "IR"}).json()
    assert tr["new_status"] == "CONFIRMED"
    assert c.get("/api/events/CA-20261223-TCS-DIV").json()["event"]["status"] == "PARTIALLY_APPLIED"
    detail = c.get("/api/events/CA-20261222-RELIANCE-BONUS").json()
    assert detail["journal"] and detail["notices"]
    p = c.get("/api/prices/INE002A01018").json()
    assert p["factors"][0]["factor"].startswith("0.5")
    pushed = c.post("/api/notices", json={"source": "OPS", "tier": 1, "source_ref": "manual-1", "ca_type": "DELISTING",
                                          "symbol": "YESBANK", "ex_date": "2026-12-23"}).json()
    assert pushed["outcome"] == "new" and pushed["event"]["status"] == "AWAITING_APPROVAL"   # delistings need sign-off
    eid = pushed["event"]["event_id"]
    ev = c.get(f"/api/events/{eid}").json()["event"]
    assert any("a delisting" in r for r in ev["approval_reasons"])
    assert c.post(f"/api/events/{eid}/approve", json={"note": "confirmed with exchange"}).json()["status"] == "COMPLETED"
    rv = c.post("/api/events/CA-20261223-MRF-SPLIT/reverse", json={"reason": "test"})
    assert rv.status_code == 200
    assert c.get("/api/events/CA-20261223-MRF-SPLIT").json()["event"]["status"] == "ON_HOLD"
