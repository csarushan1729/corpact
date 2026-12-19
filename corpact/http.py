"""Resilient HTTP layer for live market-data sources.

Exchange websites are not friendly APIs: NSE wants browser-like headers and a
session cookie, rate-limits aggressively, returns 401/403 when the cookie goes
stale and sometimes simply times out. Everything that talks to the outside world
goes through `HttpClient`, which provides:

  * timeouts            connect 5 s / read 15 s - a stuck socket never stalls the engine
  * retries             exponential backoff with full jitter on timeouts, 429 and 5xx;
                        honours Retry-After
  * session warm-up     per-host "visit the homepage first" hook to obtain cookies;
                        re-run automatically on 401/403
  * rate limiting       token bucket per host (default 2 req/s)
  * circuit breaker     per host: after 5 consecutive failures stop calling for 60 s,
                        then let one probe through (half-open)
  * raw archive         every successful body is written to data/raw/<host>/... with its
                        sha256: audit trail + something to replay
  * record / replay     CORPACT_HTTP_MODE=live | record | replay. `replay` serves archived
                        responses: deterministic tests, and a fallback when a host
                        blocks the server's IP
  * health metrics      per host: requests, failures, p50/p99 latency, breaker state,
                        last error - exposed at GET /api/sources/health
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
}
RETRYABLE = {408, 425, 429, 500, 502, 503, 504}


class SourceUnavailable(RuntimeError):
    """Raised when a host cannot be reached (after retries) or its breaker is open."""


class NotFound(SourceUnavailable):
    """404: the resource doesn't exist (e.g. no bhavcopy on a market holiday). Not a host failure."""


class TokenBucket:
    def __init__(self, rate: float, burst: int):
        self.rate, self.capacity = rate, burst
        self.tokens, self.t = float(burst), time.monotonic()
        self.lock = threading.Lock()

    def take(self) -> None:
        with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
                self.t = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                time.sleep((1 - self.tokens) / self.rate)


@dataclass
class CircuitBreaker:
    threshold: int = 5
    cooldown_s: float = 60.0
    failures: int = 0
    opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if time.monotonic() - self.opened_at >= self.cooldown_s else "open"

    def allow(self) -> bool:
        return self.state != "open"

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half_open":
            self.opened_at = time.monotonic()


