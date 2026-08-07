# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## Layout

```
hiring_takehome/
├── ASSIGNMENT.md            # full specification — read this
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date/EOM helpers (provided)
│   └── engine.py            # >>> implement evaluate_offer here <<< (+ Result shape)
├── cases/                   # four example cases (client.json / offer.json / creditor_rules.json)
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests (pass out of the box)
│   └── test_cases.py        # example expectations — make these pass, then add your own
├── run.py                   # python run.py cases/<case>
└── requirements.txt
```

## Run

```bash
# evaluate a single case (prints the Result as JSON)
python run.py cases/case1_feasible_even

# tests
pytest -q
```

Out of the box, `tests/test_smoke.py` passes and `tests/test_cases.py` fails —
the latter is your target. Go beyond those four cases with your own tests.

## What to submit

Your implementation, your tests, and a short README section describing:
- your approach and the alternatives you considered,
- **your interpretation of the payment shapes** (even / staircase / balloon — we
  left these loosely defined on purpose),
- assumptions you made, and known edge cases / limitations.

Budget ~5–6 hours. Prefer a correct, well-tested core over breadth. When in
doubt, write down your assumption and keep going.

---

## Implementation notes

### Approach

The engine is built around one derivation, not a shape-by-shape special case.

For any candidate creditor-payment vector, define `slack_i = capacity_i -
cum_payments_i - cum_bank_i` at each cadence date `i` — the room left for the
program fee once that date's committed payments and bank fees are accounted
for. `capacity_i` is the tightest the SDA balance gets, from committed ledger
entries alone, over the window between date `i` and the next cadence date
(this is what makes the date-by-date feasibility check exact without walking
every calendar day).

The obvious greedy — "collect as much fee as the balance allows today" — is
wrong: fee already collected can't be un-collected, so an aggressive early
grab can strand a later creditor payment. Because cumulative fee collected is
non-decreasing, the correct bound at date `i` is the **suffix minimum** of
slack from `i` to the end, not `slack_i` alone:

```
cumFee_i = min(program_fee_total, min(slack_j for j >= i))
```

This is simultaneously the earliest-possible and always-feasible placement,
and it makes the fee fully collectible at all iff the slack at the very last
cadence date covers it (`slack_last >= program_fee_total`) — the fee doesn't
need to be spread out; in the worst case it can all land on the last date.

Given that, the solver brute-forces every payment count `k` from 1 to
`min(max_payments, max_terms, m)` (`m` = number of cadence dates on/before the
horizon), generates the valid payment vector(s) for that `k` under the active
creditor flags, computes the fee placement above, and ranks candidates (see
Objective below). `k` and the segment/run counts involved are always small
(`k <= 12` in the provided cases, `sum(C(k-1, s-1))` for `s` up to
`max_segments` is at most a few hundred), so brute force is fast and needs no
cleverness. A from-scratch independent simulator (`feasibility/timeline.py::
simulate`) re-derives the full ledger and re-checks every hard constraint
before a schedule is ever returned — the solver proposes, the simulator
disposes.

**Alternative considered:** a greedy "load the fee onto the very first date
that has any spare room" placement. Rejected because it isn't safely
front-loaded — it can commit fee dollars that a later, tighter window
actually needed, turning a feasible offer into a false negative. The
suffix-minimum formulation is the earliest placement that is *provably* still
feasible.

### Payment-shape / ballooning interpretation

These were open-ended by design (Sec.6 of ASSIGNMENT.md); the decisions below
were made deliberately, not fallen into.

**Objective ranking**, applied as a single lexicographic key over all
candidates:

1. Earlier cumulative program-fee collection
2. Fewer creditor payments
3. Deterministic ordering for completely identical candidates (concretely:
   the lexicographically smallest payment vector — compare payment 1, then
   payment 2, and so on)

> When program fee is zero, the fee-front-loading objective produces a
> complete tie. We break this tie by selecting the feasible schedule with the
> fewest creditor payments. This is an implementation assumption because the
> assignment does not prescribe a tie-breaker.

**Staircase remainder handling:**

> Payment levels are represented by a base amount per segment. When the exact
> offer total cannot be represented using equal payments within each segment,
> residual cents are distributed among payments within the existing segment
> rather than creating additional segments. These ±1-cent variations do not
> count as additional payment levels for `max_segments`.

