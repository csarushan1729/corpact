"""Outbound webhooks, API key auth, idempotency, SSE stream, live mode over HTTP."""
import json
import threading
from datetime import date

import httpx
import pytest
from conftest import notice
from fake_nse import FakeNse
from fastapi.testclient import TestClient

from corpact.api import create_app
from corpact.db import connect
from corpact.engine import Engine
from corpact.http import HttpClient
from corpact.notify import Notifier
from corpact.seed import seed
from corpact.webhooks import MAX_ATTEMPTS, WebhookDispatcher, verify


class Receiver:
    def __init__(self, fail_first=0, always_fail=False):
        self.got, self.fail_first, self.always = [], fail_first, always_fail

    def __call__(self, req: httpx.Request):
        self.got.append(req)
        if self.always or len(self.got) <= self.fail_first:
            return httpx.Response(500)
        return httpx.Response(204)


def engine_with(receiver, clock):
    conn = connect(":memory:")
    seed(conn)
    e = Engine(conn, [], Notifier(conn))
    e.webhooks = WebhookDispatcher(conn, e.lock, transport=httpx.MockTransport(receiver), clock=clock)
    e.notifier.channels.append(e.webhooks)
    e.set_clock(date(2026, 12, 23))
    return e


def test_webhook_signed_delivery_with_retry():
    now = [1_800_000_000.0]
    rx = Receiver(fail_first=1)
    e = engine_with(rx, lambda: now[0])
    sub = e.webhooks.subscribe("https://hooks.example.com/ca", min_severity="info", kinds=["APPLIED"])
    e.submit(notice(terms={"ratio_new": "10", "ratio_old": "1"}))
    e.run()
    assert e.webhooks.drain() == 1 and len(rx.got) == 1          # first attempt -> 500
    d = e.webhooks.deliveries(sub["id"])[0]
    assert d["status"] == "RETRYING" and d["attempts"] == 1
    assert e.webhooks.drain() == 0                                 # not due yet (backoff)
    now[0] += 11
    assert e.webhooks.drain() == 1
    req = rx.got[-1]
    assert e.webhooks.deliveries(sub["id"])[0]["status"] == "DELIVERED"
    body = req.content
    assert verify(sub["secret"], req.headers["X-Corpact-Timestamp"], body, req.headers["X-Corpact-Signature"],
                  tolerance_s=10**10)
    assert not verify("whsec_wrong", req.headers["X-Corpact-Timestamp"], body, req.headers["X-Corpact-Signature"],
                      tolerance_s=10**10)
    payload = json.loads(body)
    assert payload["kind"] == "APPLIED" and payload["event_id"] == "CA-20261223-MRF-SPLIT"
    assert req.headers["X-Corpact-Event"] == "APPLIED"


def test_webhook_goes_dead_after_max_attempts():
    now = [1_800_000_000.0]
    rx = Receiver(always_fail=True)
    e = engine_with(rx, lambda: now[0])
    sub = e.webhooks.subscribe("https://hooks.example.com/x", min_severity="critical")
    e.notifier.send(__import__("corpact.notify", fromlist=["Notification"]).Notification(
        kind="EXCEPTION", severity="critical", title="t"))
    for _ in range(MAX_ATTEMPTS):
        e.webhooks.drain()
        now[0] += 10_000
    d = e.webhooks.deliveries(sub["id"])[0]
    assert d["status"] == "DEAD" and d["attempts"] == MAX_ATTEMPTS and d["last_status"] == 500


def test_severity_and_kind_filters():
    rx = Receiver()
    e = engine_with(rx, lambda: 1.0)
    e.webhooks.subscribe("https://h.example.com/crit", min_severity="critical")
    e.submit(notice(terms={"ratio_new": "10", "ratio_old": "1"}))
    e.run()                                                        # APPLIED is info -> filtered out
    assert e.repo.one("SELECT count(*) n FROM webhook_deliveries")["n"] == 0


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("CORPACT_API_KEY", "k-123")
    return TestClient(create_app(str(tmp_path / "a.db"), mode="demo", start_background=False))


def test_api_key_required_for_writes(demo):
    assert demo.get("/api/state").json()["api_key_required"] is True
    assert demo.post("/api/clock/today").status_code == 401
    assert demo.post("/api/clock/today", headers={"X-API-Key": "nope"}).status_code == 401
    assert demo.post("/api/clock/today", headers={"X-API-Key": "k-123"}).status_code == 200


def test_idempotency_key(demo):
    h = {"X-API-Key": "k-123", "Idempotency-Key": "abc-1"}
    body = {"source": "OPS", "tier": 1, "source_ref": "m1", "ca_type": "DELISTING", "symbol": "YESBANK",
            "ex_date": "2026-12-18"}
    a = demo.post("/api/notices", json=body, headers=h).json()
    b = demo.post("/api/notices", json=body | {"source_ref": "m2"}, headers=h).json()
    assert a["outcome"] == "new" and b["idempotent_replay"] is True
    assert demo.get("/api/state").json()["notices"] == 1


