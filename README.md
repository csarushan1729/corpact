# corpact: Corporate Actions Processing Engine

A Python system that **learns about corporate actions from several sources, decides what is true, fixes every
affected data point (positions, prices, orders, cash, security master), proves the fix is correct, and notifies
you**: *"this corporate action happened → it impacted this → this is what I fixed"*.

It runs as a desk, not a script. In live mode it **watches NSE on its own** (every 5 minutes) and works out
what each new announcement means for the book. **Routine actions are applied automatically**, and **actions that
need a person** (mergers, demergers, rights, special or unusually large dividends, late announcements, large holdings)
**wait for Approve / Reject**. Every change is journaled, so anything can be **undone and re-applied** from the message
itself. A later amendment or cancellation is reversed and re-applied automatically.

```
pip install -e ".[dev]"
python -m corpact demo        # a full simulated week: 9 corporate actions across 4 data sources
python -m corpact serve       # live dashboard at http://127.0.0.1:8000  (Process today → Next business day ▸)
pytest                        # 97 tests, incl. randomized fast-path ≡ reference-path checks
python -m corpact live-check  # hit the REAL NSE endpoints from your machine, report + record
python -m corpact serve --live  # dashboard on real NSE data, real clock
python -m corpact bench --holders 1000000   # latency benchmark
python -m corpact watch       # real-time: poll every source each second
```

---

## Two modes

| | **Demo** (`CORPACT_MODE=demo`) | **Live** (`CORPACT_MODE=live`) |
|---|---|---|
| Corporate actions | sample NSE CSV, MT564, vendor files | **NSE corporate-actions API** (`/api/corporates-corporateActions`) |
| Security master | 10 seeded names | **NSE `EQUITY_L.csv`**: every listed equity with real ISINs |
| Prices | simulated | **NSE bhavcopy** (UDiFF zip): official closes, last ~20 sessions |
| Clock | scripted week, 18 to 29 Dec 2026 | real IST date, polls every 15 min, prices refreshed after 18:30 |
| Holdings | seeded | demo book in every stock that **really** has an action announced (no real book is public) |

Same engine, same handlers, same notifications. Live mode only swaps the sources and the clock.

## Live integration and API engineering

**Consuming external APIs** (`corpact/http.py`, `corpact/sources/nse_live.py`). NSE's endpoints are browser-gated,
rate-limited, and block many cloud IPs, so every call goes through one resilient client:

* **Session warm-up:** loads an nseindia.com page first to get the cookies the API demands, and warms up again
  automatically on 401/403.
* **Timeouts** (connect 5 s, read 15 s) and **retries** with exponential backoff and full jitter on timeouts, 429 and
  5xx, honouring `Retry-After`.
* **Token-bucket rate limit** per host, and a **circuit breaker** per host (5 failures → stop calling for 60 s →
  half-open probe). A 404 (bhavcopy on a holiday) is "no file", not a host failure.
* **Raw archive:** every response is stored with its sha256 and fetch time, for audit.
  **Record/replay** (`CORPACT_HTTP_MODE=live|record|replay`) replays real recorded NSE data where NSE is unreachable.
* **Tolerant parsing:** case- and space-insensitive field lookup with fallbacks. Real-world subjects like
  `"Annual General Meeting/Dividend - Rs 2"` and `"Interim … Rs 5/Special … Rs 10"` (summed) are handled, and
  anything unrecognised becomes an `UNPARSED` notice for review instead of a crash.
* **Source health:** every source is tracked UP/DOWN with consecutive failures. One `SOURCE_DOWN` alert when it
  drops and one `SOURCE_RECOVERED` when it's back, never a flood. Shown in the dashboard's *Sources & health* tab
  and at `GET /api/sources/health` (per-host p50/p99, retries, breaker state).

**Exposing APIs** (`corpact/api.py`, `corpact/webhooks.py`):

