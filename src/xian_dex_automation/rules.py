from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction

from xian_runtime_types.decimal import CONTEXT

from .config import RuleConfig
from .dex import PairSnapshot

BPS = 10_000


def display_decimal(ratio: Fraction) -> Decimal:
    # A price move can span twice the exponent range of an individual price.
    # Only the display and legacy storage use the rounded decimal.
    with localcontext(CONTEXT, Emax=2 * CONTEXT.Emax, Emin=2 * CONTEXT.Emin):
        return Decimal(ratio.numerator) / Decimal(ratio.denominator)


@dataclass(frozen=True)
class RuleRuntimeState:
    baseline_price: Fraction | Decimal | None = None
    last_action_at: datetime | None = None


@dataclass(frozen=True)
class RuleDecision:
    rule_id: str
    should_execute: bool
    reason: str
    current_price: Decimal | None
    change_bps: Decimal | None = None
    next_baseline_price: Fraction | None = None


def _threshold_reached(
    *,
    direction: str,
    change_bps: Fraction,
    threshold_bps: int,
) -> bool:
    if direction == "up":
        return change_bps >= threshold_bps
    if direction == "down":
        return change_bps <= -threshold_bps
    return abs(change_bps) >= threshold_bps


def evaluate_price_move(
    *,
    rule: RuleConfig,
    snapshot: PairSnapshot,
    state: RuleRuntimeState,
    now: datetime,
) -> RuleDecision:
    current_price = snapshot.price_token1_per_token0
    if current_price is None:
        return RuleDecision(
            rule_id=rule.id,
            should_execute=False,
            reason="invalid_reserves",
            current_price=None,
        )

    price = Fraction(snapshot.reserve1) / Fraction(snapshot.reserve0)
    if state.baseline_price is None or state.baseline_price <= 0:
        return RuleDecision(
            rule_id=rule.id,
            should_execute=False,
            reason="baseline_initialized" if state.baseline_price is None else "invalid_baseline",
            current_price=current_price,
            next_baseline_price=price,
        )

    move = (price / Fraction(state.baseline_price) - 1) * BPS
    change_bps = display_decimal(move)
    trigger = rule.trigger
    if not _threshold_reached(
        direction=trigger.direction,
        change_bps=move,
        threshold_bps=trigger.threshold_bps,
    ):
        return RuleDecision(
            rule_id=rule.id,
            should_execute=False,
            reason="threshold_not_reached",
            current_price=current_price,
            change_bps=change_bps,
        )

    if state.last_action_at is not None and trigger.cooldown_seconds > 0:
        elapsed_seconds = (now - state.last_action_at) // timedelta(seconds=1)
        if elapsed_seconds < trigger.cooldown_seconds:
            return RuleDecision(
                rule_id=rule.id,
                should_execute=False,
                reason="cooldown_active",
                current_price=current_price,
                change_bps=change_bps,
            )

    return RuleDecision(
        rule_id=rule.id,
        should_execute=True,
        reason="price_move_threshold_reached",
        current_price=current_price,
        change_bps=change_bps,
        next_baseline_price=price,
    )
