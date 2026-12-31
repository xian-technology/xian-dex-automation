from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest
from xian_runtime_types.decimal import CONTEXT

from xian_dex_automation.config import (
    PriceMoveTriggerConfig,
    RuleConfig,
    SwapExactInActionConfig,
)
from xian_dex_automation.dex import PairSnapshot
from xian_dex_automation.rules import RuleRuntimeState, evaluate_price_move


def make_rule(direction: str = "either") -> RuleConfig:
    return RuleConfig(
        id="r1",
        trigger=PriceMoveTriggerConfig(
            pair_id=1,
            direction=direction,
            threshold_bps=100,
            cooldown_seconds=300,
        ),
        action=SwapExactInActionConfig(
            src="currency",
            amount_in=Decimal("1"),
        ),
    )


def make_snapshot(reserve0: str, reserve1: str) -> PairSnapshot:
    return PairSnapshot(
        pair_id=1,
        token0="con_demo",
        token1="currency",
        reserve0=Decimal(reserve0),
        reserve1=Decimal(reserve1),
    )


def test_first_observation_initializes_baseline() -> None:
    decision = evaluate_price_move(
        rule=make_rule(),
        snapshot=make_snapshot("100", "100"),
        state=RuleRuntimeState(),
        now=datetime.now(UTC),
    )

    assert decision.should_execute is False
    assert decision.reason == "baseline_initialized"
    assert decision.next_baseline_price == Decimal("1")


def test_price_move_triggers_when_threshold_is_reached() -> None:
    decision = evaluate_price_move(
        rule=make_rule(),
        snapshot=make_snapshot("100", "102"),
        state=RuleRuntimeState(baseline_price=Decimal("1")),
        now=datetime.now(UTC),
    )

    assert decision.should_execute is True
    assert decision.change_bps == Decimal("200.00")


@pytest.mark.parametrize("direction", ["up", "either"])
def test_one_unit_short_of_threshold_does_not_trigger_at_low_display_precision(direction):
    with localcontext(prec=28):
        decision = evaluate_price_move(
            rule=make_rule(direction),
            snapshot=make_snapshot("100", "100." + "9" * 30),
            state=RuleRuntimeState(baseline_price=Decimal("1")),
            now=datetime.now(UTC),
        )
    assert not decision.should_execute
    assert 99 < decision.change_bps < 100


def test_invalid_baseline_is_replaced_only_after_a_positive_quote():
    rule = make_rule()
    state = RuleRuntimeState(baseline_price=Decimal("0"))
    now = datetime.now(UTC)
    invalid = evaluate_price_move(rule=rule, snapshot=make_snapshot("0", "1"), state=state, now=now)
    assert invalid.reason == "invalid_reserves"
    assert not invalid.should_execute
    assert invalid.next_baseline_price is None
    valid = evaluate_price_move(rule=rule, snapshot=make_snapshot("1", "2"), state=state, now=now)
    assert valid.reason == "invalid_baseline"
    assert valid.next_baseline_price == Decimal("2")


def test_direction_down_ignores_upward_moves() -> None:
    decision = evaluate_price_move(
        rule=make_rule(direction="down"),
        snapshot=make_snapshot("100", "102"),
        state=RuleRuntimeState(baseline_price=Decimal("1")),
        now=datetime.now(UTC),
    )

    assert decision.should_execute is False
    assert decision.reason == "threshold_not_reached"


@pytest.mark.parametrize(
    ("cooldown", "elapsed", "expected"),
    [(1, 999999, False), (1, 1000000, True), (0, -1, True)],
)
def test_exact_move_at_a_cooldown_boundary(cooldown, elapsed, expected):
    rule = make_rule()
    rule.trigger.cooldown_seconds = cooldown
    now = datetime.now(UTC)
    state = RuleRuntimeState(Decimal("1"), now - timedelta(microseconds=elapsed))
    decision = evaluate_price_move(
        rule=rule, snapshot=make_snapshot("100", "99"), state=state, now=now
    )
    assert decision.should_execute is expected


def test_cooldown_blocks_repeated_actions() -> None:
    now = datetime.now(UTC)
    decision = evaluate_price_move(
        rule=make_rule(),
        snapshot=make_snapshot("100", "102"),
        state=RuleRuntimeState(
            baseline_price=Decimal("1"),
            last_action_at=now - timedelta(seconds=10),
        ),
        now=now,
    )

    assert decision.should_execute is False
    assert decision.reason == "cooldown_active"


def test_move_larger_than_the_contract_price_range_can_trigger() -> None:
    with localcontext(CONTEXT):
        decision = evaluate_price_move(
            rule=make_rule(direction="up"),
            snapshot=make_snapshot("1e-30", "1e60"),
            state=RuleRuntimeState(baseline_price=Decimal("1e-90")),
            now=datetime.now(UTC),
        )
    assert decision.should_execute
    assert decision.change_bps > Decimal("1e183")


def test_cooldown_too_long_for_a_calendar_date_remains_active() -> None:
    rule = make_rule()
    rule.trigger.cooldown_seconds = 10**12
    now = datetime.now(UTC)
    decision = evaluate_price_move(
        rule=rule,
        snapshot=make_snapshot("100", "102"),
        state=RuleRuntimeState(baseline_price=Decimal("1"), last_action_at=now),
        now=now,
    )
    assert decision.reason == "cooldown_active"