* **Outbound webhooks:** `POST /api/webhooks {url, min_severity, kinds}` returns a signing secret (shown once).
  Every notification is POSTed with `X-Corpact-Signature: sha256=HMAC(secret, timestamp.body)`,
  `X-Corpact-Timestamp` and `X-Corpact-Delivery`. Deliveries happen on a background worker, retry with backoff
  (10 s → 30 s → 90 s …), go DEAD after 6 attempts, and every attempt is logged at
  `GET /api/webhooks/{id}/deliveries`. A reference `verify()` with replay-window protection is included.
* **Server-Sent Events:** `GET /api/stream` pushes each notification the moment it's written, with resume via
  `Last-Event-ID` and a heartbeat. The dashboard uses it instead of polling.
* **API key:** set `CORPACT_API_KEY` and every state-changing endpoint requires `X-API-Key` (constant-time compare).
* **Idempotency:** `POST /api/notices` honours `Idempotency-Key`, so a retried push can't create a second notice.
* OpenAPI docs at `/docs`; `GET /api/metrics` gives processing latency percentiles.

**Verifying against the real NSE.** Run `python -m corpact live-check` from a machine that can reach nseindia.com
(an Indian home connection works best). It calls each real endpoint and reports pass/fail and latency, lists every
subject it couldn't parse, runs the full pipeline on the real data, and records the responses to `data/recorded/`
for replay.

**Deploy:** `render.yaml` defines two services: `corpact` (demo) and `corpact-live` (real NSE, Singapore region,
API key auto-generated). If NSE blocks Render's IPs, the Sources tab shows it. Then commit `data/recorded/` from
`live-check` and set `CORPACT_HTTP_MODE=replay`.

---

## The brief, answered

> *"Whenever corporate actions happen, some data points change: number of stocks, prices, whatever. How will your
> system first get that information? Based on that information, change the relevant item and notify us that this
> corporate action happened, this has impacted this, and I have fixed this. How will it fix?"*

### 1. How the system gets the information

In practice no single feed can be trusted. Desks take the same event from several places and cross-check them, so
corpact has one adapter per source. Every adapter turns its own format into the same `Notice`:

| Source | Format | Trust | What's interesting |
|---|---|---|---|
| **Exchange** (NSE) | Daily corporate-actions CSV | Tier 1 | `PURPOSE` is free text (`"Face Value Split (Sub-Division) - From Rs 10/- To Rs 1/-"`, `"Rights 1:14 @ Premium Rs 553/-"`), parsed with regexes. No ISIN, so symbols are resolved through the security master (including old tickers). AGMs and similar non-events are skipped; buybacks are recognised as *voluntary* and routed to ops. |
| **Custodian / depository** | SWIFT ISO 15022 **MT564** | Tier 1 | Real tag parsing: `:22F::CAEV//DVCA`, `:23G:NEWM/REPL/CANC`, `:92F::GRSS//INR21,5` (decimal comma), `:92D::NEWO//155,/100,`, `:98A::XDTE//`, and the `SECMOVE` sequence that names the spun-off / acquiring security. |
| **Data vendors** (×2) | JSON lines | Tier 2 | Vendor event codes mapped to the canonical types. |
| **Push API** | `POST /api/notices` | configurable | For webhooks or internal systems. |

Polling is idempotent: notices are de-duplicated by content hash, so reading the same file twice does nothing.

### 2. Deciding what is true (the golden record)

Notices about the same event (same ISIN + type, ex-date within 30 days, or the same source reference) are merged
**field by field** into one golden record:

* **Gaps get filled.** NSE says only "Demerger"; the custodian MT564 supplies the ratio and the new ISIN. Together they
  make one complete event.
* **Amendments replace earlier versions.** Each source's latest notice is its current view (`REPL` replaces `NEWM`).
* **Disagreements** are settled by trust tier. If the tier-1 sources agree, they win and the dissent is flagged. If they
  don't agree, or only vendors disagree, the event goes to **EXCEPTION** and is **not applied** until ops resolves it.
