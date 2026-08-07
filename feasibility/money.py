"""Money helpers: integer cents, round-half-up.

Python's built-in ``round()`` is round-half-to-even. ASSIGNMENT.md requires
round-half-up (a ``.5`` always rounds away from zero) implemented explicitly.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def round_half_up(x: Decimal) -> int:
    return int(x.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def pct_of_cents(pct: float, cents: int) -> int:
    """``round_half_up(pct * cents)``, building the Decimal from ``str(pct)``
    so we don't inherit binary-float error before rounding."""
    return round_half_up(Decimal(str(pct)) * Decimal(cents))
