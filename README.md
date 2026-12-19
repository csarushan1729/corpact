# corpact

**A corporate actions desk, written in Python.** It watches the market for corporate actions, works out what
each one means for a portfolio, fixes every number that changes, checks its own work, and tells you in plain
words what happened, what it touched and what it fixed. Routine actions go through on their own. Anything risky
waits for a person to approve. Anything can be undone.

```
pip install -e ".[dev]"
python -m corpact serve          # the desk in your browser at http://127.0.0.1:8000 (a sample week)
python -m corpact serve --live   # the same desk on real NSE data and today's date
python -m corpact demo           # the sample week in the terminal, start to finish
pytest                           # 129 tests
```

---

## What problem this solves

When a company does something to its shares, a lot of numbers elsewhere quietly become wrong.

Say Reliance announces a **1:1 bonus**. On the ex-date every holder should own twice as many shares. The
historical prices before that day should be halved, or every chart shows a fake 50% crash. An open order to buy
500 shares at ₹1,500 should become an order to buy 1,000 at ₹750. The exchange's count of shares outstanding
doubles. If any one of these is missed, a portfolio is misvalued, a risk model sees a crash that never happened,
or an order executes at a price nobody intended.

A **dividend** works differently. The share count stays the same, but every holder is now owed cash. Some of them
have tax withheld, the share price drops by the dividend on the ex-date, and the money arrives weeks later. A
**demerger** creates a brand-new security out of thin air and has to split the original purchase cost between the
two. A **merger** makes one security disappear entirely.

These are corporate actions. A desk at a bank or fund has to catch every one, apply it correctly, on the right
day, to every account, and be able to prove it. That's what this system does.

## How it works, start to finish

### 1. Finding out

The system doesn't wait to be told. In live mode it **asks both Indian exchanges, NSE and BSE, every five
minutes** for corporate actions from ten days back to sixty days ahead. It also keeps NSE's full list of listed
companies (so it knows every ISIN), BSE's list of companies (BSE identifies a company by a six-digit scrip code,
so this is how a BSE announcement is matched to an ISIN), and NSE's official daily closing prices, which it
needs for price adjustments.

Asking two exchanges is the point. Every action is announced on both, and the system checks that they say the
same thing before it touches a holding. It also gets something NSE doesn't publish: BSE lists the **actual
payment date** of a dividend.

Neither exchange makes this easy. NSE's API only answers clients that look like a browser session; BSE's sits
behind a firewall that turns away anything without a browser's headers. Both limit how fast you can call them and
sometimes block cloud servers. So every call goes through one careful client (`corpact/http.py`):

- It visits the NSE home page first to pick up the cookies the API insists on, and does that again if they expire.
- It retries timeouts and server errors with growing, randomised waits, and respects NSE's "try again in N
  seconds".
- It rate-limits itself, and if NSE keeps failing it stops calling for a minute instead of hammering it
  (a circuit breaker).
- It keeps a copy of every response with a fingerprint and timestamp, so you can audit exactly what NSE said, or
  replay a recorded day later.

When an exchange goes down you get one "source down" message and later one "source back" message, never a
flood. If BSE is unreachable, NSE alone keeps the desk running.

In practice no desk trusts a single feed, so the sample week also reads three other kinds of source, each with its
own adapter:

| Source | Format | How much we trust it |
|---|---|---|
| NSE (exchange) | its daily file, or the live API | High |
| BSE (exchange) | its live API | High |
| Custodian / depository | SWIFT **MT564**, the bank-to-bank standard for corporate-action notices | High |
| Two data vendors | JSON | Lower |
| Anything else | `POST /api/notices` | You decide |

Each adapter turns its format into the same simple "notice". Reading the exchanges takes the most work, because
the important part is free text, and the two write the same thing differently:

| | NSE | BSE |
|---|---|---|
| Split | `Face Value Split (Sub-Division) - From Rs 10/- To Rs 1/-` | `Stock Split From Rs.10/- to Rs.1/-` |
| Bonus | `Bonus 1:1` | `Bonus issue 1:1` |
| Dividend | `Dividend - Rs 21.50 Per Share` | `Final Dividend - Rs. - 21.5000` |
| Interim + special | one line: `Interim Dividend - Rs 6.25 Per Share/Special Dividend - Rs 10 Per Share` | two rows |
| Rights | `Rights 1:14 @ Premium Rs 553/-` | `Right Issue of Equity Shares` (no terms) |

