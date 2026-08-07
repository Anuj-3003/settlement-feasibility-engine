# Guide

This document is a companion to `README.md` and `ASSIGNMENT.md`. It covers
three things: how to run and test the engine by hand, how the engine actually
works under the hood, and a log of every change made against this codebase
with the alternatives that were considered and rejected.

Table of contents:

1. [Running and testing manually](#1-running-and-testing-manually)
2. [Technical deep dive](#2-technical-deep-dive)
3. [Changes implemented, and the alternatives considered](#3-changes-implemented-and-the-alternatives-considered)

---

## 1. Running and testing manually

### Setup

```bash
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### Run one of the four provided cases

```bash
python run.py cases/case1_feasible_even
python run.py cases/case2_infeasible_minima
python run.py cases/case3_balloon
python run.py cases/case4_tiers
```

Each prints the full `Result` as JSON: `feasible`, `pay_shape_used`, the
`schedule` (one row per used cadence date — date, creditor payment, program
fee, bank fee, running balance), and, when infeasible, `additional_funds`
(the Part 2 minima).

### Run the automated test suite

```bash
pytest -q                 # everything: smoke + example cases + full suite
pytest tests/test_engine.py -q -v   # just the new coverage, verbose
```

34 tests total: 6 scaffolding smoke tests (given), 4 example-case tests
(given, previously failing, now pass), and 24 new tests in
`tests/test_engine.py`.

### Building and running your own case by hand

A case is just three JSON files in a folder — nothing about the loader is
special-cased per creditor. To try your own scenario:

```bash
mkdir cases/my_case
```

`cases/my_case/client.json` — the escrow account. `ledger` must already
contain the client's drafts as `credit` entries; any `debit` entries are
other, already-committed obligations you're not allowed to touch:

```json
{
  "draft_amount_cents": 15000,
  "draft_day": 1,
  "first_draft_date": "2026-01-01",
  "last_draft_date": "2026-06-01",
  "as_of_date": "2025-12-31",
  "current_balance_cents": 0,
  "ledger": [
    {"date": "2026-01-01", "amount_cents": 15000, "type": "credit"},
    {"date": "2026-02-01", "amount_cents": 15000, "type": "credit"},
    {"date": "2026-03-01", "amount_cents": 15000, "type": "credit"},
    {"date": "2026-04-01", "amount_cents": 15000, "type": "credit"},
    {"date": "2026-05-01", "amount_cents": 15000, "type": "credit"},
    {"date": "2026-06-01", "amount_cents": 15000, "type": "credit"}
  ]
}
```

`cases/my_case/offer.json` — what's owed and the settlement percentage:

```json
{
  "creditor": "ExampleCo",
  "creditor_balance_cents": 60000,
  "original_balance_cents": 70000,
  "settlement_pct": 0.6,
  "first_payment_date": "2026-01-31"
}
```

`cases/my_case/creditor_rules.json` — the creditor's constraints:

```json
{
  "max_terms": 6, "max_payments": 6,
  "min_payment_cents": 2000, "max_token_pays": 3,
  "min_payment_tiers": [],
  "even_pays": false, "is_ballooning_allowed": false, "max_segments": 2,
  "bank_fee_cents": 500, "program_fee_pct": 0.15
}
```

Then:

```bash
python run.py cases/my_case
```

Things worth deliberately breaking to see the engine react:

- Set `first_payment_date` to a date past `last_draft_date` → immediately
  infeasible, `additional_funds` reports "no schedule is possible regardless
  of additional funds" on both options (see §2.5 below — no amount of money
  fixes a missing cadence date).
- Shrink `draft_amount_cents` until the account can't cover
  `min_payment_cents` at all → infeasible, and `additional_funds` reports the
  smallest lump/increment that would fix it (or a guardrail rejection if
  that amount is unreasonably large).
- Set `even_pays: true` and `is_ballooning_allowed: true` together → the
  engine follows `even_pays` (see §3, "even wins on conflicting flags").
- Add a `min_payment_tiers` entry like `[[3, 8000]]` with a small
  `max_payments` → forces the tier floor to dominate, likely infeasible if
  the account can't support it, which is itself a useful thing to observe.

### Interactive exploration (Python REPL)

For quickly inspecting intermediate values — the cadence dates, the
per-window capacity, or a specific payment vector — without going through
`evaluate_offer`:

```python
from feasibility.models import load_case
from feasibility.timeline import build_timeline
from feasibility.shapes import floor_at, staircase_vectors

client, offer, rules = load_case("cases/case4_tiers")
tl = build_timeline(client, offer, rules, extra_credits=())
print(tl.cadence)     # the m cadence dates <= horizon
print(tl.capacity)    # A_1..A_m, the tightest balance per window
print([floor_at(i, rules) for i in range(1, 8)])
```

---

## 2. Technical deep dive

### 2.1 What the application does

Given a client's escrow account (the SDA), a settlement offer against one
creditor, and that creditor's payment rules, `evaluate_offer` answers two
questions:

1. **Can we pay this off without the account ever going negative?** If yes,
   produce one valid payment schedule — creditor payment, our program fee,
   and the bank's flat fee, on each date they're due — chosen so that our fee
   is collected as early as the rules and the cash allow.
2. **If not, how much more money would make it work?** Two independent
   answers: the smallest one-time top-up, and the smallest permanent bump to
   every future monthly deposit — each checked against a sanity-cap
   ("guardrail") so the answer can't recommend something absurd.

Everything is integer cents and calendar dates; nothing is hard-coded per
creditor — `creditor_rules.json` is the only place creditor-specific behavior
comes from.

### 2.2 Module map

```
feasibility/
├── models.py    given: dataclasses, JSON loaders, date/EOM helpers (2 bugs fixed, see §3)
├── money.py     round_half_up() — the one place rounding happens
├── timeline.py  ledger → cadence dates + per-window capacity; the independent simulator
├── shapes.py    floor_at() + the three payment-vector generators (even/balloon/staircase)
├── solver.py    fee placement (the core derivation) + candidate search + Part 2 binary search
└── engine.py    evaluate_offer(): orchestration only, plus the given Result/ScheduleRow shapes
```

Data flows one direction: `models` → `timeline` → `shapes` → `solver` →
`engine`. Nothing downstream is imported by anything upstream.

### 2.3 The central derivation: earliest-safe fee placement

This is the one piece of math the rest of the system is built around, so it's
worth deriving in full.

**Setup.** Let `D_1 < D_2 < ... < D_m` be the cadence dates on or before the
horizon (`last_draft_date`). For a candidate payment vector (`k` creditor
payments, `k <= m`), define at each cadence date `i`:

- `capacity_i` — the *tightest* the account balance gets, from committed
  ledger entries alone (drafts + other creditors' fixed debits), over the
  window from `D_i` up to (not including) `D_{i+1}` — or through the horizon
  for the last window. This is a minimum, not a snapshot, because a
  committed debit later in the window could dip the balance below what it
  was exactly at `D_i`.
- `cum_payments_i`, `cum_bank_i` — cumulative creditor payments and bank fees
  scheduled on or before `D_i` (fixed once the payment vector and `k` are
  chosen).
- `slack_i = capacity_i - cum_payments_i - cum_bank_i` — how much of the
  window's tightest point is *not* already spoken for by payments and bank
  fees, i.e. how much fee this date's window can additionally absorb.

**Goal.** Choose `cumFee_i` (cumulative program fee collected by date `i`)
to be as large as possible at every `i` (front-loaded), subject to:

- (a) non-decreasing — fee, once collected, stays collected;
- (b) `cumFee_i <= slack_i` for every `i` — the balance must stay `>= 0` at
  every date, including with the fee added in;
- (c) `cumFee_m = program_fee_total` — the fee must be fully collected by
  the horizon.

**Why greedy fails.** The naive answer — "collect as much fee as `slack_i`
allows, today" — is wrong. Because `cumFee` is non-decreasing, committing a
large `cumFee_i` today constrains every *later* `cumFee_j` (`j > i`) to be at
least that large too (by (a)), which then has to satisfy `cumFee_j <=
slack_j` (by (b)). If some later window `j` has less slack than what greedy
already committed at `i`, greedy has just made the schedule infeasible for no
reason — it stranded a later, tighter window.

**The fix.** `cumFee_i` must respect not just `slack_i` but every slack from
`i` onward, since whatever is collected by `i` is a floor on everything
after it:

```
cumFee_i = min( program_fee_total, min(slack_j for j >= i) )
         = min( program_fee_total, suffix_min(slack)_i )
```

`suffix_min` is non-decreasing in `i` by construction (a shrinking window's
minimum can only rise or hold), so `cumFee` built this way is automatically
non-decreasing — condition (a) is free. It's also the *provably maximal*
value satisfying (b) at every index simultaneously: any larger `cumFee_i`
would exceed `slack_j` at whichever `j >= i` achieves the suffix minimum.

**Feasibility of the fee, and why it's simpler than it looks.** Condition
(c) becomes `min(program_fee_total, slack_m) = program_fee_total`, i.e.
`slack_m >= program_fee_total` — just the *last* window needs enough room.
This is correct, not an approximation: in the worst case, the entire fee can
be collected in one shot on the very last cadence date (`cumFee` staying `0`
everywhere before it), so nothing about earlier windows can block fee
*feasibility* — only how early it gets front-loaded.

Per-date fee amounts are then just the first difference of `cumFee`:
`fee_i = cumFee_i - cumFee_{i-1}` (with `cumFee_0 := 0`).

### 2.4 Candidate search and the objective

For a fixed `k` (number of creditor payments, `1 <= k <= min(max_payments,
max_terms, m)`), `feasibility/shapes.py` produces one or more valid payment
vectors depending on which creditor flag is set:

| Flag | Generator | Vectors per `k` |
|---|---|---|
| `even_pays` | `even_vector` | exactly 1 |
| `is_ballooning_allowed` | `balloon_vector` | exactly 1 |
| neither | `staircase_vectors` | one per way to split `k` positions into `<= max_segments` consecutive runs |

Every generator only ever emits a vector that already satisfies the exact
sum, non-decreasing order, and floors — `solver.solve()` re-checks these as
a cheap safety net, but the real filter is `place_fee` (§2.3): a candidate
survives only if `slack_m >= program_fee_total` and every `slack_i >= 0`.

Surviving candidates are ranked by one lexicographic key:

```python
key = (tuple(cum_fee), -k, tuple(-p for p in payments))
```

1. **`tuple(cum_fee)`** — maximize cumulative fee collected at each date,
   earliest difference wins. This is the stated objective (Sec.6 of
   ASSIGNMENT.md): front-load our fee.
2. **`-k`** — among ties (most visibly when `program_fee_pct = 0`, so every
   candidate's `cum_fee` is all zeros), prefer fewer creditor payments:
   fewer bank fees, debt settled sooner.
3. **`tuple(-p for p in payments)`** — among remaining ties (same `k`, same
   fee timing, different staircase breakpoints), prefer the
   lexicographically smallest payment vector, i.e. keep early payments as
   low as possible. This never fights rung 1: lower early payments is
   exactly what creates more early slack for the fee in the first place.

`max(candidates, key=...)` over every `(k, vector)` pair picks the winner.
Search space is trivial: `k <= 12` in the provided cases, and the number of
staircase compositions of `k` into up to `max_segments` runs is at most a
few hundred — brute force needs no pruning.

### 2.5 Part 1 vs. Part 2, and how they share code

`evaluate_offer` calls `solver.solve(..., extra_credits=())`. If it returns a
candidate, `timeline.simulate()` re-derives the full ledger from scratch
(committed entries + this schedule's debits) and re-validates every hard
constraint — the solver *proposes*, the simulator *disposes*; no schedule is
ever returned without an independent re-check.

If `solve()` returns nothing, the offer is infeasible, and Part 2 runs two
binary searches — `find_lump_sum` and `find_monthly_increment` in
`solver.py` — each repeatedly calling `solve()` with a synthetic extra
credit injected (one date for the lump; every future draft date for the
increment). Both searches are valid because feasibility is monotone in
injected cash: more money never makes a schedule harder to find. Each search
has its own generous-but-finite upper bound derived from the worst deficit
seen anywhere in the timeline; if even that bound fails, the search reports
"not found" rather than a fabricated number.

One case is short-circuited before either search runs: if
`first_payment_date` falls after the horizon, there are *zero* cadence
dates, and no amount of money changes that (cadence dates are a pure
function of calendar dates, not cash). This is detected up front via an
empty `Timeline.cadence` and reported as infeasible with
`within_guardrail: false` on both `additional_funds` options.

### 2.6 Guardrails

Applied once, after both minima are found:

```
reject lump L      if L > round_half_up(0.65 * offer_total)
reject increment X if X > max(10000, round_half_up(0.40 * draft_amount_cents))
```

A rejected result still reports the actual minimum found (not a placeholder)
alongside `within_guardrail: false` and a human-readable reason — see §3 for
why.

---

## 3. Changes implemented, and the alternatives considered

Everything below is a change made against the provided scaffolding. Anything
not listed (the `Client`/`Offer`/`CreditorRules` dataclass shapes, the date
helpers in `models.py`, the `Result`/`ScheduleRow`/`FundsOption` output
shapes in `engine.py`, `run.py`, `conftest.py`) was left as given.

### 3.1 `evaluate_offer` — from `NotImplementedError` to a working engine

The entire implementation described in §2 above: `money.py`, `timeline.py`,
`shapes.py`, `solver.py` are new; `engine.py`'s `evaluate_offer` (previously
a stub) now orchestrates them. This is the core deliverable, not a "change"
against prior behavior — there wasn't any.

### 3.2 Two fixes to the provided `models.py`

**Rounding.** `offer_total_cents()` and `program_fee_cents()` used Python's
built-in `round()`, which is round-half-to-even (banker's rounding).
ASSIGNMENT.md §3 explicitly says: *"Implement this explicitly — do not rely
on your language's default rounding, which may round half-to-even."* Fixed
by routing both through `money.round_half_up()` (Decimal-based, half rounds
away from zero).

- *Alternative considered:* leave `models.py` untouched and only use correct
  rounding inside `engine.py`/`solver.py`. Rejected — it would leave a
  function in the tree that's directly named `offer_total_cents` and is
  wrong per the spec's own stated rule; if any hidden test calls it
  directly, it fails for a reason the spec explicitly warns against.
- *Behavior impact on the provided cases:* none. All four cases' percentages
  multiply out to whole cents already, so this only matters for inputs the
  four cases don't exercise.

**Field rename.** ASSIGNMENT.md §3 states the offer's balance field was
renamed from `current_balance_cents` to `creditor_balance_cents` (the old
name was ambiguous with the client's own `current_balance_cents`). But the
four provided `offer.json` files all still use the *old* name. Fixed
`load_offer` to accept either (`creditor_balance_cents` preferred, falling
back to `current_balance_cents`), renamed the dataclass field to
`creditor_balance_cents`, and kept a read-only `current_balance_cents`
property alias on `Offer` for any code still written against the old name.

- *Alternative considered:* trust the case files over the prose and leave
  the field named `current_balance_cents` throughout. Rejected — the spec
  prose is unambiguous about the rename and explains *why* (the footgun of
  two same-named-but-different-meaning fields), so the case files look like
  they simply predate the rename rather than contradict it. Accepting both
  names costs nothing and is robust either way.
- *Behavior impact on the provided cases:* none — same values, same field
  read, just via a fallback path.

### 3.3 Design decisions made explicit (not defaults that fell out of code)

These were discussed and locked in before implementation, and are the answer
to "why does the shape look like this":

- **Objective ranking** — fee-earliness, then fewest payments, then
  lexicographically smallest vector (§2.4). *Alternative rejected:* breaking
  fee-timing ties toward *more* payments (smaller individual installments).
  Rejected because it works against the plain reading of "collect our fee
  early" as a proxy for "minimize cost and risk to us" — more payments means
  more bank fees and a longer-running commitment for no offsetting benefit
  once the fee timing is already tied.
- **Staircase remainder** — a remainder that doesn't divide evenly across a
  segment's payments is spread ±1 cent across that segment's trailing
  payments, and does **not** count as a new distinct level under
  `max_segments`. *Alternative rejected:* treating the remainder-adjusted
  payment as a genuine extra segment. Rejected because a single stray cent
  would then either consume a scarce `max_segments` slot or make an
  otherwise-clean schedule infeasible, which is a disproportionate
  consequence for a rounding artifact.
- **Balloon + token-pay/tier interaction** — a balloon's early leg
  (positions `1..k-1`) uses the exact same positional floor function as a
  staircase: base minimum, `+1` cent once `max_token_pays` is exhausted,
  stepped up by any tier — so the "small" early payments are not perfectly
  flat once those thresholds are crossed. *Alternative rejected:* capping
  `k` at `max_token_pays + 1` so the early leg stays flat by construction.
  Rejected because it silently discards `k` values without checking whether
  they're feasible or better for the fee objective — optimizing for a
  visual property (flatness) over the actual stated objective.
- **`even_pays` and `is_ballooning_allowed` both set** — `even_pays` wins,
  per ASSIGNMENT.md §5.7 ("Ballooning is irrelevant in this case").

### 3.4 Decisions made without discussion (documented assumptions)

The spec left these unspecified; each was resolved with the simplest
consistent reading rather than raised as a question:

- **Lump-sum date.** Any date on or before the first cadence date is equally
  useful (nothing is scheduled earlier than that anyway), so the earliest
  legal date is reported: `as_of_date + 1 day`. Entries on or before
  `as_of_date` are already baked into `current_balance_cents` per §3 of the
  spec, so this is the first date a new credit can actually land.
- **Which cadence dates appear in the output schedule.** Only dates carrying
  a payment and/or a fee (§7: "for each *used* cadence date"). A cadence
  date with zero activity is omitted rather than emitted as an all-zero row.
- **`k = 1` under a balloon flag.** Still reported as `pay_shape_used:
  "balloon"` — the label follows the creditor's flag, not whether the
  resulting single-payment vector visually resembles a balloon.
- **Floor violations, including on the very last payment.** Hard failures,
  no exemptions. If `offer_total < min_payment_cents`, no `k` produces a
  valid vector and the offer is infeasible outright.
- **Guardrail-rejected results still report the computed number**, with
  `within_guardrail: false` and a reason, rather than nulling the amount
  out. *Alternative considered:* omit the amount entirely when rejected.
  Rejected as less useful to a reader trying to understand *how far* the
  offer is from being fundable — the spec doesn't prescribe either way, so
  the more informative option was chosen.
- **`first_payment_date` past the horizon is unfixable by money** and is
  short-circuited before either Part 2 search runs (see §2.5), rather than
  letting an unbounded binary search discover the same conclusion the slow
  way.

### 3.5 Testing strategy

`tests/test_engine.py` (24 tests, on top of the 10 given/required tests)
follows one rule: prefer a test that would catch a *specific, plausible*
implementation bug over a test that merely restates the code. Notably:

- `test_balloon_obeys_token_and_tier_floor_creep` pins the exact worked
  example from §3.3's balloon decision, so a future change to `floor_at` or
  `balloon_vector` that silently reintroduces a flat-early-leg assumption
  fails loudly.
- `test_independent_replay_never_goes_negative` rebuilds the ledger from the
  *raw case JSON plus the reported schedule*, without importing
  `feasibility.timeline` at all — a genuinely independent check, not a
  second call into the same code path being tested.
- `test_max_segments_one_forces_a_single_level` and
  `test_staircase_remainder_stays_within_its_segment` were both verified
  against hand-computed `divmod` arithmetic before being written down (an
  earlier draft of the first had the wrong expected vector — caught by
  actually running it rather than trusting the arithmetic by eye).
- The case-4 solver's choice of `k=10` over the also-fee-optimal `k=11`/`12`
  was independently verified during development by dumping every candidate's
  `cum_fee` vector and confirming the three-way tie resolves correctly to
  fewest payments (all three reach `cumFee = 30000` by the same date); the
  underlying claim is exercised by `test_case4_token_pays_then_tier_floor`.
