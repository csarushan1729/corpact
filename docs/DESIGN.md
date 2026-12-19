# Design notes

## Data flow

```mermaid
flowchart LR
  NSE[NSE CSV<br/>tier 1] --> N
  MT[Custodian MT564<br/>tier 1] --> N
  VA[Vendor A JSON<br/>tier 2] --> N
  VB[Vendor B JSON<br/>tier 2] --> N
  API[POST /api/notices] --> N
  N[Notices<br/>dedup by hash] --> G[Golden record<br/>field-level merge,<br/>tier precedence]
  G -->|CONFIRMED| S[Scheduler<br/>ex-date / pay-date,<br/>catch-up]
  G -->|EXCEPTION / PENDING| A[Alerts + ops resolve]
  A --> G
  S --> H[Handler.plan<br/>via Recorder]
  H --> V[Handler.verify<br/>invariants]
  V -->|pass| C[COMMIT + journal]
  V -->|fail| R[ROLLBACK → EXCEPTION]
  C --> NT[Notify: happened / impact / fixed]
  G -->|amended or cancelled<br/>after processing| REV[Replay journal backwards] --> S
```

## Event lifecycle

```
PENDING_CONFIRMATION ──(2nd source / tier-1)──► CONFIRMED ──(policy: routine)──► applied on its dates
                                                    │
                                                    └─(policy: needs a person)──► AWAITING_APPROVAL ─approve─► CONFIRMED
                                                                                         └─reject─► ON_HOLD (approve later)
CONFIRMED ──ex-date──► PARTIALLY_APPLIED ──pay-date──► COMPLETED ──undo──► ON_HOLD ──apply again──► CONFIRMED
        │                                           │                         │
        └──(conflict)──► EXCEPTION ◄──(failed check / conflict)───────────────┘
                            │  ops resolve
                            └──────────────► CONFIRMED (applied late if dates passed)
any state ──(tier-1 cancel)──► CANCELLED (journal replayed backwards if anything was applied)
```

## Decisions and why

**Decimal everywhere, stored as canonical text.** Floats would break the invariants (value conservation is checked to
the paisa). SQLite has no decimal type, so every number is stored as normalized decimal text.

**Handlers never write SQL.** They call `Recorder.set/insert/delete/add`. That gives three properties for free:
(1) an *optimistic check* (the row must be in the state the handler read), (2) a before/after journal row for every
field, (3) a generic inverse for reversal. Adding a new corporate action type means writing `plan` and `verify`, with
no persistence code.

**Plan, apply and verify run in the same transaction.** Verification reads the real post-state, not the plan. If an
invariant fails, the transaction is rolled back, so a half-applied corporate action cannot happen.

**Price history: factors, not rewrites.** Raw closes are immutable market data, and each event inserts one
`price_factors` row. Adjusted series are computed on read. Reversal deletes one row, and the raw series stays
auditable against the exchange.

**Field-level golden record.** Whole-record voting would either reject the NSE "Demerger" row (no terms) or let it
override the custodian. Merging field by field lets each source contribute what it knows, and conflicts are reported
per field ("amount: VENDOR_A says 24, VENDOR_B says 42").

**Enrichment vs amendment.** A source filling in a missing pay-date bumps the version quietly. A source *changing* a
value is an amendment, which triggers reversal if the event was already processed.

**Two phases for dividends.** Ex-date and pay-date are different days, with different things to fix. The receivable
(entitlement) between them is explicit, which is how real books work and what reconciliation needs.

**Order adjustment follows exchange practice.** For splits, quantity × m and price ÷ m, with buys rounded down and
sells rounded up to the tick so the client never gets a worse fill. Orders that round to zero shares are cancelled.
For dividends, only BUY limits are lowered by the dividend. Orders on merged or delisted securities are cancelled.

**Late is better than never, but loud.** If a phase's date has passed (late confirmation, outage), the next run applies
it and the notification says `Applied LATE`. Separately, any event still unconfirmed when its ex-date arrives raises a
critical alert, once.

