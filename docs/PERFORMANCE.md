# Holdings and performance

The dashboard reports, for every account and for the portfolio as a whole:

- current holdings — **every** position, not just QQQ and PSQ
- cash, buying power, and total account value
- **time-weighted returns over 1, 3, 6 and 9 months and 1 year**
- account value over time, charted

`./qqq performance`, `GET /api/performance`, and the
Performance panel on the dashboard all render the same data.

---

## Where the numbers come from

Neither broker hands over a trustworthy "return over the last N months" in a
uniform way, so this is built in three layers.

### 1. The NAV ledger — exact, but only from installation onward

When the dashboard or CLI reads an account, the system records its value for
that day (Eastern time). A reading after the close replaces the day's first
one, and a mutual-fund account is read again after 9 pm, once its funds have
published the day's price. Nothing is recorded in dry-run mode, where prices
may be the simulator's:

```
NAV = cash available + Σ (position quantity × market price)
```

Stored append-only in `var/state/nav_history.jsonl`, one JSON object per line,
`fsync`'d on write. This layer is exact, needs no broker support, and works
identically for Schwab and IBKR.

Its limitation is obvious: **on day one it is empty**, so it cannot answer a
1-year question yet.

### 2. Broker-supplied history — used when it exists

**IBKR** publishes its own Portfolio Analyst NAV series
(`POST /pa/performance`), which is IBKR's own arithmetic and therefore the best
available answer. Two caveats shaped the implementation:

- IBKR rate limits it to roughly **one request per 15 minutes** because the
  calculation is expensive, so the result is cached and backfill runs at most
  once per account per process.
- The response schema is not fully documented publicly. The parser is
  defensive: if the shape does not match what it expects, it logs and returns
  "unavailable" so the next layer takes over, rather than raising or — far
  worse — inventing numbers.

**Schwab** publishes no performance endpoint at all.

### 3. Reconstruction — Schwab's fallback

Schwab does expose more than a year of transactions and daily price history, which is
enough to rebuild the series. The algorithm rolls the portfolio **backwards**:

1. Start from what the account holds *now* — the one state we know exactly.
2. Pull transactions for the window and group them by date.
3. Walk backwards day by day. For each day, value the current holdings at that
   day's official close, then undo the day's transactions to get the previous
   day's holdings and cash.
4. Record deposits, withdrawals and transfers as external flows.

Backwards is the only workable direction: forwards would require knowing the
starting state, which is exactly what we lack.

Reconstruction is **approximate**. It values at official daily closes and
assumes the transaction feed is complete. Every point it produces is tagged
`reconstructed`, the dashboard says so, and you should check it against your
statements before relying on it.

### Precedence

A measured snapshot always beats a reconstructed one for the same date —
observed history is never overwritten by an estimate. Backfill only fills dates
the ledger does not already have. It runs once a day, so days when nobody opened
the dashboard are filled in too.

### Deposits and withdrawals

A daily reading cannot tell a deposit from a gain. Every half hour the Schwab
transaction feed is checked for money crossing the account boundary; the daily
totals are kept in `var/state/account_flows.json` and taken out of every return.
IBKR's gateway does not list transactions, so an IBKR deposit still looks like
a gain.

---

## Why time-weighted return

Because a deposit is not performance.

Wire $10,000 into a $10,000 account and a naive `(end − start) / start` reports
a triumphant +100% month. Time-weighted return removes external cash flows so
the number reflects how the *investments* did:

```
r_i = (NAV_i − external_flow_i) / NAV_(i−1) − 1
TWR = Π (1 + r_i) − 1
```

A trade contributes **zero** external flow — buying QQQ moves value from cash
into shares without changing account value. Only money crossing the account
boundary counts: ACH, wires, journals, and securities transferred in or out.

Alongside the TWR each window also reports **net flows** and the **dollar
change excluding flows**, so you can see both what happened and why.

This is the same convention IBKR uses for its Cumulative Performance Series,
which keeps the two sources comparable.

---

## Reading the windows

Windows are **calendar** months back from today, with month-end handled
properly (31 March minus one month is 28 February, not 3 March).

Each window is anchored on the account value **as of the cutoff date**:

- if an observation lands exactly on the cutoff, that is the anchor;
- otherwise the last observation *before* it is used, as the best available
  estimate of the value on that day.

Anchoring on the first point *inside* the window would silently shorten the
period being reported — a "1 month" figure that actually covered 20 days.

### `*` means partial

A window marked `*` (dashboard and CLI) means history does not reach back far
enough to cover it. The figure shown is real but covers a shorter span than the
label implies — `covered_days` versus `requested_days` in the JSON tells you
how much shorter. Expect asterisks on the longer windows until either backfill
succeeds or enough days accrue.

---

## The chart

One line for the QQQ/PSQ accounts, one for the mutual-fund accounts, and one for
the combined portfolio. The table below it is grouped the same way.

Accounts differ enormously in size, so every series is **growth of 100 since its
own first day**, with deposits and withdrawals taken out. That puts them on a single shared axis — a second y-axis
would let two unrelated scales imply crossings and gaps that do not exist.
Hover for a crosshair with the indexed value and the actual dollar NAV on that
date.

Series colours are the validated categorical slots for this dark surface. They
were checked with a palette validator for lightness band, chroma floor,
colour-vision-deficiency separation, normal-vision separation and contrast — on
the all-pairs list, not just adjacent pairs. Every line is also directly
labelled, so identity never depends on colour alone. Do not substitute colours
by eye.

---

## Interpreting it honestly

- **These are account returns, not strategy returns.** A 1-year window mostly
  reflects whatever you were doing before this system existed.
- **Reconstructed history is an estimate.** Cross-check against statements.
- **IBKR history starts when this system did.** Its gateway cannot supply older
  values, so the account joins the totals on that day.
- **Returns are gross of taxes** and of any fees the broker does not report as
  transactions.
- **Combined figures carry an account's last value over days it has no reading
  for.** An account that joins later counts as money moved in, not as a gain.

---

## Files and endpoints

| Thing | Where |
|---|---|
| NAV ledger | `var/state/nav_history.jsonl` |
| Maths and windows | `src/trading/performance.py` |
| Reconstruction | `src/trading/backfill.py` |
| Deposits and withdrawals | `src/trading/flows.py`, `var/state/account_flows.json` |
| API | `GET /api/performance?months=12&backfill=true` |
| CLI | `./qqq performance [--json] [--no-backfill]` |
| Tests | `tests/test_performance.py`, `tests/test_flows.py` |

To rebuild history from scratch, delete `nav_history.jsonl` and run
`cli performance` — backfill will re-derive what the brokers can supply. Your
measured snapshots are lost by doing that, so keep a copy first.