One parser reads both. Dividends paid on the same day are added together whichever way they're listed, so NSE's
one line and BSE's two rows agree at ₹16.25. A BSE rights notice without terms still counts: it confirms the
action and its dates, and NSE supplies the ratio and price. The parser recognises things that aren't corporate
actions at all (an AGM notice, say), and sends buybacks (where each holder has to choose) to a person. If it
meets a sentence it can't understand, or a BSE scrip code it can't map to an ISIN, it says so instead of
guessing.

Reading the same file twice does nothing: notices are recognised by their content.

### 2. Deciding what's true

Different sources describe the same event differently, sometimes wrongly, and they change their minds. All notices
about one event are merged **field by field** into one "golden record". Notices belong to one event when they're
about the same company and the same kind of action, with the same ex-date. Splits, mergers and the like may also
match on an ex-date within a few weeks, because a source can report a moved date before the others catch up.
Dividends never do: a company can pay an interim and a final dividend weeks apart, and both exchanges always
publish the same ex-date, so a different date means a different dividend.

- **Gaps get filled.** NSE might say only "Demerger"; the custodian adds the ratio and the new company's ISIN.
  Together they make a complete event.
- **Corrections replace what came before.** A custodian's `REPL` message replaces its earlier `NEWM`.
- **Disagreements are settled by trust.** If the trusted sources agree, they win and the disagreeing vendor is
  noted. If they don't agree (NSE says ₹21.50, BSE says ₹25), the event is **not applied**. It goes to a person
  with both versions side by side, and they pick one.
- **Confirmation.** One trusted source, or two vendors that agree, is enough. A lone vendor waits. If the ex-date
  arrives first, an urgent alert goes out, and the event is applied late once confirmed.

### 3. Deciding whether a person needs to look

Not every action deserves the same treatment. An ordinary ₹10 dividend from a large company is routine. A merger,
which makes one security vanish, is not. So before anything is written, every confirmed action passes through an
**approval policy**:

| Needs a person when… (defaults) | Why |
|---|---|
| it's a merger, demerger, rights issue, consolidation, delisting or stock dividend | these change *what* you own, not just how many |
| it's a special dividend, or larger than 5% of the share price | a common data-entry mistake, with real money attached |
| it was announced more than a day after its ex-date | prices have already moved; worth checking before rewriting history |
| the holdings affected are worth more than ₹50 lakh | size alone justifies a second pair of eyes |

Everything else (ordinary dividends, bonus issues, splits, ticker changes) goes through automatically on its date.
The rules can be changed in the **Approval rules** tab or with `PUT /api/policy`.

An action that needs a person shows up under **Needs you**. It says why, previews exactly what it will change,
and has **Approve** and **Reject** buttons. Each approval covers one exact version of the terms: if a source
corrects the figures after you approved, it comes back to you, because you approved something different. A
rejected action can still be approved later. Every decision is kept with the note the person wrote.

### 4. Fixing the numbers

Each kind of action has a handler that knows what changes:

| Action | Holdings | Price history | Open orders | Cash | Security master |
|---|---|---|---|---|---|
| Split / consolidation | shares × ratio; fractions paid out as cash; cost unchanged | rescaled | quantity and limit rescaled to the tick; orders too small to survive are cancelled | cash for fractions | shares outstanding, face value |
| Bonus / stock dividend | shares × (old+new)/old | rescaled | same as a split | cash for fractions | shares outstanding |
| Cash dividend | unchanged | × (price − dividend) / price | buy limits lowered by the dividend | owed on the ex-date, paid on the payment date | none |
| Rights issue | rights credited as a tradeable instrument | adjusted to the theoretical ex-rights price | limits adjusted | none | new rights security |
| Demerger | new company's shares credited; purchase cost split between the two | adjusted | adjusted | cash for fractions | new security |
| Merger | old shares closed, acquirer's shares credited, cost carried over | none | cancelled | cash for fractions and any cash portion | old security delisted |
| Ticker change | unchanged | unchanged | unchanged | none | new name; the old ticker still works |
| Delisting | flagged for review | none | cancelled | none | marked delisted |