Concretely: for a chosen split of `k` payments into at most `max_segments`
consecutive runs, every run except the last is priced at a single flat base
(the maximum floor across its positions, raised if needed to stay
non-decreasing from the previous run). The final run absorbs whatever total
remains, split as equally as possible (`divmod`), with any leftover cents
placed on its trailing payments — mirroring the same "remainder on the latest
payments" rule the spec already uses for `even_pays` (Sec.5.7). See
`tests/test_engine.py::test_staircase_remainder_stays_within_its_segment`.

**Balloon + token-pay/tier interaction:** a balloon uses the *same* positional
floor function as the staircase — payments `1..k-1` sit exactly at their
positional floor (base minimum; `+1` cent once `max_token_pays` is exhausted;
stepped up by any applicable tier), and the final payment absorbs the
remainder. `max_segments` is ignored while ballooning, per the spec. This
means the "minimum-ish" early leg of a balloon is not perfectly flat once the
token-pay allowance runs out or a tier boundary is crossed mid-sequence — it
creeps upward exactly like a staircase would. The alternative (capping `k` at
`max_token_pays + 1` so the early leg stays flat) was rejected because it
discards `k` values outright without checking whether they're feasible or
better for the fee objective. See
`tests/test_engine.py::test_balloon_obeys_token_and_tier_floor_creep` for the
worked example.

**`even_pays` vs `is_ballooning_allowed` both set:** `even_pays` wins (Sec.5.7
says ballooning is irrelevant in that case).

### Assumptions

- **Lump-sum date:** any date on or before the first cadence date is equally
  useful (nothing can be scheduled before it), so we report the earliest
  legal one: `as_of_date + 1 day` (entries on or before `as_of_date` are
  already baked into `current_balance_cents`).
- **Schedule rows:** only *used* cadence dates are emitted (payment > 0 or
  fee > 0), per Sec.7 ("for each used cadence date"). A cadence date with no
  activity is silently omitted rather than emitted as a zero row.
- **`k = 1` under the balloon flag** is still labelled `"balloon"` — the
  label follows the creditor flag, not the vector's visual shape.
- **Floor violations are hard**, including for the last payment: if
  `offer_total < min_payment_cents`, no `k` is valid and the offer is
  infeasible; the final payment gets no exemption from its own floor.
- **Two scaffolding defects, fixed:** `feasibility/models.py` (as provided)
  used Python's built-in `round()` for `offer_total_cents` /
  `program_fee_cents`, which is round-half-to-even; ASSIGNMENT.md Sec.3
  explicitly forbids relying on default rounding. Both now route through
  `feasibility/money.py::round_half_up` (Decimal-based, round-half-up). Also,
  `Offer` is now built from `creditor_balance_cents` (per Sec.3's note about
  the field rename) with a fallback to the old `current_balance_cents` name,
  which is what the four provided case files still use — a read-only
  `current_balance_cents` property alias is kept on `Offer` for any code
  written against the old name. Neither defect changes behavior on any of
  the four provided cases (their percentages all multiply out to whole
  cents already), so this is purely a hardening for inputs the provided
  cases don't exercise.

### Known edge cases / limitations

- **`first_payment_date` past the horizon** (`m = 0`): no cadence date
  exists at all, so no amount of extra money can help — this is detected
  up front and reported as infeasible with `within_guardrail: false` on both
  `additional_funds` options, rather than run through the (otherwise
  unbounded) binary searches.
- **Part 2 minima are computed independently** by binary-searching `solve()`
  with a synthetic extra credit injected (a single lump on one date, or the
  same increment replicated across every future draft date). Both searches
  are correct because "more money never hurts" — feasibility is monotone in
  the injected amount — but each is its own optimization; the lump and the
  increment can therefore imply different total costs for the same case (an
  increment near the horizon can add cash that arrives too late to matter,
  as in `case2_infeasible_minima`, where only 4 of the 5 future drafts land
  before the horizon).
- **Guardrail rejection still reports a number.** When the minimum required
  lump/increment exceeds its guardrail cap, we still report the actual
  minimum found (with `within_guardrail: false` and a reason) rather than
  omitting it — this seemed more useful than reporting nothing, though the
  spec doesn't say either way.
- **Same-day ordering** ("apply all credits before all debits") is handled by
  netting all of a date's credits and debits into one end-of-day balance
  change; since we only ever check balance once per date (end of day), this
  net is equivalent to any explicit intra-day ordering — there's no
  observable difference between "credits then debits" and any other order
  when nothing is checked in between.
- **Ledger entries or extra credits dated beyond the horizon** are ignored by
  the capacity/timeline builder, matching the spec's framing that nothing
  past the horizon is part of the modeled window.
