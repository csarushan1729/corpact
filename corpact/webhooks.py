"""Outbound webhooks: push every notification to subscribers' endpoints.

Delivery contract (what a receiver sees):
  POST <url>
  Content-Type:        application/json
  X-Corpact-Event:     APPLIED | EXCEPTION | AMENDED | ...
  X-Corpact-Delivery:  <delivery id>            (unique; use it to de-duplicate)
  X-Corpact-Timestamp: <unix seconds>
  X-Corpact-Signature: sha256=<hex HMAC-SHA256(secret, f"{timestamp}.{body}")>
  body: the notification as JSON (format "json"), or {"text": ...} for chat tools (format "slack":
        works with Slack, Microsoft Teams, Google Chat and Discord-compatible incoming webhooks)

Receivers verify the signature and reject timestamps older than ~5 minutes (replay
protection). Any 2xx is success. Otherwise the delivery is retried with exponential
backoff (10 s, 30 s, 90 s, ... up to 6 attempts), then marked DEAD; every attempt
is logged and visible at GET /api/webhooks/{id}/deliveries.
Deliveries run on a background worker, so a slow subscriber never blocks processing.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid

import httpx

from .db import now_iso
from .notify import Channel, Notification

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhooks(
    id TEXT PRIMARY KEY, url TEXT NOT NULL, secret TEXT NOT NULL, min_severity TEXT DEFAULT 'info',
    kinds TEXT, active INTEGER DEFAULT 1, created_at TEXT, format TEXT DEFAULT 'json');
CREATE TABLE IF NOT EXISTS webhook_deliveries(
    id TEXT PRIMARY KEY, webhook_id TEXT, notification_id INTEGER, kind TEXT, body TEXT,
    status TEXT, attempts INTEGER DEFAULT 0, next_attempt REAL, last_status INTEGER, last_error TEXT,
    last_ms REAL, created_at TEXT, delivered_at TEXT);
CREATE INDEX IF NOT EXISTS ix_wd_due ON webhook_deliveries(status, next_attempt);
"""
SEVERITY = ["info", "warning", "critical"]
BACKOFF_S = [10, 30, 90, 270, 810]
MAX_ATTEMPTS = 6


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def verify(secret: str, timestamp: str, body: bytes, signature: str, tolerance_s: int = 300) -> bool:
    """Reference receiver-side check (also used in tests)."""
    if abs(time.time() - int(timestamp)) > tolerance_s:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