Two details are worth calling out because they're easy to get wrong.

**Dividend tax (TDS).** Indian companies withhold 10% tax on dividends to resident individuals, but only once
the dividends from that company in the financial year (April to March) go above **₹10,000**. Below that, nothing
is withheld. (The limit was ₹5,000 before April 2025.) The system adds up each account's dividends from each
company in the year and withholds only when the total crosses the line.

**The payment date.** NSE publishes ex-dates and record dates but **not** the date the money is actually paid.
BSE does, when it has it, and the golden record takes it from there. When no source has it, the system uses the
law instead: under the Companies Act 2013 a company must pay within 30 days of *declaring* a dividend, and the
record date comes after the declaration, so payment is expected by 30 days after the record date at the latest.
The desk shows that date as an estimate, and a real date from BSE or a custodian replaces it. The cash stays
"owed", not "paid", until then.

**Price history is never overwritten.** The real closing prices stay exactly as they traded. Each action adds one
adjustment factor, and adjusted prices are calculated from those factors when needed (the standard approach used
by CRSP). Undoing an action just removes its factor.

### 5. Making sure it's right

Every action runs as **plan → apply → check → commit**, inside one database transaction. If a single check fails,
nothing is kept: the books are exactly as they were, and the action goes to a person with the reason.

The checks are the invariants an operations person would test by hand:

- the value of each holding is the same before and after a split, bonus or consolidation (new shares × adjusted
  price + cash for fractions = old shares × old price)
- purchase cost is conserved across a demerger or merger
- every dividend entitlement equals eligible shares × rate, and net = gross − tax
- no negative holdings, and no open orders left on a dead security

All amounts use exact decimals, never floating point.

### 6. Telling you

Every step produces a message, written for a person, not a log file:

> **Applied** Reliance Industries Ltd's bonus issue 1:1: updated 3 holdings, 2 open orders, the price history and
> the security master. 5 of 5 checks passed. *[Undo] [Show what changed]*

**Show what changed** opens a small ledger: account by account, the old value struck through and the new value
next to it. The same message goes to the dashboard instantly (Server-Sent Events) and to any connected system:
Slack, Teams, or your own endpoint. Outgoing messages are signed with HMAC so the receiver can verify they're
genuine, are retried if the receiver is down, and every delivery attempt is logged.

The kinds of message:

| | |
|---|---|
| **Announced** / **Waiting** | a new action has been seen; it's confirmed, or waiting for a second source |
| **Needs approval** | matches an approval rule; Approve / Reject / preview |
| **Needs you** | sources disagree, or it couldn't be applied; the message says why and what to do |
| **Applied** | what changed (including dividend cash being paid), with Undo |
| **Corrected** | a source changed the terms after it was applied; old version undone, new one applied |
| **Undone** / **Re-applied** / **Approved** / **Rejected** | a person's decision, with their note |
| **Couldn't read** | a source said something the parser didn't understand |
| **Source down** / **Source back** | NSE or another feed stopped or came back |
| **Not in our books** | an action on a company nobody here holds: nothing to do |

### 7. Undoing, and when the facts change later

Every single change is written to a **journal**: which table, which row, the old value, the new value, why, and
which run did it.

- **Undo.** Any applied action can be undone from its message. The journal is replayed backwards, the message lists
  exactly what was put back, and the action stays on hold until someone clicks **Apply it again**, which rebuilds
  exactly the same result (a test checks this).
- **Corrections.** In the sample week, the custodian changes Infosys's dividend from ₹21.50 to ₹22 *after* it was
  applied. The system reverses the ₹21.50 changes, asks for approval again, applies ₹22 and reports each step.
- **Cancellations** restore the books exactly; a test compares every table to its state before the action.
- If a holding was traded after the action, undoing it removes only that action's effect and warns, instead of
  wiping out the trade.

## The desk

The browser page is built for an operations person who has never seen the code.

- **The header** shows today's date, whether it's watching NSE and BSE (and when it last checked and will next check),
  and a red **"N need you"** button when something is waiting.
- **Corporate actions** on the left, grouped by what they need from you: *Needs you, Waiting for information,
  Scheduled, Applied (payment pending), Done, Undone/rejected/cancelled, Not in our books*. Each card says in words what holders get and
  who reported it.