* **Confirmation** needs one tier-1 source or two agreeing vendors. A single vendor record waits as
  `PENDING_CONFIRMATION`. If the ex-date arrives first, a critical alert goes out, and the event is applied late once
  it is confirmed.

### 3. How it fixes: one handler per action type

Each handler builds a plan, and the engine runs **plan → apply → verify → commit** inside a single SQLite
transaction. If any check fails, everything rolls back and the event goes to EXCEPTION.

| Action | Positions | Price history | Open orders | Cash | Security master |
|---|---|---|---|---|---|
| **Stock split / reverse split** | qty × n/o, fractions → cash-in-lieu, cost basis kept | × o/n | qty × m, limit ÷ m (buys rounded down, sells rounded up to the tick); orders that round to 0 shares are cancelled | cash-in-lieu | shares outstanding, face value |
| **Bonus / stock dividend** | qty × (o+n)/o | × o/(o+n) | same as split | cash-in-lieu | shares outstanding |
| **Cash dividend** (2 phases) | none | × (P−D)/P | BUY limits lowered by D | **Ex-date:** entitlement per holder (gross, withholding tax, net). **Pay date:** cash credited | none |
| **Rights issue** | credit a tradeable RIGHTS instrument, floor(q·n/o) | × TERP/P | limits × factor | none | new RIGHTS security |
| **Spin-off / demerger** | child shares credited; **cost basis split** between parent and child | × (1 − child value share) | parent limits × factor | cash-in-lieu | new child security |
| **Merger** | target closed, acquirer shares credited, cost carried over | none | target orders cancelled | cash-in-lieu + cash leg | target delisted, acquirer shares outstanding updated |
| **Symbol change** | unchanged (keyed by ISIN) | continuous | unchanged | none | symbol/name; old ticker kept so feeds still resolve |
| **Delisting** | flagged for review | none | cancelled | none | status DELISTED |

**Price history is never rewritten.** Raw closes are stored unchanged, and each event adds one cumulative
adjustment factor. The adjusted close is `close × ∏ factors with ex_date > date` (the CRSP approach), so undoing an
event means deleting one row.

**Verification after every fix:** holding value is conserved (`old qty × P = new qty × adj P + cash-in-lieu`), cost
basis is conserved across parent + child and target → acquirer, Σ entitlements = eligible qty × rate,
net = gross − tax, there are no negative positions, no orders remain on a dead security, and shares outstanding are
scaled.

### 4. How it notifies

Every notification has the same structure. Each one is stored for the dashboard and audit trail, and is sent to the
console, a JSONL file, and an optional webhook (`--webhook URL` posts Slack/Teams-compatible `{"text": ...}`):

```
✅ [APPLIED] RELIANCE · bonus 1:1 · ex-date processing (9 changes, run cf26ab9ebb)
WHAT HAPPENED
  Reliance Industries Ltd (INE002A01018): bonus 1:1.
  ex 2026-12-22, record 2026-12-22, pay 2026-12-22. Golden record v2 from CUSTODIAN_MT564, NSE.
IMPACT
  • Touched: 1 price-history adjustment, 3 positions, 2 open orders, 1 security-master record
WHAT I FIXED
  Price history:
    - 36 bars before 2026-12-22 back-adjusted × 0.500000 (close 2026-12-21: 1556.85 → adj 778.43)
  Positions:
    - ALPHA_FUND: 1,000 → 2,000 sh; avg cost 1400.00 → 700.00
    - BETA_PMS: 333 → 666 sh; avg cost 1500.00 → 750.00
  Open orders:
    - ORD-1001 BUY 500 @ 1500.00 → 1,000 @ 750.00
  Security master:
    - shares outstanding 13,532,472,634 → 27,064,945,268
VERIFICATION 5/5 checks passed
  ✓ Holding value conserved (shares × adj price + cash-in-lieu) (max diff 0.00)
  ✓ Cost basis conserved (max diff 0.000000)
  ...
```