def test_webhook_endpoints(demo):
    h = {"X-API-Key": "k-123"}
    r = demo.post("/api/webhooks", json={"url": "https://hooks.example.com/z"}, headers=h)
    assert r.status_code == 201 and r.json()["secret"].startswith("whsec_")
    listed = demo.get("/api/webhooks").json()
    assert listed[0]["secret"].startswith("whsec_…")             # never shown again in full
    assert demo.post("/api/webhooks", json={"url": "ftp://x"}, headers=h).status_code == 422
    assert demo.delete(f"/api/webhooks/{listed[0]['id']}", headers=h).status_code == 200


def test_sse_stream_pushes_notifications(tmp_path):
    """Real server (the test client can't consume an endless stream)."""
    import socket
    import time

    import uvicorn
    app = create_app(str(tmp_path / "s.db"), mode="demo", start_background=False)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        engine = app.state.engine
        threading.Timer(0.4, lambda: engine.cycle(date(2026, 12, 18))).start()
        lines = []
        with httpx.stream("GET", f"http://127.0.0.1:{port}/api/stream?since=0", timeout=10) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            for line in r.iter_lines():
                lines.append(line)
                if line.startswith("data:"):
                    break
        assert "event: notification" in lines
        assert json.loads(lines[-1][5:])["kind"] in {"ANNOUNCED", "PENDING", "UNPARSED", "EXCEPTION"}
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_live_mode_over_http(tmp_path):
    fake = FakeNse(date.today())
    cl = HttpClient(archive_dir=tmp_path / "raw", transport=fake.transport(), sleep=lambda s: None,
                    rate_per_host=1000.0)
    c = TestClient(create_app(str(tmp_path / "l.db"), mode="live", live_client=cl, start_background=False))
    assert c.get("/api/state").json()["mode"] == "live"
    boot = c.post("/api/live/poll").json()["bootstrap"]
    assert boot["security_master"]["added"] == 6 and boot["poll"]["nse_rows"] == 7
    h = c.get("/api/sources/health").json()
    assert h["sources"]["NSE_API"]["state"] == "UP"
    assert h["http"]["www.nseindia.com"]["ok"] >= 1 and h["http"]["www.nseindia.com"]["breaker"] == "closed"
    assert c.post("/api/clock/advance").status_code == 409        # demo-only endpoint
    evs = c.get("/api/events").json()
    assert len(evs) == 6                    # 5 from NSE (merged with BSE) + 1 SME company only BSE lists
    assert [e for e in evs if e["isin"] == "INE998Z01013"][0]["status"] == "NOT_HELD"
    smeco = [e for e in evs if e["isin"] == "INE999Z01011"][0]
    assert smeco["status"] == "NOT_HELD" and smeco["symbol"] == "SMECO" and smeco["in_master"] is False


def test_slack_format_and_test_message():
    rx = Receiver()
    e = engine_with(rx, lambda: 1.0)
    sub = e.webhooks.subscribe("https://hooks.slack.example/x", fmt="slack")
    e.webhooks.send_test(sub["id"])
    e.webhooks.drain()
    body = json.loads(rx.got[0].content)
    assert set(body) == {"text"} and "corpact test message" in body["text"] and "WHAT HAPPENED" in body["text"]
    with pytest.raises(ValueError):
        e.webhooks.subscribe("https://x.example", fmt="xml")


def test_messaging_and_notification_actions_over_api(tmp_path):
    c = TestClient(create_app(str(tmp_path / "m.db"), mode="demo", start_background=False))
    c.post("/api/clock/today")
    for _ in range(2):
        c.post("/api/clock/advance")                          # -> 22 Dec: RELIANCE bonus applied
    applied = [n for n in c.get("/api/notifications").json() if n["kind"] == "APPLIED"
               and n["event_id"] == "CA-20261222-RELIANCE-BONUS"][0]
    assert applied["event_status"] == "COMPLETED" and applied["event_applied"] is True
    assert c.post("/api/events/CA-20261222-RELIANCE-BONUS/reverse", json={"reason": "test"}).status_code == 200
    rev = c.get("/api/notifications").json()[0]
    assert rev["kind"] == "REVERSED" and rev["event_status"] == "ON_HOLD"
    assert "Positions" in rev["details"]["fixed"]
    r = c.post("/api/events/CA-20261222-RELIANCE-BONUS/reapply", json={"note": "ok"}).json()
    assert r["status"] == "COMPLETED"
    assert c.post("/api/events/CA-20261222-RELIANCE-BONUS/reapply", json={}).status_code == 409
    m = c.get("/api/messaging").json()
    assert {ch["name"] for ch in m["channels"]} >= {"Dashboard feed", "Webhooks"}
    assert any(x["kind"] == "REVERSED" for x in m["counts"])
    wid = c.post("/api/webhooks", json={"url": "https://hooks.example.com/t", "format": "slack"}).json()["id"]
    assert c.post(f"/api/webhooks/{wid}/test").json()["status"] == "queued"
    assert c.get(f"/api/webhooks/{wid}/deliveries").json()[0]["kind"] == "TEST"
