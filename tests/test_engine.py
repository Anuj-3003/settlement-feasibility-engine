"""Full coverage suite for evaluate_offer, beyond the minimum bar in
test_cases.py. See README.md for the design decisions these tests pin down.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

import pytest

from feasibility.engine import evaluate_offer
from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, load_case
from feasibility.money import round_half_up
from feasibility.shapes import balloon_vector, even_vector, floor_at, staircase_vectors
from feasibility.timeline import build_timeline, simulate

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _monthly_ledger(amount: int, day: int, first: date, last: date) -> list[LedgerEntry]:
    entries = []
    d = first
    while d <= last:
        entries.append(LedgerEntry(date=d, amount_cents=amount, type="credit"))
        y, m = d.year, d.month
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        d = date(y, m, min(day, monthrange(y, m)[1]))
    return entries


def _client(draft_amount, first, last, day=1, extra_ledger=(), current_balance=0, as_of=None):
    ledger = _monthly_ledger(draft_amount, day, first, last) + list(extra_ledger)
    if as_of is not None:
        as_of_date = as_of
    else:
        # one day before the first draft
        prev_month = first.month - 1 or 12
        prev_year = first.year - 1 if first.month == 1 else first.year
        as_of_date = date(prev_year, prev_month, monthrange(prev_year, prev_month)[1])
    return Client(
        draft_amount_cents=draft_amount,
        draft_day=day,
        first_draft_date=first,
        last_draft_date=last,
        as_of_date=as_of_date,
        current_balance_cents=current_balance,
        ledger=ledger,
    )


def _rules(
    min_payment=1000,
    max_token_pays=99,
    tiers=(),
    even_pays=False,
    is_ballooning_allowed=False,
    max_segments=4,
    bank_fee=0,
    program_fee_pct=0.0,
    max_payments=12,
    max_terms=12,
):
    return CreditorRules(
        max_terms=max_terms,
        max_payments=max_payments,
        min_payment_cents=min_payment,
        max_token_pays=max_token_pays,
        min_payment_tiers=list(tiers),
        even_pays=even_pays,
        is_ballooning_allowed=is_ballooning_allowed,
        max_segments=max_segments,
        bank_fee_cents=bank_fee,
        program_fee_pct=program_fee_pct,
    )


# ---------------------------------------------------------------------------
# Provided cases: shape, verdict, and hand-verified exact values
# ---------------------------------------------------------------------------


def test_case1_fee_fully_front_loaded_by_third_date():
    r = evaluate_offer(*load_case("cases/case1_feasible_even"))
    assert r.feasible and r.pay_shape_used == "even"
    assert sum(row.creditor_payment_cents for row in r.schedule) == 50000
    assert sum(row.program_fee_cents for row in r.schedule) == 30000
    assert sum(row.program_fee_cents for row in r.schedule[:3]) == 30000
    assert all(row.program_fee_cents == 0 for row in r.schedule[3:])


def test_case2_minima_match_hand_derivation():
    r = evaluate_offer(*load_case("cases/case2_infeasible_minima"))
    assert r.feasible is False
    af = r.additional_funds
    assert (af.lump_sum.amount_cents, af.lump_sum.date) == (10000, date(2026, 1, 1))
    assert (af.monthly_increment.amount_cents, af.monthly_increment.num_drafts) == (2500, 5)


def test_case3_balance_hits_exact_zero_and_balloons():
    r = evaluate_offer(*load_case("cases/case3_balloon"))
    assert r.feasible and r.pay_shape_used == "balloon"
    assert any(row.balance_cents == 0 for row in r.schedule)
    assert r.schedule == sorted(r.schedule, key=lambda row: row.date)
    assert r.schedule[-1].creditor_payment_cents == 20000


def test_case4_token_pays_then_tier_floor():
    r = evaluate_offer(*load_case("cases/case4_tiers"))
    assert r.feasible and r.pay_shape_used == "staircase"
    payments = [row.creditor_payment_cents for row in r.schedule]
    assert payments[:6] == [2500] * 6
    assert all(p >= 5000 for p in payments[6:])
    assert sum(payments) == 60000


@pytest.mark.parametrize("case", ["case1_feasible_even", "case3_balloon", "case4_tiers"])
def test_horizon_never_exceeded(case):
    client, offer, rules = load_case(f"cases/{case}")
    r = evaluate_offer(client, offer, rules)
    assert all(row.date <= client.last_draft_date for row in r.schedule)


@pytest.mark.parametrize("case", ["case1_feasible_even", "case3_balloon", "case4_tiers"])
def test_independent_replay_never_goes_negative(case):
    """Rebuild the ledger from the raw case files + the reported schedule,
    without calling feasibility.timeline, and replay it by hand."""
    client, offer, rules = load_case(f"cases/{case}")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible

    events: dict[date, int] = {}
    for e in client.ledger:
        if e.date > client.as_of_date:
            events[e.date] = events.get(e.date, 0) + (e.amount_cents if e.type == "credit" else -e.amount_cents)
    for row in r.schedule:
        debit = row.creditor_payment_cents + row.program_fee_cents + row.bank_fee_cents
        events[row.date] = events.get(row.date, 0) - debit

    reported = {row.date: row.balance_cents for row in r.schedule}
    balance = client.current_balance_cents
    for d in sorted(events):
        balance += events[d]
        assert balance >= 0
        if d in reported:
            assert balance == reported[d]


# ---------------------------------------------------------------------------
# floor_at: token-pay cap + tiers (incl. out-of-order / overlapping tiers)
# ---------------------------------------------------------------------------


def test_floor_at_token_pay_cap():
    rules = _rules(min_payment=2500, max_token_pays=4, tiers=[])
    assert floor_at(4, rules) == 2500
    assert floor_at(5, rules) == 2501


def test_floor_at_tiers_out_of_order_take_the_max():
    rules = _rules(min_payment=1000, max_token_pays=2, tiers=[(5, 3000), (3, 2000)])
    assert floor_at(2, rules) == 1000
    assert floor_at(3, rules) == 2000
    assert floor_at(4, rules) == 2000
    assert floor_at(5, rules) == 3000


# ---------------------------------------------------------------------------
# Shape generators
# ---------------------------------------------------------------------------


def test_even_vector_remainder_on_latest_payments():
    rules = _rules(min_payment=1, max_token_pays=99)
    v = even_vector(4, 10, rules)
    assert v == [2, 2, 3, 3]


def test_balloon_obeys_token_and_tier_floor_creep():
    # The Sec.6 worked decision: a balloon's early leg is not perfectly flat
    # once max_token_pays runs out and a tier kicks in.
    rules = _rules(min_payment=2500, max_token_pays=4, tiers=[(6, 5000)], is_ballooning_allowed=True)
    v = balloon_vector(7, 40000, rules)
    assert v == [2500, 2500, 2500, 2500, 2501, 5000, 22499]
    assert sum(v) == 40000


def test_max_segments_one_forces_a_single_level():
    rules = _rules(min_payment=1000, max_token_pays=99, tiers=[], max_segments=1)
    vectors = staircase_vectors(5, 10003, rules)
    assert len(vectors) == 1
    v = vectors[0]
    assert v == [2000, 2000, 2001, 2001, 2001]


def test_staircase_remainder_stays_within_its_segment():
    """A remainder inside the final run stays a +-1 cent variation, not a
    third distinct payment level (README: staircase remainder handling)."""
    rules = _rules(min_payment=1000, max_token_pays=6, tiers=[], max_segments=2)
    vectors = staircase_vectors(5, 8001, rules)
    assert [1000, 1000, 2000, 2000, 2001] in vectors


# ---------------------------------------------------------------------------
# Fee compliance: no fee before first payment; fee-only dates carry no bank fee
# ---------------------------------------------------------------------------


def test_fee_only_date_carries_no_bank_fee():
    client = _client(100000, date(2026, 1, 1), date(2026, 3, 1))
    rules = _rules(min_payment=1000, max_token_pays=5, tiers=[], bank_fee=500)
    cadence = [date(2026, 1, 31), date(2026, 2, 28)]
    payments = [5000, 0]
    fees = [1000, 2000]
    rows = simulate(client, rules, cadence, payments, fees)

    paid_row = next(row for row in rows if row.date == date(2026, 1, 31))
    fee_only_row = next(row for row in rows if row.date == date(2026, 2, 28))
    assert paid_row.bank_fee_cents == 500
    assert fee_only_row.creditor_payment_cents == 0
    assert fee_only_row.bank_fee_cents == 0
    assert fee_only_row.program_fee_cents == 2000


def test_engine_can_spill_fee_past_last_creditor_payment():
    client = _client(10000, date(2026, 1, 1), date(2026, 5, 1))
    offer = Offer(
        creditor="FeeOnlyCo",
        creditor_balance_cents=20000,
        original_balance_cents=100000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(min_payment=1000, max_token_pays=5, even_pays=True, max_payments=2, max_terms=2, program_fee_pct=0.2)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    fee_only_rows = [row for row in r.schedule if row.creditor_payment_cents == 0 and row.program_fee_cents > 0]
    assert fee_only_rows
    assert all(row.bank_fee_cents == 0 for row in fee_only_rows)
    last_payment_date = max(row.date for row in r.schedule if row.creditor_payment_cents > 0)
    assert all(row.date > last_payment_date for row in fee_only_rows)


def test_same_day_draft_funds_same_day_payment():
    """Credits-before-debits: a draft landing the same day as the first
    payment must be counted before the payment debit."""
    client = _client(20000, date(2026, 1, 1), date(2026, 3, 1))
    offer = Offer(
        creditor="SameDayCo",
        creditor_balance_cents=30000,
        original_balance_cents=30000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 1),
    )
    rules = _rules(min_payment=1000, max_token_pays=10, even_pays=True, max_payments=3, max_terms=3)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    assert r.schedule[0].date == date(2026, 1, 1)
    assert r.schedule[0].balance_cents >= 0


# ---------------------------------------------------------------------------
# Horizon: unfixable infeasibility
# ---------------------------------------------------------------------------


def test_first_payment_after_horizon_is_unfixable():
    client = _client(10000, date(2026, 1, 1), date(2026, 3, 1))
    offer = Offer(
        creditor="TooLateCo",
        creditor_balance_cents=10000,
        original_balance_cents=10000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 6, 1),  # past last_draft_date
    )
    rules = _rules(min_payment=100, max_token_pays=5)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is False
    assert r.additional_funds.lump_sum.within_guardrail is False
    assert "horizon" in r.additional_funds.lump_sum.reason
    assert r.additional_funds.monthly_increment.within_guardrail is False
    assert "horizon" in r.additional_funds.monthly_increment.reason


# ---------------------------------------------------------------------------
# Cadence: mid-month day-of-month clamping (engine level)
# ---------------------------------------------------------------------------


def test_cadence_preserves_day_and_clamps_short_months():
    client = _client(10000, date(2026, 1, 1), date(2026, 5, 1))
    offer = Offer(
        creditor="ClampCo",
        creditor_balance_cents=1000,
        original_balance_cents=1000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 30),
    )
    rules = _rules(min_payment=100, max_token_pays=5, max_payments=4, max_terms=4)
    tl = build_timeline(client, offer, rules, ())
    assert tl.cadence[:4] == [date(2026, 1, 30), date(2026, 2, 28), date(2026, 3, 30), date(2026, 4, 30)]


# ---------------------------------------------------------------------------
# Part 2 guardrails: rejection paths (the four provided cases only exercise
# acceptance)
# ---------------------------------------------------------------------------


def test_guardrails_reject_when_required_funds_are_too_large():
    client = Client(
        draft_amount_cents=100,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 100, "credit"),
            LedgerEntry(date(2026, 2, 1), 100, "credit"),
        ],
    )
    offer = Offer(
        creditor="TinyCo",
        creditor_balance_cents=100000,
        original_balance_cents=100000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(min_payment=100, max_token_pays=1, even_pays=True, max_payments=1, max_terms=1)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is False

    af = r.additional_funds
    assert af.lump_sum.amount_cents > round_half_up(Decimal("0.65") * Decimal(100000))
    assert af.lump_sum.within_guardrail is False
    assert af.lump_sum.reason

    assert af.monthly_increment.amount_cents > 10000
    assert af.monthly_increment.within_guardrail is False
    assert af.monthly_increment.reason


# ---------------------------------------------------------------------------
# round_half_up
# ---------------------------------------------------------------------------


def test_round_half_up_rounds_away_from_zero():
    assert round_half_up(Decimal("0.5")) == 1
    assert round_half_up(Decimal("1.5")) == 2
    assert round_half_up(Decimal("2.5")) == 3
    assert round_half_up(Decimal("-0.5")) == -1
    assert round_half_up(Decimal("-2.5")) == -3


def test_round_half_up_differs_from_bankers_rounding():
    # Python's built-in round() is round-half-to-even; ASSIGNMENT.md Sec.3
    # forbids relying on it. 2.5 is the case where they disagree.
    assert round(2.5) == 2
    assert round_half_up(Decimal("2.5")) == 3