**Reversal after later activity.** If a position was traded after the event, an exact restore would erase the trade. For
additive fields (quantity, cost, cash, shares outstanding), only this event's delta is removed, with a warning. For
everything else, the conflict is reported and the field is left alone.

## Approval policy

The policy is checked in `Engine.run()` *before* the first phase of an event, never in the middle. A half-applied
action is never paused for approval. An approval stores the event version it was given for, so an amendment
(new version) is not covered by the old approval and asks again. Reasons are computed when needed from the
golden record and the current book (exposure = affected quantity × last close), so changing a rule takes effect
for everything not yet applied. The scripted demo (`app.step`) auto-approves to stay deterministic; the dashboard
leaves that to the person.

## Dates and tax that the exchange doesn't give us

**Payment date.** NSE's corporate-actions feed has ex-date and record date but no payment date. Treating payment
as happening on the ex-date (an earlier version did) marks cash as paid weeks early. Companies Act 2013 requires a
declared dividend to be paid within 30 days of declaration, and the record date falls after declaration, so
`record date + 30 days` is the latest payment can be expected. `Event.expected_pay_date` uses it only when no
source supplies a date; the event is flagged `pay_estimated`, the desk labels it "expected by", and a real date
from any source (e.g. MT564 `:98A::PAYD`) replaces it through the normal golden-record merge.

**TDS threshold.** Income-tax Act s.194: no TDS on dividends to a resident individual while the year's dividends
from that company total ₹10,000 or less (₹5,000 before 1 April 2025). The dividend handler sums each account's
earlier entitlements from the same ISIN in the same April–March year, in both the set-based SQL path and the
per-row path, and withholds only when this payment takes the total over. A 0% account (funds) never withholds.
Simplification: the rate per account is configured (10% with PAN); lower-deduction certificates, 15G/15H and
non-resident treaty rates are not modelled.

**Live sample book.** No real portfolio is public, so live mode creates three sample accounts. They are opened at
the start of the watch window (today − 10 days) at that day's close. Catching up on actions whose ex-date has
passed is then correct, not an artefact: those holdings existed on the record date. The late-announcement
approval rule flags such catch-ups.

## Two exchanges live

BSE is a second primary source next to NSE (`sources/bse_live.py`). Both feeds are parsed by one parser
(`nse_csv.parse_purpose`) after normalising BSE's `Rs. - 21.5000` style; the regexes accept both exchanges'
wording, and are tested on strings exactly as each exchange prints them. BSE keys companies by scrip code: the
BSE securities list (`ListofScripData`, `SCRIP_CD -> ISIN_NUMBER`) is loaded at bootstrap into `bse_scrips`, and
a row whose code isn't there becomes a notice for review. It is never matched by short name, because a wrong
match would apply someone else's action to a holding. BSE's API sits behind Akamai and answers only requests with
BSE's Origin/Referer, so the adapter sends them; if BSE still refuses (it blocks some cloud ranges), the source is
DOWN, one message says so, and NSE alone drives processing.

Same-day dividends are summed per source before reconciliation (`combine_same_day_dividends`), with a breakdown in
a fixed order, so NSE's single combined line and BSE's separate interim/special rows produce identical terms.

**Matching.** A notice joins an event by (ISIN, type) and ex-date. An exact ex-date always wins. Non-dividend types
fall back to the closest ex-date within 30 days (a source may lag a date change); cash dividends never do. Under
T+1 the ex-date equals the record date and both exchanges publish it identically, so a different ex-date means a
different dividend (an interim and a final a few weeks apart must stay two events, not one false conflict).

## Loading someone's own book

`Engine.load_book` replaces the book in one transaction: the whole unreversed journal is replayed backwards
(globally, newest first, so actions on the same security unwind in the right order), the book tables are
replaced, and every event is reset (`phases_done = []`) and reconciled again. Source/terms resolutions are kept
(they are facts about the data); approvals, holds and rejections are dropped (they were judgements about a
different book). Then `run()` applies whatever is due under the approval policy. Old messages stay in the table
for audit; the desk's feed starts at the load (`kv.feed_from`), so the API's ids stay monotonic for the SSE stream
and webhooks.