- **Activity** on the right: every message, filterable (*Needs you*, *Changes to the books*, *Approvals,
  corrections, undo*), with its buttons right on it.
- **An action's page** reads top to bottom: the terms and dates; a progress line (first reported → confirmed →
  approved → ex-date → payment); a panel saying what's happening and the one thing to do; what it changed (or
  will change); where every piece of information came from and whether the sources agree; and the full history,
  with the raw journal under *Technical details*.
- **Tabs** at the bottom: holdings, open orders, cash, price history (as traded vs adjusted), data-source
  health, approval rules, and notifications (connect Slack or a webhook, send a test, see deliveries).

## Your own holdings

The holdings tab has **Upload holdings**: a CSV of `account, symbol, quantity`, optionally `avg_cost` and
`tds_rate` (download the template from the same place; `samples/holdings_example_live.csv` is a real-looking book
with Bosch, whose bonus 3:1 and split ₹10→₹2 share an ex-date, and GAIL, with an interim dividend).

- The whole file is checked first. Every problem is listed by row ("'RELIANCEE' isn't a listed NSE symbol. Did
  you mean RELIANCE?", "TDS is a percentage: write 10 for 10%", "MY_FUND holds INFY on row 3 already"), and if
  there's any problem, nothing is loaded.
- Loading replaces the book. Everything done to the old one is undone first, newest change first, from the
  journal, so no trace of it is left in prices or the security master. Then every corporate action is worked out
  again for the new holdings, as held from the start of the window (live) or of the sample week. Decisions about
  which source to trust are kept, because they're about the data. Approvals are asked again, because they were
  given for a different book: ₹50 lakh of holdings in one book might be ₹5 lakh in another.
- Actions on companies the book doesn't hold go to **Not in our books**, silently. The exchanges list hundreds of
  actions in a window; a 15-stock book should see its own and nothing else, including disagreements about
  companies it doesn't hold.
- Live mode can switch back with **Use the sample book again**; the sample week has **Reset demo**.

## Two modes, one engine

| | Sample week (`demo`) | Live (`--live`) |
|---|---|---|
| Corporate actions | sample NSE, MT564 and vendor files | **NSE's and BSE's corporate-actions APIs**, every 5 minutes |
| Companies | 10 well-known names | **every NSE-listed equity**, from NSE's own list |
| Prices | simulated | **NSE's official daily closing prices** (bhavcopy), refreshed after 18:30 |
| Date | a scripted week, 18–29 Dec 2026; you step through it | today, in India time |
| Holdings | three sample accounts, or yours | three sample accounts holding every stock with an action, or yours |

Until you upload your own, live mode uses a **sample book**: three accounts (a fund, a PMS account, and an
individual) holding every stock with an action in the window. The book is treated as bought ten days ago at that
day's closing price. That makes catching up honest: a dividend that went ex last week really was owed to these
holdings, so the system applies it, late, and the approval rules flag it as late.

Everything else (the golden record, approvals, handlers, checks, journal, messages) is the same code in both
modes.

**Try the sample week:** open the desk, press **Run today**. Infosys's dividend is waiting for approval (the
holdings are worth more than ₹50 lakh). TCS's dividend is waiting for a decision, because one vendor says ₹24
and another says ₹42. Approve one, decide the other, then press **Next business day** a few times and watch the
Infosys correction arrive, get undone, come back for approval and get re-applied.

## Speed

Two kinds of speed matter here, and they're different problems.

**How soon the books are right after an announcement.** If you check once a day, the worst case is a day, however
fast the code is. corpact is event-driven: a notice pushed to `POST /api/notices` is reconciled, applied, checked
and announced in about **20 ms** (p99 ≈ 32 ms) for a typical stock with a thousand holders. A file dropped into a
watched folder is picked up in about 160 ms.

**How long one action takes across a huge book.** This is what has to finish between the ex-date cut-over and the
market opening. `python -m corpact bench --holders 1000000`, with a million holders and a hundred thousand open
orders, every change journaled and checked, on a 2-core machine:

