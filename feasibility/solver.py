"""Candidate search (Part 1) and minimum-funds binary search (Part 2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from feasibility.models import Client, CreditorRules, Offer
from feasibility.shapes import balloon_vector, even_vector, staircase_vectors
from feasibility.timeline import build_timeline


@dataclass
class Candidate:
    k: int
    payments: list[int]
    cum_fee: list[int]  # cumulative program fee collected by each cadence date, length m
    shape: str


def place_fee(capacity: list[int], cum_payments: list[int], cum_bank: list[int], fee_total: int) -> list[int] | None:
    """Earliest-possible, always-feasible cumulative-fee placement.

    cumFee must be non-decreasing and cumFee[i] <= slack[i] for every i (a
    later, larger cumFee[j] forces cumFee[i] <= slack[j] too, for every i<=j),
    so the maximal front-loaded value at i is bounded by the *suffix* minimum
    of slack, not just slack[i] alone.
    """
    m = len(capacity)
    slack = [capacity[i] - cum_payments[i] - cum_bank[i] for i in range(m)]
    if any(s < 0 for s in slack):
        return None
    if slack[-1] < fee_total:
        return None

    suffix_min = [0] * m
    running = slack[-1]
    for i in range(m - 1, -1, -1):
        running = min(running, slack[i])
        suffix_min[i] = running
    return [min(fee_total, sm) for sm in suffix_min]


def _cum_arrays(payments: list[int], k: int, m: int, bank_fee_cents: int) -> tuple[list[int], list[int]]:
    cum_payments = []
    cum_bank = []
    running_p = 0
    running_b = 0
    for i in range(m):
        if i < k:
            running_p += payments[i]
            if payments[i] > 0:
                running_b += bank_fee_cents
        cum_payments.append(running_p)
        cum_bank.append(running_b)
    return cum_payments, cum_bank


def solve(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    total: int,
    fee_total: int,
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> Candidate | None:
    tl = build_timeline(client, offer, rules, extra_credits)
    if not tl.cadence or tl.pre_first_min < 0:
        return None

    m = len(tl.cadence)
    k_max = min(rules.max_payments, rules.max_terms, m)
    shape_label = "even" if rules.even_pays else ("balloon" if rules.is_ballooning_allowed else "staircase")

    best: Candidate | None = None
    best_key = None

    for k in range(1, k_max + 1):
        if rules.even_pays:
            vectors = [even_vector(k, total, rules)]
        elif rules.is_ballooning_allowed:
            vectors = [balloon_vector(k, total, rules)]
        else:
            vectors = staircase_vectors(k, total, rules)

        for payments in vectors:
            if not payments:
                continue
            if sum(payments) != total:
                continue
            if any(payments[i] > payments[i + 1] for i in range(len(payments) - 1)):
                continue

            cum_payments, cum_bank = _cum_arrays(payments, k, m, rules.bank_fee_cents)
            cum_fee = place_fee(tl.capacity, cum_payments, cum_bank, fee_total)
            if cum_fee is None:
                continue

            key = (tuple(cum_fee), -k, tuple(-p for p in payments))
            if best_key is None or key > best_key:
                best_key = key
                best = Candidate(k=k, payments=payments, cum_fee=cum_fee, shape=shape_label)

    return best


def _search_upper_bound(client: Client, offer: Offer, rules: CreditorRules, total: int, fee_total: int) -> int | None:
    tl0 = build_timeline(client, offer, rules, ())
    if not tl0.cadence:
        return None
    m = len(tl0.cadence)
    deficits = [tl0.pre_first_min, *tl0.capacity]
    worst_deficit = max(0, -min(deficits))
    return total + fee_total + rules.bank_fee_cents * m + worst_deficit + 1


def find_lump_sum(
    client: Client, offer: Offer, rules: CreditorRules, total: int, fee_total: int
) -> tuple[int, date] | None:
    hi = _search_upper_bound(client, offer, rules, total, fee_total)
    if hi is None:
        return None
    lump_date = client.as_of_date + timedelta(days=1)

    if solve(client, offer, rules, total, fee_total, extra_credits=((lump_date, hi),)) is None:
        return None

    lo = 0
    while lo < hi:
        mid = (lo + hi) // 2
        if solve(client, offer, rules, total, fee_total, extra_credits=((lump_date, mid),)) is not None:
            hi = mid
        else:
            lo = mid + 1
    return lo, lump_date


def find_monthly_increment(
    client: Client, offer: Offer, rules: CreditorRules, total: int, fee_total: int
) -> tuple[int, int] | None:
    future_dates = sorted(e.date for e in client.ledger if e.type == "credit" and e.date > client.as_of_date)
    n = len(future_dates)
    if n == 0:
        return None

    hi = _search_upper_bound(client, offer, rules, total, fee_total)
    if hi is None:
        return None

    def feasible_at(x: int) -> bool:
        extra = tuple((d, x) for d in future_dates)
        return solve(client, offer, rules, total, fee_total, extra_credits=extra) is not None

    if not feasible_at(hi):
        return None

    lo = 0
    while lo < hi:
        mid = (lo + hi) // 2
        if feasible_at(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo, n