**Not held.** With a real book, most exchange announcements concern companies nobody holds. An event with no
position and no open order in its ISIN, and nothing applied yet, is set to NOT_HELD silently, whether it is
confirmed, unconfirmed or disputed, so neither messages nor decisions are generated for it. Price history for
unheld securities is therefore not adjusted; a production system would adjust market data universally and keep
"relevance" as a desk filter.

## Integration design

* **One HTTP client for every external call.** Retries, backoff, rate limits, the circuit breaker, cookies and
  archiving live in one place (`http.py`); adapters only know URLs and formats. A new source is a parser, not
  plumbing.
* **Fail soft, alert once.** A source outage never crashes a poll. `FetchResult.errors` feeds a per-source UP/DOWN
  state with one alert per transition. Events already confirmed by another source keep processing.
* **Record/replay** makes the integration testable and demonstrable without the network. Tests run against a fake
  NSE that reproduces the real quirks: cookie gating, padded CSV headers, combined subjects, holiday 404s, 503/429,
  timeouts, IP blocks.
* **Push beats poll for consumers.** Webhooks are signed (HMAC with a timestamp, so receivers can reject replays),
  retried with backoff and dead-lettered with a full attempt log. SSE serves dashboards. Both are fed by the same
  notification store, so neither can miss an event the other saw.
* **Safe writes:** API key on every state-changing endpoint; `Idempotency-Key` on inbound notices.

## Latency design

* **Detection beats processing.** The biggest latency in corporate actions is learning about the event, so ingestion
  is event-driven (push API, or `watch` polling every second) and each notice is folded into the golden record and
  applied immediately if it is due.
* **Two paths, one result.** The exact cases run set-based in SQLite with integer arithmetic (shares, paise, ticks);
  everything else runs per row in Decimal. Rows are partitioned before any write. A randomized differential test
  requires both paths to produce identical state.
* **Audit doesn't cost a round trip per row.** `journal_bulk` captures before/after images inside the same
  `INSERT … SELECT` that computes them; reversal is set-based too, with per-row delta handling only for rows that
  moved on since the event.
* **The 2-phase dividend helps latency too.** The ex-date phase (price factor, entitlements) is what trading and
  risk need at the open; the heavier cash credit runs on pay-date.
* **What production would add for another order of magnitude:** Postgres with the holdings update sharded by account
  range across workers (positions are independent per account); pre-staging the plan as soon as an event is
  confirmed so the ex-date cut-over only swaps it in; and publishing the O(1) market-facing changes (price factor,
  security master, open orders) to trading systems before the bulk holdings rewrite completes.

## Simplifications (and what production would add)

* **Entitlement date:** holdings at processing time on the ex-date are taken as the record-date holdings. With T+1
  settlement (India, and the US since 2024) ex-date = record date, so this matches. Production would compute
  settled positions as of the record date from the trade ledger, and handle due-bills and market claims for trades
  that settle across the record date.
* **Voluntary and elective events** (buybacks, tender offers, open offers, rights *subscription*, DRIPs) need holder
  elections and deadlines. They are detected and routed to ops here, and would need an election workflow.
* **Tax:** a flat per-account withholding rate. Production would use treaty rates, residency, and Indian
  cost-of-acquisition rules for demergers (company-published apportionment ratios are supported via
  `cost_alloc_child_pct`).
* **Tax lots:** cost basis is tracked per position, not per lot.
* **Index / benchmark weights, derivatives** (F&O contract adjustments, lot sizes) and **multi-currency** events are
  out of scope, but they follow the same handler pattern.
* **Sources:** in production these would be scheduled pollers / SFTP / SWIFT gateway listeners with retries and
  dead-letter queues. The adapters are deliberately stateless, so that is just a scheduling concern.
* **Storage:** SQLite with WAL is enough for a demo. The repository and recorder are the only SQL touchpoints, so
  moving to Postgres means changing those two modules.