Other kinds: `ANNOUNCED`, `PENDING`, `EXCEPTION` (with **ACTION NEEDED**), `AMENDED`, `REVERSED`, `CANCELLED`,
`UNPARSED`.

**The desk (dashboard).** Built for operations people, not engineers:
* **Corporate actions**, grouped by what they need from you: *Needs your decision, Waiting for information,
  Scheduled, Applied (payment pending), Done, Undone or cancelled*. Each card says, in words, what holders get and
  who reported it ("1 new share for every 1 held. Reported by NSE exchange file and Custodian (SWIFT MT564).").
* **Activity**: every message opens with one plain sentence, e.g. "Applied Reliance Industries Ltd's bonus issue
  1:1: updated 3 holdings, 2 open orders, the price history and the security master. 5 of 5 checks passed."
  *Show what changed* opens a **ledger**: each old value struck through, then the new value, by account.
* **A corporate action's page** reads top to bottom:
  1. the terms and key dates
  2. a progress line (Announced → Confirmed → Ex-date → Payment)
  3. a panel saying what's happening and the one thing to do (decide between disputed values, undo, apply again)
  4. *What it changed* (or *What it will change*: a dry run against today's books)
  5. **Where this information came from**: each source, when it reported, what it said, and whether it agrees or
     was used
  6. history, with the journal and raw data under *Technical details*

  A decision can be changed later. If the action was already applied, the old version is undone and the new one
  applied automatically.
* **Books**: holdings, open orders, cash, price history (as traded vs adjusted), data-source health, and
  **Notifications**, where you connect Slack/Teams or any system, send a test and read the delivery log.

### 4b. What is automatic and what needs a person

Every confirmed action goes through an **approval policy** before anything is written. The rules are editable in the
dashboard (**Approval rules** tab) or with `PUT /api/policy`:

| Rule (default) | Why |
|---|---|
| Mergers, demergers, rights issues, consolidations, delistings, stock dividends always need approval | They change *what* holders own, not just how many |
| Special dividends, or a dividend above 5% of the last price | Commonly mis-keyed by vendors; large cash impact |
| Announced more than 1 day after its ex-date | Prices have already moved; check before back-adjusting |
| Holdings affected worth more than ₹50 lakh | Size alone warrants a second pair of eyes |

Anything else (ordinary dividends, bonus issues, splits, ticker changes) is applied automatically on its date.

An action that matches a rule goes to **AWAITING_APPROVAL**. A **Needs approval** message says why and carries
**Approve**, **Reject** and a dry-run preview of exactly what will change. **Approval is tied to the event version**:
if a source corrects the terms after you approved, the action comes back to you with "it was corrected, needs your
approval again". **Reject** puts it on hold with your reason, and **Approve after all** is still possible later.
Every approval and rejection is recorded with the person's note. The header shows how many items need you, and live mode
shows when NSE was last checked and when it will be checked next.

### 5. Undo, and when the information changes after the fix

**Manual undo.** Any applied event can be undone straight from its "Applied" message, or from its detail page. Every change is replayed
backwards from the journal, and a `REVERSED` message lists exactly what was put back, for example
`ALPHA_FUND RELIANCE: quantity 2,000 → 1,000`, `ORD-1001: limit_price 750.00 → 1500.00`, and the price adjustment
removed. The event goes **ON_HOLD**: the scheduler won't touch it, and new notices won't lift the hold, until a
person clicks **Apply it again** (on the "Undone" message or the detail page). Re-applying keeps any earlier ops decision (e.g. "trust VENDOR_A") and rebuilds exactly
the same state, which a test checks.

**Automatic amendment / cancellation.**

Every field change is journaled with its before/after value, reason, run ID and event version. When a tier-1 source
amends an event that has already been processed, the engine **replays the journal backwards**, applies the new
version, and reports both steps. In the demo, Infosys's dividend is amended from ₹21.50 to ₹22.00 *after* the
ex-date: 5 changes are reversed, then 5 are re-applied. A cancellation restores the state exactly, and a test proves
every table is identical to its pre-event state. If someone traded the position after the event, reversal removes only this
event's delta and raises a warning instead of overwriting the trade.

---

## Latency

Two latencies matter, and they are different problems.

**1. Detection: how soon after an announcement the books are right.** If you poll once a day, the worst case is
24 hours, so the speed of the processing code barely matters. corpact is event-driven:

| Path | Measured |
|---|---|
| `POST /api/notices` (push / webhook) → golden record → EX + PAY applied → notified, typical stock (1k holders) | **p50 ≈ 16–20 ms, p99 ≈ 32 ms** |
| New file in a feed folder with `corpact watch --interval 0.25` | **≈ 160 ms**, mostly the poll wait |

**2. Processing: how long one event takes to fix every affected holding.** This is what must finish between the
ex-date cut-over and the market pre-open. `python -m corpact bench --holders 1000000`, on-disk SQLite (WAL), every
change journaled and verified, 2 vCPU:

| Event (1,000,000 holders, 100,000 open orders) | Changes | Time |
|---|---|---|
| Split 10:1 | 1.2M | **≈ 4.5–5 s** (first version: 39 s) |
| Bonus 1:1 | 1.2M | ≈ 4.5–5.5 s |
| Split 3:2 (5% odd lots → fractions, cash-in-lieu) | 1.25M | ≈ 6 s |
| Cash dividend, ex-date (entitlements + tax) | 1.05M | ≈ 7 s |
| Cash dividend, pay-date (credit 1M cash balances) | 2.0M | ≈ 10 s |
| Amendment after payment (reverse 3M changes + re-apply) | 3M+ | ≈ 25 s |

How it gets there:

* **Set-based fast path.** For the exact cases (integer split and bonus ratios, whole-paise dividends, basis-point tax
  rates), the new values are computed **inside SQLite in exact 64-bit integer arithmetic** (shares, paise,
  5-paise ticks) by a handful of `INSERT … SELECT` / `UPDATE … FROM` statements instead of 1M Python iterations.
  Rows that need judgement (fractional entitlements → cash-in-lieu and cost split, non-integer holdings) go through the
  per-row Decimal path. The partition is computed **before** any write.
* **Bulk journal.** Before/after images go to `journal_bulk` in the same statement that computes them, so set-based
  changes stay fully auditable and reversible, also set-based.
* **Verification as SQL identities.** For example `new × den == old × num` for every row, and Σ gross = Σ qty × rate
  in integer paise. These are exact checks, not samples.
* **No per-holder text.** Notifications keep 25 lines per category plus "… and N more"; the full detail lives in the
  journal. Previously a 1M-holder event built a 1M-line message.
* **Smaller costs:** cached schema metadata (was one `PRAGMA` per write), batched `executemany` for everything else,
  targeted reads of only the rows touched, `synchronous=NORMAL` + WAL.
* **Correctness guard.** The fast path can be switched off (`handlers.base.FAST_PATH`). The test suite runs both paths
  on randomized portfolios (fractions, tiny orders, mixed tax rates, odd prices) and requires identical results.
  Building this caught two ordering bugs in the fast path and one real precision bug in the original Decimal code
  (1:7 consolidation: 14 × (1/7) = 1.999… floored to 1 share). Every phase also records its timing in `phase_runs`,
  exposed at `GET /api/metrics` (p50/p99) and printed in each notification.

**The next order of magnitude** (not built here, see `docs/DESIGN.md`): run on Postgres and shard the holdings
update by account range across workers, and **pre-stage** each confirmed event the night before (the plan is
deterministic once terms and the record-date book are known), so the ex-date cut-over is a single swap.

---

## What the demo week shows

`python -m corpact demo` runs Fri 18 → Tue 29 Dec 2026. Each day it polls the feeds, processes what is due, then
simulates the market close:

| Event | Sources | What it demonstrates |
|---|---|---|
| RELIANCE bonus 1:1 | NSE + MT564 | Agreement, positions doubled, orders re-sized, history halved |
| INFY dividend ₹21.50 → **₹22** | MT564 + vendor A, then MT564 `REPL` | **Needs approval** (holdings > ₹50 lakh), then **amendment after processing**: reversed, **asks for approval again**, re-applied |
| MRF split 10:1 | NSE only | Exchange text parsing (face value ₹10 → ₹1), face value updated |
| TCS dividend 24 vs **42** | vendor A vs vendor B | **Conflict → EXCEPTION**, held through the ex-date, resolved by ops, applied late |
| YESBANK consolidation 1:10 | vendor A, then MT564 a day after the ex-date | **Unconfirmed at ex-date → alert → applied late**; cash-in-lieu; 5-share order cancelled |
| ITC demerger → ITCHOTELS | NSE ("Demerger", no terms) + MT564 + vendor B | **Field-level merge**, new security, cost-basis apportionment |
| IDFC → IDFC FIRST Bank 155:100 | MT564 + vendor B | Merger: target closed and delisted, fractions paid in cash, orders cancelled |
| BHARTIARTL rights 1:14 @ ₹558 | NSE (FV + premium) + vendor A | TERP adjustment, RIGHTS instrument created |
| ZOMATO → ETERNAL | MT564 + vendor B | Symbology: the old ticker still resolves |
| TCS "Buy Back" | NSE | Voluntary event: routed to ops instead of being auto-applied |

In `python -m corpact demo` the scripted ops desk approves each item that needs approval; in the dashboard you do it
yourself. At the end: 9/9 events COMPLETED, 85 journaled field changes (5 of them reversed by the amendment), every
verification check passed.

## API

`GET /api/events`, `GET /api/events/{id}` (golden record + each source's view + journal), `POST /api/events/{id}/preview`
(dry run), `POST /api/events/{id}/approve` / `reject` `{note}`, `POST /api/events/{id}/resolve` `{source | terms, note}`,
`POST /api/events/{id}/reverse` / `reapply` / `retry`, `GET|PUT /api/policy`,
`POST /api/notices`, `POST /api/ingest`, `POST /api/run`, `POST /api/clock/advance`, `GET /api/prices/{isin}`
(raw + adjusted), `GET /api/positions | orders | cash | securities | notifications`. OpenAPI docs are at `/docs`.

## Layout

```
corpact/
  sources/      nse_live.py (real NSE APIs) · nse_csv.py · mt564.py · vendor_json.py
  http.py       resilient client: retries, rate limit, circuit breaker, record/replay
  live.py       live runner: real clock, bootstrap, scheduler     webhooks.py  signed outbound webhooks
  golden.py     multi-source reconciliation, amendments, cancels - what is true
  handlers/     share_events.py · dividend.py · restructuring.py - how each action is fixed + verified
  ledger.py     journaled, optimistic-checked, reversible writes - how a fix can be undone
  engine.py     scheduling by ex/pay date, atomic phases, catch-up, alerts
  notify.py     console · JSONL · webhook
  api.py + static/index.html   FastAPI + dashboard
samples/feeds/  sample NSE CSVs, MT564 files, vendor feeds
tests/          93 tests: parsers, golden record, every handler, reversal, idempotency, API,
                randomized differential tests (fast SQL path ≡ per-row Decimal path),
                live integration against a fake NSE (cookie gating, 503/429/timeouts, IP block,
                holidays), webhooks (signature, retry, dead-letter), SSE, auth, idempotency
corpact/bench.py  latency benchmark
docs/DESIGN.md  design decisions, trade-offs, what production would add
```

*Tickers and ISINs are used for realism. All prices, holdings and corporate-action events here are synthetic.*