@dataclass
class HostStats:
    requests: int = 0
    ok: int = 0
    failed: int = 0
    retries: int = 0
    replayed: int = 0
    latencies_ms: list = field(default_factory=list)
    last_ok: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None

    def snapshot(self, breaker: CircuitBreaker) -> dict:
        lat = sorted(self.latencies_ms[-500:])
        pct = (lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))], 1)) if lat else (lambda q: None)
        return {"requests": self.requests, "ok": self.ok, "failed": self.failed, "retries": self.retries,
                "replayed": self.replayed, "p50_ms": pct(0.5), "p99_ms": pct(0.99),
                "breaker": breaker.state, "consecutive_failures": breaker.failures,
                "last_ok": self.last_ok, "last_error": self.last_error, "last_error_at": self.last_error_at}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class HttpClient:
    def __init__(self, mode: str | None = None, archive_dir: str | Path | None = None,
                 rate_per_host: float = 2.0, max_attempts: int = 4, transport: httpx.BaseTransport | None = None,
                 sleep=time.sleep):
        self.mode = (mode or os.environ.get("CORPACT_HTTP_MODE", "live")).lower()
        if self.mode not in ("live", "record", "replay"):
            raise ValueError("CORPACT_HTTP_MODE must be live, record or replay")
        self.archive = Path(archive_dir or os.environ.get("CORPACT_ARCHIVE", "data/raw"))
        self.max_attempts, self.rate = max_attempts, rate_per_host
        self.sleep = sleep
        self.client = httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, transport=transport,
                                   timeout=httpx.Timeout(15.0, connect=5.0))
        self.buckets: dict[str, TokenBucket] = {}
        self.breakers: dict[str, CircuitBreaker] = {}
        self.stats: dict[str, HostStats] = {}
        self.warmups: dict[str, callable] = {}
        self.warmed: set[str] = set()
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ public
    def register_warmup(self, host: str, fn) -> None:
        """fn(client) is called once per session (and after 401/403) before talking to host."""
        self.warmups[host] = fn

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
        host = urlsplit(url).hostname or ""
        st = self._stats(host)
        key = self._key(url, params)
        if self.mode == "replay":
            return self._replay(host, url, key, st)
        br = self.breakers.setdefault(host, CircuitBreaker())
        if not br.allow():
            raise SourceUnavailable(f"{host}: circuit open after {br.failures} consecutive failures; "
                                    f"retrying in {br.cooldown_s:.0f}s")
        self._warm(host)
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.buckets.setdefault(host, TokenBucket(self.rate, 2)).take()
            st.requests += 1
            t0 = time.perf_counter()
            try:
                r = self.client.get(url, params=params, headers=headers)
                st.latencies_ms.append((time.perf_counter() - t0) * 1e3)
                if r.status_code in (401, 403) and host in self.warmups and attempt < self.max_attempts:
                    self.warmed.discard(host)              # cookie expired / blocked: re-warm, try again
                    self._warm(host)
                    last_exc = SourceUnavailable(f"HTTP {r.status_code}")
                elif r.status_code in RETRYABLE:
                    last_exc = SourceUnavailable(f"HTTP {r.status_code}")
                    if attempt < self.max_attempts:
                        self._backoff(attempt, r.headers.get("Retry-After"))
                        st.retries += 1
                        continue
                elif r.status_code == 404:
                    st.ok += 1                              # host is healthy; the file just doesn't exist
                    br.success()
                    raise NotFound(f"HTTP 404 {url}")
                elif r.status_code >= 400:
                    raise SourceUnavailable(f"HTTP {r.status_code} from {host}")
                else:
                    st.ok += 1
                    st.last_ok = _now()
                    br.success()
                    self._archive(host, key, url, params, r)
                    return r
            except httpx.HTTPError as exc:
                st.latencies_ms.append((time.perf_counter() - t0) * 1e3)
                last_exc = exc
                if attempt < self.max_attempts:
                    self._backoff(attempt, None)
                    st.retries += 1
                    continue
            except NotFound:
                raise
            except SourceUnavailable as exc:
                last_exc = exc
                break
            st.retries += attempt < self.max_attempts
        st.failed += 1
        st.last_error, st.last_error_at = f"{type(last_exc).__name__}: {last_exc}", _now()
        br.failure()
        raise SourceUnavailable(f"{host}: {st.last_error}") from last_exc

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        r = self.get(url, params, headers=headers)
        try:
            return r.json()
        except ValueError as exc:
            snippet = r.text[:120].replace("\n", " ")
            raise SourceUnavailable(f"{urlsplit(url).hostname}: expected JSON, got: {snippet!r}") from exc

    def health(self) -> dict:
        return {h: s.snapshot(self.breakers.setdefault(h, CircuitBreaker())) for h, s in self.stats.items()}

    # ------------------------------------------------------------------ internals
    def _stats(self, host: str) -> HostStats:
        with self.lock:
            return self.stats.setdefault(host, HostStats())

    def _warm(self, host: str) -> None:
        if host in self.warmups and host not in self.warmed:
            try:
                self.warmups[host](self.client)
            except httpx.HTTPError:
                pass                                    # the real request will report the failure
            self.warmed.add(host)

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        if retry_after and retry_after.isdigit():
            delay = min(float(retry_after), 30.0)
        else:
            delay = random.uniform(0, min(8.0, 0.5 * 2 ** attempt))      # full jitter
        self.sleep(delay)

    @staticmethod
    def _key(url: str, params: dict | None) -> str:
        return hashlib.sha256(json.dumps([url, sorted((params or {}).items())]).encode()).hexdigest()[:16]

    def _archive(self, host: str, key: str, url: str, params, r: httpx.Response) -> None:
        if self.mode not in ("record", "live"):
            return
        d = self.archive / host
        d.mkdir(parents=True, exist_ok=True)
        body = r.content
        meta = {"url": url, "params": params or {}, "status": r.status_code, "fetched_at": _now(),
                "content_type": r.headers.get("content-type"), "sha256": hashlib.sha256(body).hexdigest(),
                "bytes": len(body)}
        (d / f"{key}.body").write_bytes(body)
        (d / f"{key}.meta.json").write_text(json.dumps(meta, indent=2))

    def _replay(self, host: str, url: str, key: str, st: HostStats) -> httpx.Response:
        body, meta = self.archive / host / f"{key}.body", self.archive / host / f"{key}.meta.json"
        if not body.exists():
            # same endpoint with other params (e.g. another date window): newest recording wins
            cands = sorted((p for p in (self.archive / host).glob("*.meta.json")
                            if json.loads(p.read_text())["url"] == url), key=lambda p: p.stat().st_mtime)
            if not cands:
                raise NotFound(f"replay: no recording for {url}")     # e.g. a bhavcopy date never recorded
            meta = cands[-1]
            body = meta.with_name(meta.name.replace(".meta.json", ".body"))
        m = json.loads(Path(meta).read_text())
        st.requests += 1
        st.replayed += 1
        st.ok += 1
        st.last_ok = m["fetched_at"]
        return httpx.Response(m["status"], content=Path(body).read_bytes(),
                              headers={"content-type": m.get("content_type") or "application/octet-stream"},
                              request=httpx.Request("GET", url))
