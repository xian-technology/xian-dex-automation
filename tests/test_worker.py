from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_execution_journal import prepared_swap
from test_submission_recovery import receipt
from xian_runtime_types.decimal import CONTEXT

from xian_dex_automation.config import (
    AutomationConfig,
    PriceMoveTriggerConfig,
    RuleConfig,
    SwapExactInActionConfig,
    WalletConfig,
)
from xian_dex_automation.dex import PairSnapshot
from xian_dex_automation.rules import RuleRuntimeState
from xian_dex_automation.storage import AutomationStore
from xian_dex_automation.worker import AutomationWorker


class FakeDex:
    def __init__(
        self,
        *,
        quote: Decimal = Decimal("10"),
        quote_error: Exception | None = None,
        swap_error: Exception | None = None,
    ) -> None:
        self.quote = quote
        self.quote_error = quote_error
        self.swap_error = swap_error
        self.quote_calls: list[dict] = []
        self.swap_calls: list[dict] = []

    async def quote_exact_in(self, snapshot, *, src, amount_in):
        self.quote_calls.append(
            {
                "snapshot": snapshot,
                "src": src,
                "amount_in": amount_in,
            }
        )
        if self.quote_error is not None:
            raise self.quote_error
        return self.quote

    async def prepare_swap(self, snapshot, action, *, amount_out_min):
        self.swap_calls.append(
            {
                "snapshot": snapshot,
                "action": action,
                "amount_out_min": amount_out_min,
            }
        )
        if self.swap_error is not None:
            raise self.swap_error
        return prepared_swap()

    async def get_pair_snapshot(self, pair_id):
        return make_snapshot()


def make_rule() -> RuleConfig:
    return RuleConfig(
        id="r1",
        trigger=PriceMoveTriggerConfig(
            pair_id=1,
            direction="either",
            threshold_bps=100,
            cooldown_seconds=300,
        ),
        action=SwapExactInActionConfig(
            src="currency",
            amount_in=Decimal("5"),
            max_slippage_bps=100,
        ),
    )


def make_snapshot() -> PairSnapshot:
    return PairSnapshot(
        pair_id=1,
        token0="con_token",
        token1="currency",
        reserve0=Decimal("100"),
        reserve1=Decimal("102"),
    )


def make_worker(tmp_path, *, execute: bool) -> tuple[AutomationWorker, AutomationStore, RuleConfig]:
    rule = make_rule()
    config = AutomationConfig(
        wallet=WalletConfig(execute=execute),
        database_path=tmp_path / "automation.sqlite3",
        rules=[rule],
    )
    store = AutomationStore(config.database_path)
    store.save_rule_state("r1", RuleRuntimeState(baseline_price=Decimal("1")))
    return AutomationWorker(config, store), store, rule


def test_worker_records_dry_run_and_updates_cooldown_state(tmp_path) -> None:
    worker, store, rule = make_worker(tmp_path, execute=False)
    dex = FakeDex()

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["status"] == "dry_run"
    assert result["reason"] == "price_move_threshold_reached"
    assert dex.quote_calls[0]["amount_in"] == Decimal("5")
    assert dex.swap_calls == []
    state = store.get_rule_state("r1")
    assert state.baseline_price == Decimal("1.02")
    assert state.last_action_at is not None
    runs = store.list_runs()
    assert runs[0]["status"] == "dry_run"
    assert runs[0]["tx_hash"] is None
    assert runs[0]["details"]["amount_out_min"] == "9.9"


@pytest.mark.parametrize(
    ("direction", "reserve", "bps"), [("up", "101", 100), ("down", "99", -100)]
)
def test_exact_threshold_at_a_repeating_price_survives_restart(tmp_path, direction, reserve, bps):
    worker, store, rule = make_worker(tmp_path, execute=False)
    rule.trigger.direction = direction
    store.save_rule_state(rule.id, RuleRuntimeState())
    dex = FakeDex()
    initial = replace(make_snapshot(), reserve0=Decimal(300), reserve1=Decimal(100))
    dex.get_pair_snapshot = AsyncMock(
        side_effect=[initial, replace(initial, reserve1=Decimal(reserve))]
    )
    with localcontext(CONTEXT):
        assert asyncio.run(worker.evaluate_pair(dex, 1))[0]["reason"] == "baseline_initialized"
        restarted = AutomationWorker(worker.config, AutomationStore(store.path))
        result = asyncio.run(restarted.evaluate_pair(dex, 1))[0]
    assert result["status"] == "dry_run"
    assert Decimal(result["details"]["change_bps"]) == bps


