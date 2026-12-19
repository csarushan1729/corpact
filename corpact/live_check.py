"""`python -m corpact live-check`: verify the live integration against the real NSE and BSE.

Run it on a machine that can reach nseindia.com (an Indian home/office connection
works best; NSE blocks many cloud IP ranges). It:
  1. calls each real endpoint through the resilient client and reports status / latency
  2. parses the live corporate-actions feed and lists anything it could not interpret
  3. runs the whole pipeline (master -> prices -> demo book -> ingest -> apply) on the
     real data in a scratch database and prints what it changed
  4. records every real response under data/recorded/ (sha256 + timestamps), so the
     deployed app can replay real NSE data even where NSE blocks the server
     (CORPACT_HTTP_MODE=replay CORPACT_ARCHIVE=data/recorded)
and writes live_check_report.json.
"""
from __future__ import annotations

import json
import tempfile
import time
import traceback
from collections import Counter
from datetime import timedelta
from pathlib import Path

from .http import HttpClient, NotFound, SourceUnavailable
from .live import today_ist
from .sources.bse_live import HEADERS as BSE_HEADERS, SCRIPS_URL as BSE_SCRIPS_URL, _rows
from .sources.nse_live import (BHAV_URL, MASTER_URL, NseCorporateActionsApi, install, parse_bhavcopy)

OK, BAD = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"


def run(archive: str = "data/recorded") -> int:
    as_of = today_ist()
    client = install(HttpClient(mode="record", archive_dir=archive))
    report: dict = {"as_of": as_of.isoformat(), "steps": {}}
    fails = 0

    def step(name, fn):
        nonlocal fails
        t0 = time.perf_counter()
        try:
            info = fn()
            ms = (time.perf_counter() - t0) * 1e3
            print(f"{OK}  {name:<38} {ms:8.0f} ms   {info.get('summary', '')}")
            report["steps"][name] = {"ok": True, "ms": round(ms), **info}
            return info
        except Exception as exc:                                     # noqa: BLE001 - report everything
            fails += 1
            ms = (time.perf_counter() - t0) * 1e3
            print(f"{BAD}  {name:<38} {ms:8.0f} ms   {type(exc).__name__}: {exc}")
            report["steps"][name] = {"ok": False, "ms": round(ms), "error": f"{type(exc).__name__}: {exc}",
                                     "trace": traceback.format_exc(limit=3)}
            return None

    print(f"\ncorpact live-check — {as_of} (IST)\n" + "─" * 90)
    src = NseCorporateActionsApi(client)

    def ca():
        rows = src.fetch_raw(as_of)
        keys = sorted(rows[0].keys()) if rows else []
        return {"summary": f"{len(rows)} announcements in window", "rows": len(rows), "fields": keys,
                "sample": rows[:3]}
    ca_info = step("NSE corporate actions API", ca)

    def parse():
        res = src.fetch(as_of, lambda s: None)
        types = Counter(n.ca_type for n in res.notices if not n.parse_error)
        bad = [(n.symbol, n.parse_error) for n in res.notices if n.parse_error]
        return {"summary": f"{sum(types.values())} parsed {dict(types)}, {len(res.skipped)} non-CA skipped, "
                           f"{len(bad)} need review", "types": dict(types), "needs_review": bad[:40],
                "skipped": res.skipped[:20]}
    if ca_info:
        step("Parse live feed", parse)

    def master():
        r = client.get(MASTER_URL)
        n = r.text.count("\n") - 1
        return {"summary": f"{n:,} listed securities, {len(r.content) / 1024:.0f} KB", "rows": n,
                "header": r.text.splitlines()[0]}
    step("NSE securities master (EQUITY_L.csv)", master)

    def bhav():
        d = as_of
        for _ in range(10):
            if d.weekday() < 5:
                try:
                    rows = parse_bhavcopy(client.get(BHAV_URL.format(d=d.strftime("%Y%m%d"))).content)
                    return {"summary": f"session {d}: {len(rows):,} equity closes", "session": d.isoformat(),
                            "rows": len(rows), "sample": rows[:2]}
                except NotFound:
                    pass
            d -= timedelta(days=1)
        raise SourceUnavailable("no bhavcopy found in the last 10 days")
    step("NSE bhavcopy (closing prices)", bhav)

    def bse_scrips():
        rows = _rows(client.get_json(BSE_SCRIPS_URL, {"Group": "", "Scripcode": "", "industry": "",
                                                      "segment": "Equity", "status": "Active"}, headers=BSE_HEADERS))
        with_isin = sum(1 for r in rows if r.get("ISIN_NUMBER"))
        return {"summary": f"{len(rows):,} active BSE equities, {with_isin:,} with ISIN", "rows": len(rows),
                "fields": sorted(rows[0].keys()) if rows else [], "sample": rows[:2]}
    step("BSE securities list (scrip -> ISIN)", bse_scrips)

    def bse_ca():
        from .sources.bse_live import BseCorporateActionsApi
        rows = BseCorporateActionsApi(client).fetch_raw(as_of)
        paid = sum(1 for r in rows if r.get("payment_date"))
        return {"summary": f"{len(rows)} announcements in window, {paid} with an actual payment date",
                "rows": len(rows), "fields": sorted(rows[0].keys()) if rows else [], "sample": rows[:3]}
    step("BSE corporate actions API", bse_ca)

    def e2e():
        from .app import build_live
        db = Path(tempfile.mkdtemp()) / "live.db"
        client.mode = "record"
        engine, runner = build_live(str(db), client=client)
        boot = runner.bootstrap(as_of)
        errs = {k: v["error"] for k, v in boot.items() if isinstance(v, dict) and "error" in v and k != "bse_scrips"}
        if errs:
            raise SourceUnavailable(f"bootstrap incomplete: {errs}")
        st = Counter(r["status"] for r in engine.repo.rows("SELECT status FROM events"))
        both = engine.repo.one("""SELECT count(*) n FROM (SELECT event_id FROM notices WHERE event_id IS NOT NULL
                                  GROUP BY event_id HAVING count(DISTINCT source) > 1)""")["n"]
        report["cross_checked_events"] = both
        applied = engine.repo.rows("SELECT body FROM notifications WHERE kind='APPLIED' ORDER BY id LIMIT 1")
        report["example_notification"] = applied[0]["body"] if applied else None
        return {"summary": f"{sum(st.values())} events ({both} confirmed by both exchanges): {dict(st)}; "
                           f"book {boot.get('book')}",
                "events": dict(st), "bootstrap": {k: v for k, v in boot.items() if k != "poll"},
                "http": client.health()}
    step("End-to-end on real data", e2e)

    print("─" * 90)
    if report.get("example_notification"):
        print("\nFirst real notification:\n" + report["example_notification"][:2500])
    Path("live_check_report.json").write_text(json.dumps(report, indent=2, default=str))
    print(f"\n{'All checks passed' if not fails else f'{fails} check(s) failed'}. "
          f"Report: live_check_report.json   Recorded responses: {archive}/")
    if not fails:
        print(f"\nTo let the deployed app replay this real data (if NSE blocks the server), commit {archive}/ and set\n"
              f"  CORPACT_MODE=live CORPACT_HTTP_MODE=replay CORPACT_ARCHIVE={archive} CORPACT_AS_OF={as_of}")
    return 1 if fails else 0
