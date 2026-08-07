"""Ledger simulation: base-balance timeline, per-cadence capacity, and the
independent schedule simulator/verifier.

The core idea: on any date, credits and debits net to a single end-of-day
balance change regardless of application order, so "apply all credits before
all debits" on a date is captured for free by summing that date's net change
-- there is no intra-day checkpoint to get wrong. We only ever check balance
once per date, at end of day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from feasibility.models import Client, CreditorRules, Offer, default_first_payment_date, monthly_payment_dates


@dataclass
class Timeline:
    cadence: list[date]       # D_1..D_m, all <= horizon
    capacity: list[int]       # A_1..A_m, aligned with cadence
    pre_first_min: int        # min balance before D_1 (schedule-free)
    horizon: date


@dataclass
class SimRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


def _cadence_dates(start: date, horizon: date) -> list[date]:
    if start > horizon:
        return []
    months = (horizon.year - start.year) * 12 + (horizon.month - start.month) + 2
    dates = monthly_payment_dates(start, max(months, 1))
    return [d for d in dates if d <= horizon]


def _net_events(client: Client, horizon: date, extra_credits) -> dict[date, int]:
    events: dict[date, int] = {}
    for e in client.ledger:
        if client.as_of_date < e.date <= horizon:
            delta = e.amount_cents if e.type == "credit" else -e.amount_cents
            events[e.date] = events.get(e.date, 0) + delta
    for d, amt in extra_credits:
        if d <= horizon:
            events[d] = events.get(d, 0) + amt
    return events


def build_timeline(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> Timeline:
    horizon = client.last_draft_date
    start = offer.first_payment_date or default_first_payment_date(client)
    cadence = _cadence_dates(start, horizon)

    events = _net_events(client, horizon, extra_credits)
    for d in cadence:
        events.setdefault(d, 0)

    dates_sorted = sorted(events)
    balance = client.current_balance_cents
    running: dict[date, int] = {}
    for d in dates_sorted:
        balance += events[d]
        running[d] = balance

    if not cadence:
        pre_first_min = min([client.current_balance_cents, *running.values()])
        return Timeline(cadence=[], capacity=[], pre_first_min=pre_first_min, horizon=horizon)

    pre_dates = [d for d in dates_sorted if d < cadence[0]]
    pre_first_min = min([client.current_balance_cents] + [running[d] for d in pre_dates])

    capacity: list[int] = []
    for i, d in enumerate(cadence):
        upper_exclusive = cadence[i + 1] if i + 1 < len(cadence) else horizon + timedelta(days=1)
        window_dates = [dd for dd in dates_sorted if d <= dd < upper_exclusive]
        capacity.append(min(running[dd] for dd in window_dates))

    return Timeline(cadence=cadence, capacity=capacity, pre_first_min=pre_first_min, horizon=horizon)


def simulate(
    client: Client,
    rules: CreditorRules,
    cadence: list[date],
    payments: list[int],
    fees: list[int],
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> list[SimRow]:
    """Independent verifier + row builder.

    Re-derives the full ledger from scratch (committed entries + extra credits +
    this schedule's payments/fees/bank fees), walks it date by date, and asserts
    every hard constraint from ASSIGNMENT.md Sec.5. Returns one row per cadence
    date that carries a payment and/or a fee.
    """
    horizon = client.last_draft_date
    assert len(payments) == len(cadence) == len(fees)

    events = _net_events(client, horizon, extra_credits)
    bank_fee_at: dict[date, int] = {}
    for d, p, f in zip(cadence, payments, fees):
        assert d <= horizon, f"activity scheduled past horizon on {d}"
        bank = rules.bank_fee_cents if p > 0 else 0
        bank_fee_at[d] = bank
        debit = p + f + bank
        events[d] = events.get(d, 0) - debit

    positive = [p for p in payments if p > 0]
    assert positive == sorted(positive), "creditor payments are not non-decreasing"

    first_payment_index = next((i for i, p in enumerate(payments) if p > 0), None)
    if first_payment_index is not None:
        assert sum(fees[:first_payment_index]) == 0, "program fee collected before the first creditor payment"

    balance = client.current_balance_cents
    rows: list[SimRow] = []
    pos_in_cadence = {d: i for i, d in enumerate(cadence)}
    for d in sorted(events):
        balance += events[d]
        assert balance >= 0, f"balance went negative on {d}"
        if d in pos_in_cadence:
            i = pos_in_cadence[d]
            p, f = payments[i], fees[i]
            if p > 0 or f > 0:
                rows.append(
                    SimRow(
                        date=d,
                        creditor_payment_cents=p,
                        program_fee_cents=f,
                        bank_fee_cents=bank_fee_at[d],
                        balance_cents=balance,
                    )
                )

    return rows
