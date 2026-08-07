"""Candidate implementation goes here.

Implement ``evaluate_offer`` so that it satisfies the rules in ASSIGNMENT.md and
the example expectations in tests/test_cases.py. The dataclasses below define the
required OUTPUT shape (see ASSIGNMENT.md "Output"). You may add helpers, modules,
or rewrite internals freely, but keep ``evaluate_offer``'s signature and the
serialized shape of ``Result`` (so the runner and tests work).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal

from feasibility.models import Client, CreditorRules, Offer
from feasibility.money import pct_of_cents, round_half_up
from feasibility.solver import Candidate, find_lump_sum, find_monthly_increment, solve
from feasibility.timeline import Timeline, build_timeline, simulate


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    # lump-sum only:
    date: date | None = None
    # monthly-increment only:
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    # One of "even", "staircase", or "balloon" — the shape your solution produced
    # (driven by the creditor flags). None when infeasible.
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


def _offer_total(offer: Offer) -> int:
    return pct_of_cents(offer.settlement_pct, offer.creditor_balance_cents)


def _fee_total(offer: Offer, rules: CreditorRules) -> int:
    return pct_of_cents(rules.program_fee_pct, offer.original_balance_cents)


def _build_schedule_rows(client: Client, rules: CreditorRules, tl: Timeline, candidate: Candidate) -> list[ScheduleRow]:
    m = len(tl.cadence)
    payments_full = candidate.payments + [0] * (m - candidate.k)
    fees_full: list[int] = []
    prev = 0
    for cf in candidate.cum_fee:
        fees_full.append(cf - prev)
        prev = cf

    sim_rows = simulate(client, rules, tl.cadence, payments_full, fees_full, extra_credits=())
    return [
        ScheduleRow(
            date=r.date,
            creditor_payment_cents=r.creditor_payment_cents,
            program_fee_cents=r.program_fee_cents,
            bank_fee_cents=r.bank_fee_cents,
            balance_cents=r.balance_cents,
        )
        for r in sim_rows
    ]


def _unfixable_result(client: Client) -> Result:
    lump_date = client.as_of_date + timedelta(days=1)
    future_drafts = sum(1 for e in client.ledger if e.type == "credit" and e.date > client.as_of_date)
    reason = (
        "first_payment_date falls after last_draft_date (the horizon); no schedule "
        "is possible regardless of additional funds"
    )
    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=FundsOption(amount_cents=0, within_guardrail=False, reason=reason, date=lump_date),
            monthly_increment=FundsOption(
                amount_cents=0, within_guardrail=False, reason=reason, num_drafts=future_drafts
            ),
        ),
    )


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the full specification.

    Return a Result with feasible=True and a schedule when the offer fits, or
    feasible=False with additional_funds (minimum lump sum AND minimum monthly
    increment) when it does not.
    """
    total = _offer_total(offer)
    fee_total = _fee_total(offer, rules)

    tl0 = build_timeline(client, offer, rules, ())
    if not tl0.cadence:
        return _unfixable_result(client)

    candidate = solve(client, offer, rules, total, fee_total, extra_credits=())
    if candidate is not None:
        rows = _build_schedule_rows(client, rules, tl0, candidate)
        return Result(feasible=True, pay_shape_used=candidate.shape, schedule=rows, additional_funds=None)

    lump = find_lump_sum(client, offer, rules, total, fee_total)
    if lump is None:
        lump_opt = FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason="no lump sum within the search bound makes the offer feasible",
            date=client.as_of_date + timedelta(days=1),
        )
    else:
        amount, lump_date = lump
        cap = round_half_up(Decimal("0.65") * Decimal(total))
        ok = amount <= cap
        lump_opt = FundsOption(
            amount_cents=amount,
            within_guardrail=ok,
            reason="" if ok else f"lump sum {amount} exceeds guardrail cap {cap} (65% of offer total)",
            date=lump_date,
        )

    incr = find_monthly_increment(client, offer, rules, total, fee_total)
    if incr is None:
        incr_opt = FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason="no monthly increment within the search bound makes the offer feasible",
            num_drafts=0,
        )
    else:
        amount, num_drafts = incr
        cap = max(10000, round_half_up(Decimal("0.40") * Decimal(client.draft_amount_cents)))
        ok = amount <= cap
        incr_opt = FundsOption(
            amount_cents=amount,
            within_guardrail=ok,
            reason="" if ok else f"monthly increment {amount} exceeds guardrail cap {cap} (max of $100 or 40% of draft amount)",
            num_drafts=num_drafts,
        )

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(lump_sum=lump_opt, monthly_increment=incr_opt),
    )
