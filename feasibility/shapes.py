"""Payment-vector generators for the three shapes: even, balloon, staircase.

All positions below are 1-based (payment 1 is the first creditor payment, at
first_payment_date). The token-pay cap collapses to a clean positional rule:
payments are non-decreasing, so the ones sitting exactly at the base minimum
are necessarily a prefix -- position i may sit at the base minimum only when
i <= max_token_pays.
"""

from __future__ import annotations

from feasibility.models import CreditorRules


def floor_at(i: int, rules: CreditorRules) -> int:
    f = rules.min_payment_cents + (1 if i > rules.max_token_pays else 0)
    for frm, cents in rules.min_payment_tiers:
        if i >= frm:
            f = max(f, cents)
    return f


def even_vector(k: int, total: int, rules: CreditorRules) -> list[int] | None:
    """All payments equal, remainder cents on the latest payments (Sec.5.7)."""
    if k <= 0 or total < 0:
        return None
    q, r = divmod(total, k)
    payments = [q] * (k - r) + [q + 1] * r
    for i, p in enumerate(payments, start=1):
        if p < floor_at(i, rules):
            return None
    return payments


def balloon_vector(k: int, total: int, rules: CreditorRules) -> list[int] | None:
    """Positions 1..k-1 sit at their positional floor; the last absorbs the rest."""
    if k <= 0 or total < 0:
        return None
    if k == 1:
        return [total] if total >= floor_at(1, rules) else None
    early = [floor_at(i, rules) for i in range(1, k)]
    last = total - sum(early)
    if last < floor_at(k, rules) or last < early[-1]:
        return None
    return early + [last]


def _compositions(k: int, s: int):
    """All ordered ways to write k as a sum of s positive integers (run lengths)."""
    if s == 1:
        yield (k,)
        return
    for first in range(1, k - s + 2):
        for rest in _compositions(k - first, s - 1):
            yield (first,) + rest


def _try_staircase(run_lengths: tuple[int, ...], total: int, rules: CreditorRules) -> list[int] | None:
    bases: list[int] = []
    prev = 0
    pos = 1
    for length in run_lengths[:-1]:
        positions = range(pos, pos + length)
        b = max(floor_at(p, rules) for p in positions)
        b = max(b, prev)
        bases.append(b)
        prev = b
        pos += length

    last_length = run_lengths[-1]
    last_positions = range(pos, pos + last_length)
    used = sum(b * l for b, l in zip(bases, run_lengths[:-1]))
    remaining = total - used
    if remaining < 0:
        return None

    q, r = divmod(remaining, last_length)
    last_floor = max(floor_at(p, rules) for p in last_positions)
    if q < last_floor or q < prev:
        return None

    payments: list[int] = []
    for b, length in zip(bases, run_lengths[:-1]):
        payments.extend([b] * length)
    payments.extend([q] * (last_length - r) + [q + 1] * r)
    return payments


def staircase_vectors(k: int, total: int, rules: CreditorRules) -> list[list[int]]:
    """All valid staircases for this k, using at most max_segments distinct
    levels (a ±1-cent remainder inside the final segment does not count as an
    extra level -- see README)."""
    if k <= 0 or total < 0:
        return []
    results = []
    max_s = min(rules.max_segments, k)
    for s in range(1, max_s + 1):
        for run_lengths in _compositions(k, s):
            v = _try_staircase(run_lengths, total, rules)
            if v is not None:
                results.append(v)
    return results