| Action | Changes | Time |
|---|---|---|
| Split 10:1 | 1.2 million | ≈ 5 s (the first version took 39 s) |
| Bonus 1:1 | 1.2 million | ≈ 5 s |
| Split 3:2, with fractions paid in cash | 1.25 million | ≈ 6 s |
| Dividend, ex-date (entitlements + tax) | 1.05 million | ≈ 7 s |
| Dividend, payment (a million cash credits) | 2 million | ≈ 10 s |

The speed comes from doing the common, exact cases (whole-number ratios, whole-paise dividends) as a few
set-based SQL statements in exact integer arithmetic instead of a million Python loop iterations, while the
awkward rows (fractions, odd lots) still go through careful per-row decimal code. Before-and-after values are
written to the journal in the same statements, so the fast path is just as auditable and reversible. To make sure
the fast path is never wrong, the tests run both paths on randomly generated portfolios and require identical
results. Building that test caught two ordering bugs and one genuine rounding bug in the original code (a 1:7
consolidation of 14 shares gave 1 share instead of 2).

## Using it from other systems

All of it is available over HTTP (FastAPI; interactive docs at `/docs`):

| | |
|---|---|
| `GET /api/events`, `GET /api/events/{id}` | actions, with every source's version and the journal |
| `POST /api/events/{id}/preview` | dry run: what would change, without writing anything |
| `POST …/approve`, `…/reject`, `…/resolve`, `…/reverse`, `…/reapply`, `…/retry` | the desk's buttons |
| `GET` / `PUT /api/policy` | the approval rules |
| `POST /api/book/check`, `POST /api/book`, `GET /api/book/template` | check, then load, a holdings file (all-or-nothing; 422 lists every problem) |
| `POST /api/notices` | push a notice in (supports `Idempotency-Key`) |
| `GET /api/stream` | live messages as Server-Sent Events, resumable with `Last-Event-ID` |
| `POST /api/webhooks` | subscribe; returns a signing secret once |
| `GET /api/positions`, `orders`, `cash`, `securities`, `prices/{isin}`, `notifications` | the books |
| `GET /api/sources/health`, `GET /api/metrics` | feed health, latency percentiles |

Set `CORPACT_API_KEY` and every endpoint that changes something requires an `X-API-Key` header.

## Running it

- `python -m corpact live-check` calls the real NSE and BSE endpoints from your machine and reports what worked,
  how long it took, how many actions both exchanges confirmed, and any announcements it couldn't parse. It also records the responses so they can be replayed (an
  Indian home connection works best; NSE often blocks cloud servers).
- `render.yaml` deploys two services: the sample week, and live mode (Singapore region, API key generated
  automatically). If NSE blocks the server, the Data sources tab shows it, and recorded data can be replayed with
  `CORPACT_HTTP_MODE=replay`.

## What's where

```
corpact/
  sources/      one adapter per source: nse_live.py and bse_live.py (the real exchange APIs), nse_csv.py
                (also the shared parser for both exchanges' wording), mt564.py, vendor_json.py
  http.py       the careful HTTP client: cookies, retries, rate limit, circuit breaker, record/replay
  golden.py     merging sources into one golden record: what is true
  engine.py     scheduling by date, the approval policy, atomic phases, undo, alerts, messages
  handlers/     share_events.py, dividend.py, restructuring.py: how each action is fixed and checked
  ledger.py     the journal: every change recorded, and replayed backwards to undo
  live.py       live mode: today's date, the five-minute watch, the sample book
  book.py       reading and checking an uploaded holdings file
  describe.py   turns journal rows into the "old → new" ledger people read
  notify.py, webhooks.py   messages to the console, a file, Slack/Teams, signed webhooks
  api.py, static/index.html   the HTTP API and the desk
tests/          129 tests: every parser and handler (on the exchanges' real wording), the golden record,
                NSE and BSE agreeing and disagreeing, approvals, undo and corrections, tax thresholds,
                holdings upload, the API, webhooks, the stream, live mode against a fake NSE and BSE
                (cookie gating, BSE's firewall, rate limits, outages, holidays), and fast path = careful path
docs/DESIGN.md  the reasoning behind the design, and what a production version would add
```

*In the sample week, tickers and ISINs are real but prices, holdings and events are made up. In live mode the
corporate actions, companies and prices are the exchanges' real data; the holdings are a sample until you upload
your own.*