def test_worker_submits_swap_when_execution_is_enabled(tmp_path, network) -> None:
    worker, store, rule = make_worker(tmp_path, execute=True)
    dex = FakeDex()

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["status"] == "submitted"
    assert result["tx_hash"] == prepared_swap().transaction.tx_hash
    assert dex.swap_calls[0]["amount_out_min"] == Decimal("9.900")
    runs = store.list_runs()
    assert runs[0]["status"] == "submitted"
    assert runs[0]["tx_hash"] == prepared_swap().transaction.tx_hash


@pytest.mark.parametrize("execute", [False, True])
def test_zero_output_cannot_advance_a_rule_or_prepare_a_swap(tmp_path, network, execute):
    worker, store, rule = make_worker(tmp_path, execute=execute)
    dex = FakeDex(quote=Decimal(0))
    before = store.get_rule_state(rule.id)

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["reason"] == "quote_failed"
    assert store.list_runs()[0]["status"] == "failed"
    assert store.get_rule_state(rule.id) == before
    assert dex.swap_calls == []
    assert network.broadcasts == []


@pytest.mark.parametrize(
    ("quote", "minimum"),
    [("1e-30", "1e-30"), ("101e-30", "100e-30"), ("100e-30", "99e-30")],
)
def test_worker_limits_slippage_to_one_percent_at_contract_precision(
    tmp_path, network, quote, minimum
):
    worker, _, _ = make_worker(tmp_path, execute=True)
    dex = FakeDex(quote=Decimal(quote))

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert dex.swap_calls[0]["amount_out_min"] == Decimal(minimum)
    assert Decimal(result["details"]["amount_out_min"]) == Decimal(minimum)


def with_min_price(worker, rule, min_price: str) -> None:
    rule.action.min_price = Decimal(min_price)
    worker.config.rules = [rule]


@pytest.mark.parametrize(
    ("amount", "price", "quote"),
    [
        # The exact product exceeds this quote by 10**-60.
        (f"{10**31}.{'0' * 29}1", f"1.{'0' * 29}1", f"{10**31 + 10}.{'0' * 29}1"),
        # Each operand fits a contract decimal, while the minimum cannot be met.
        ("9" * 61, "9" * 61, "10"),
    ],
)
def test_full_precision_price_limits_keep_the_rule_armed(tmp_path, network, amount, price, quote):
    worker, store, rule = make_worker(tmp_path, execute=True)
    rule.action = SwapExactInActionConfig(src="currency", amount_in=amount, min_price=price)
    dex = FakeDex(quote=Decimal(quote))
    before = store.get_rule_state(rule.id)

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["reason"] == "below_min_price"
    assert store.get_rule_state(rule.id) == before
    assert dex.swap_calls == []


@pytest.mark.parametrize("execute", [False, True])
def test_a_rule_never_trades_below_its_minimum_price(tmp_path, network, execute):
    worker, store, rule = make_worker(tmp_path, execute=execute)
    with_min_price(worker, rule, "2.01")  # 5 in must return at least 10.05
    dex = FakeDex(quote=Decimal("10"))
    before = store.get_rule_state(rule.id)

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert (result["status"], result["reason"]) == ("skipped", "below_min_price")
    assert result["details"]["quoted_amount_out"] == "10"
    assert Decimal(result["details"]["minimum_at_min_price"]) == Decimal("10.05")
    assert dex.swap_calls == []
    # The rule stays armed and trades once the price is acceptable again.
    assert store.get_rule_state(rule.id) == before
    dex.quote = Decimal("10.05")
    assert asyncio.run(worker.evaluate_pair(dex, 1))[0]["status"] != "skipped"


@pytest.mark.parametrize(("min_price", "minimum"), [("1.99", "9.95"), ("1.5", "9.9")])
def test_the_signed_minimum_output_respects_both_limits(tmp_path, network, min_price, minimum):
    worker, _, rule = make_worker(tmp_path, execute=True)
    with_min_price(worker, rule, min_price)
    dex = FakeDex(quote=Decimal("10"))

    asyncio.run(worker.evaluate_pair(dex, 1))

    assert dex.swap_calls[0]["amount_out_min"] == Decimal(minimum)