class WebhookDispatcher(Channel):
    def __init__(self, conn, lock: threading.RLock, transport: httpx.BaseTransport | None = None,
                 clock=time.time):
        self.conn, self.lock, self.clock = conn, lock, clock
        conn.executescript(SCHEMA)
        try:                                            # databases created before `format` existed
            conn.execute("ALTER TABLE webhooks ADD COLUMN format TEXT DEFAULT 'json'")
        except Exception:                               # noqa: BLE001 - column already there
            pass
        self.http = httpx.Client(timeout=httpx.Timeout(5.0, connect=3.0), transport=transport)
        self.wake = threading.Event()
        self.thread: threading.Thread | None = None

    # -- subscriptions ----------------------------------------------------------
    def subscribe(self, url: str, min_severity: str = "info", kinds: list[str] | None = None,
                  secret: str | None = None, fmt: str = "json") -> dict:
        if not url.startswith(("https://", "http://")):
            raise ValueError("url must be http(s)")
        if fmt not in ("json", "slack"):
            raise ValueError("format must be json or slack")
        if min_severity not in SEVERITY:
            raise ValueError(f"min_severity must be one of {SEVERITY}")
        wid, secret = "wh_" + uuid.uuid4().hex[:10], secret or ("whsec_" + secrets.token_hex(16))
        with self.lock:
            self.conn.execute("INSERT INTO webhooks(id, url, secret, min_severity, kinds, active, created_at, format) "
                              "VALUES(?,?,?,?,?,1,?,?)",
                              (wid, url, secret, min_severity, json.dumps(kinds) if kinds else None, now_iso(), fmt))
        return {"id": wid, "url": url, "secret": secret, "min_severity": min_severity, "kinds": kinds, "format": fmt}

    def send_test(self, wid: str) -> str:
        """Queue a sample message to one subscriber, delivered like any real one."""
        if not self.conn.execute("SELECT 1 FROM webhooks WHERE id=? AND active=1", (wid,)).fetchone():
            raise KeyError(wid)
        n = Notification(kind="TEST", severity="info", title="corpact test message",
                         summary="Test message: corporate-action notifications will arrive here.",
                         happened=["This is a test delivery from corpact."],
                         impact=["If you can read this, corporate-action messages will arrive here."],
                         fixed={"Example": ["RELIANCE bonus 1:1: ALPHA_FUND 1,000 → 2,000 sh"]})
        self.send(n, only=wid)
        self.wake.set()
        return "queued"

    def list(self) -> list[dict]:
        return [dict(r) | {"secret": "whsec_…" + r["secret"][-4:]} for r in self.conn.execute(
            "SELECT * FROM webhooks ORDER BY created_at")]

    def delete(self, wid: str) -> bool:
        with self.lock:
            return self.conn.execute("UPDATE webhooks SET active=0 WHERE id=?", (wid,)).rowcount == 1

    def deliveries(self, wid: str, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT id, notification_id, kind, status, attempts, last_status, last_error, last_ms, created_at, "
            "delivered_at FROM webhook_deliveries WHERE webhook_id=? ORDER BY created_at DESC LIMIT ?", (wid, limit))]

    # -- Channel: enqueue ----------------------------------------------------------
    @staticmethod
    def render(n: Notification, fmt: str) -> str:
        if fmt == "slack":
            return json.dumps({"text": "```\n" + n.text(max_lines=10) + "\n```"}, ensure_ascii=False)
        return json.dumps({"id": getattr(n, "id", None), "kind": n.kind, "severity": n.severity,
                           "event_id": n.event_id, "title": n.title, "summary": n.summary, "happened": n.happened, "impact": n.impact,
                           "fixed": n.fixed, "checks": n.checks, "action_needed": n.action_needed, "at": n.at},
                          ensure_ascii=False)

    def send(self, n: Notification, only: str | None = None) -> None:
        subs = self.conn.execute("SELECT * FROM webhooks WHERE active=1" + (" AND id=?" if only else ""),
                                 (only,) if only else ()).fetchall()
        for s in subs:
            if not only and SEVERITY.index(n.severity) < SEVERITY.index(s["min_severity"]):
                continue
            if not only and s["kinds"] and n.kind not in json.loads(s["kinds"]):
                continue
            self.conn.execute("INSERT INTO webhook_deliveries(id, webhook_id, notification_id, kind, body, status, "
                              "next_attempt, created_at) VALUES(?,?,?,?,?,'PENDING',?,?)",
                              ("dlv_" + uuid.uuid4().hex[:12], s["id"], getattr(n, "id", None), n.kind,
                               self.render(n, s["format"] or "json"), self.clock(), now_iso()))
        if subs:
            self.wake.set()

    # -- worker ----------------------------------------------------------------------
    def drain(self) -> int:
        """Attempt every delivery that is due. Returns how many were attempted."""
        with self.lock:
            due = self.conn.execute(
                "SELECT d.*, w.url, w.secret FROM webhook_deliveries d JOIN webhooks w ON w.id = d.webhook_id "
                "WHERE d.status IN ('PENDING','RETRYING') AND d.next_attempt <= ? ORDER BY d.created_at LIMIT 100",
                (self.clock(),)).fetchall()
        for d in due:
            self._attempt(dict(d))
        return len(due)

    def _attempt(self, d: dict) -> None:
        ts = str(int(self.clock()))
        body = d["body"].encode()
        headers = {"Content-Type": "application/json", "User-Agent": "corpact-webhooks/1.0",
                   "X-Corpact-Event": d["kind"], "X-Corpact-Delivery": d["id"], "X-Corpact-Timestamp": ts,
                   "X-Corpact-Signature": sign(d["secret"], ts, body)}
        t0 = time.perf_counter()
        status, err = None, None
        try:
            r = self.http.post(d["url"], content=body, headers=headers)
            status = r.status_code
            if not 200 <= status < 300:
                err = f"HTTP {status}"
        except httpx.HTTPError as exc:
            err = f"{type(exc).__name__}: {exc}"
        ms = (time.perf_counter() - t0) * 1e3
        attempts = d["attempts"] + 1
        if err is None:
            new_status, nxt, done = "DELIVERED", None, now_iso()
        elif attempts >= MAX_ATTEMPTS:
            new_status, nxt, done = "DEAD", None, None
        else:
            new_status, nxt, done = "RETRYING", self.clock() + BACKOFF_S[attempts - 1], None
        with self.lock:
            self.conn.execute("UPDATE webhook_deliveries SET status=?, attempts=?, next_attempt=?, last_status=?, "
                              "last_error=?, last_ms=?, delivered_at=? WHERE id=?",
                              (new_status, attempts, nxt, status, err, round(ms, 1), done, d["id"]))

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return

        def loop():
            while True:
                try:
                    self.drain()
                except Exception:                        # noqa: BLE001 - the worker must survive
                    pass
                self.wake.wait(2.0)
                self.wake.clear()
        self.thread = threading.Thread(target=loop, name="corpact-webhooks", daemon=True)
        self.thread.start()
