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