@pytest.mark.parametrize(
    ("failure", "reason", "message", "attempts"),
    [
        ("quote_error", "quote_failed", "quote failed", 0),
        ("swap_error", "submission_failed", "swap failed", 1),
    ],
)
def test_worker_records_trade_failures(tmp_path, failure, reason, message, attempts):
    worker, store, _ = make_worker(tmp_path, execute=True)
    dex = FakeDex(**{failure: RuntimeError(message)})

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["status"] == "failed"
    assert result["reason"] == reason
    assert len(dex.swap_calls) == attempts
    runs = store.list_runs()
    assert runs[0]["status"] == "failed"
    assert runs[0]["reason"] == reason
    assert runs[0]["details"]["error"] == message


@pytest.mark.parametrize(
    "outcome, error",
    [
        ({"admission": "rejected", "message": "CheckTx failed"}, "CheckTx failed"),
        ({"admission": "rejected"}, "transaction rejected"),
        ({"receipt": {"success": False, "message": "slippage exceeded"}}, "slippage exceeded"),
        ({"receipt": {"success": False}}, "swap execution failed"),
    ],
)
def test_worker_does_not_record_rejected_or_reverted_swaps_as_actions(
    tmp_path, outcome, error, network
) -> None:
    worker, store, rule = make_worker(tmp_path, execute=True)
    if outcome.get("admission") == "rejected":
        network.rejection = outcome.get("message") or "transaction rejected"
        network.on_broadcast = None
    else:
        # Exercise both explicit and missing execution-error messages.
        network.on_broadcast = lambda tx: setattr(
            network,
            "receipt",
            replace(
                receipt(tx, False),
                message=outcome["receipt"].get("message"),
            ),
        )
    dex = FakeDex()

    result = asyncio.run(worker.evaluate_pair(dex, 1))[0]

    assert result["status"] == "failed"
    state = store.get_rule_state(rule.id)
    assert state.baseline_price == Decimal("1")
    assert state.last_action_at is None
    run = store.list_runs()[0]
    assert run["status"] == "failed"
    assert run["tx_hash"] == prepared_swap().transaction.tx_hash
    assert run["details"]["error"] == error


def test_worker_uses_pair_id_from_sync_event(tmp_path) -> None:
    worker, _, _ = make_worker(tmp_path, execute=False)

    pair_ids = worker._pair_ids_from_event(SimpleNamespace(data={"pair": 7}))

    assert pair_ids == [7]


def test_unrelated_pair_event_needs_no_market_reads(tmp_path) -> None:
    worker, store, _ = make_worker(tmp_path, execute=False)
    dex = FakeDex()
    dex.get_pair_snapshot = AsyncMock()

    assert asyncio.run(worker.evaluate_pair(dex, 7)) == []

    dex.get_pair_snapshot.assert_not_awaited()
    assert store.list_runs() == []


def test_worker_falls_back_to_configured_pairs_when_sync_event_omits_pair(
    tmp_path,
) -> None:
    worker, _, rule = make_worker(tmp_path, execute=False)
    worker.config.rules = [
        rule.model_copy(update={"trigger": rule.trigger.model_copy(update={"pair_id": 2})}),
        rule.model_copy(update={"id": "r2"}),
        rule.model_copy(update={"id": "r3", "enabled": False}),
    ]

    pair_ids = worker._pair_ids_from_event(
        SimpleNamespace(data={"reserve0": "100", "reserve1": "102"})
    )

    assert pair_ids == [1, 2]


def test_a_swap_is_not_triggered_again_by_its_own_price_impact(tmp_path, network) -> None:
    """One market move of 2% must sell once, not until the wallet is empty."""
    worker, store, rule = make_worker(tmp_path, execute=True)
    rule = rule.model_copy(
        update={
            "trigger": rule.trigger.model_copy(update={"direction": "down", "cooldown_seconds": 0}),
            "action": rule.action.model_copy(update={"src": "con_token"}),
        }
    )
    worker.config.rules = [rule]

    class Pool(FakeDex):
        token, xian = Decimal(100), Decimal(98)

        async def get_pair_snapshot(self, pair_id):
            return PairSnapshot(pair_id, "con_token", "currency", self.token, self.xian)

    dex = Pool()

    def execute(prepared):
        # The pool moves only through this rule's own swap (x * y = k).
        product = dex.token * dex.xian
        dex.token += rule.action.amount_in
        dex.xian = product / dex.token
        network.receipt = receipt(prepared)

    network.on_broadcast = execute
    for _ in range(5):  # each swap emits one Sync event, which evaluates the pair again
        asyncio.run(worker.evaluate_pair(dex, 1))
        network.receipt = None

    assert len(network.broadcasts) == 1

    dex.xian = dex.xian * Decimal("0.98")
    asyncio.run(worker.evaluate_pair(dex, 1))
    assert len(network.broadcasts) == 2
