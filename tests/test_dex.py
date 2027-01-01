from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from xian_py.exception import TransactionError
from xian_py.wallet import Wallet

from xian_dex_automation.config import (
    AutomationConfig,
    CustodyConfig,
    StrategyVaultConfig,
    SwapExactInActionConfig,
)
from xian_dex_automation.dex import (
    DEADLINE_SAFETY_MARGIN_SECONDS,
    ContractCallPlan,
    DexAutomationError,
    DexClient,
    PairSnapshot,
    decimal_value,
    swap_chi_to_supply,
    with_basis_points,
    xian_deadline,
)


class FakeClient:
    async def get_node_status(self):
        return SimpleNamespace(latest_block_time_iso="2026-07-12T12:00:00Z")


def test_pair_snapshot_uses_both_reserves_from_one_committed_state():
    dex = DexClient(AutomationConfig())
    # Separate reserve reads straddle a swap: reserve0 comes from the earlier pool state.
    state_reads = {"token0": "con_token", "token1": "currency", "reserve0": 100, "reserve1": 125}

    async def get_state(contract, variable, pair, field):
        return state_reads[field]

    get_reserves = AsyncMock(return_value=[80, 125, None])
    dex._client = SimpleNamespace(
        get_state=get_state, contract=lambda name: SimpleNamespace(call=get_reserves)
    )

    snapshot = asyncio.run(dex.get_pair_snapshot(1))

    assert snapshot == PairSnapshot(1, "con_token", "currency", Decimal(80), Decimal(125))
    get_reserves.assert_awaited_once_with("getReserves", pair=1)


def test_quote_and_slippage_use_the_contracts_scale() -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({})
    dex.trade_fee_bps = AsyncMock(return_value=0)
    snapshot = PairSnapshot(1, "currency", "con_token", Decimal("2"), Decimal("1"))

    quote = asyncio.run(dex.quote_exact_in(snapshot, src="currency", amount_in=Decimal(1)))
    assert quote == Decimal("0." + "3" * 30)
    assert with_basis_points(quote, 9999) == Decimal("0.3332" + "9" * 26)


class MetadataContract:
    def __init__(self, metadata) -> None:
        self.metadata = metadata

    async def call(self, function: str, **kwargs):
        assert function == "get_metadata"
        if isinstance(self.metadata, Exception):
            raise self.metadata
        return self.metadata


class MetadataClient:
    def __init__(self, metadata) -> None:
        self.metadata = metadata

    def contract(self, name: str) -> MetadataContract:
        return MetadataContract(self.metadata.get(name, RuntimeError("no get_metadata")))


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"precision": 2}, Decimal("0.33")),
        ({"precision": 0}, Decimal("0")),
        ({"precision": 40}, Decimal("0." + "3" * 30)),
        ({"precision": None}, Decimal("0." + "3" * 30)),
        ({}, Decimal("0." + "3" * 30)),
    ],
)
def test_quote_floors_output_to_the_token_precision_like_the_router(metadata, expected) -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({"con_token": metadata})
    dex.trade_fee_bps = AsyncMock(return_value=0)
    snapshot = PairSnapshot(1, "currency", "con_token", Decimal("2"), Decimal("1"))

    quote = asyncio.run(dex.quote_exact_in(snapshot, src="currency", amount_in=Decimal(1)))

    assert quote == expected


@pytest.mark.parametrize(
    ("metadata", "precision"),
    [
        ({"precision": 40}, 30),
        ({"precision": 30}, 30),
        ({"precision": 6}, 6),
        ({"precision": 0}, 0),
        ({"precision": -1}, None),
        ({"precision": False}, None),
        ({"precision": True}, None),
        ({"precision": "8"}, None),
        (["precision", 8], None),
    ],
)
def test_token_precision_never_exceeds_contract_decimal_places(metadata, precision) -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({"con_token": metadata})

    assert asyncio.run(dex.token_precision("con_token")) == precision


def test_quote_without_token_metadata_keeps_the_unrounded_output() -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({})
    dex.trade_fee_bps = AsyncMock(return_value=0)
    snapshot = PairSnapshot(1, "currency", "con_token", Decimal("2"), Decimal("1"))

    quote = asyncio.run(dex.quote_exact_in(snapshot, src="currency", amount_in=Decimal(1)))

    assert quote == Decimal("0." + "3" * 30)


def test_quote_uses_the_same_rounded_input_as_the_router() -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({"con_input": {"precision": 0}})
    dex.trade_fee_bps = AsyncMock(return_value=0)
    snapshot = PairSnapshot(1, "con_input", "con_token", Decimal("2"), Decimal("3"))

    quote = asyncio.run(dex.quote_exact_in(snapshot, src="con_input", amount_in=Decimal("1.9")))

    assert quote == Decimal(1)


def test_quote_rejects_input_below_one_source_token_unit() -> None:
    dex = DexClient(AutomationConfig())
    dex._client = MetadataClient({"con_input": {"precision": 0}})
    dex.trade_fee_bps = AsyncMock(return_value=0)
    snapshot = PairSnapshot(1, "con_input", "con_token", Decimal("2"), Decimal("3"))

    with pytest.raises(DexAutomationError, match="rounds to zero"):
        asyncio.run(dex.quote_exact_in(snapshot, src="con_input", amount_in=Decimal("0.9")))


def test_swap_exact_in_preserves_decimal_payloads() -> None:
    dex = DexClient(AutomationConfig())
    dex._client = FakeClient()
    dex.wallet_address = "a" * 64
    snapshot = PairSnapshot(
        pair_id=1,
        token0="con_token",
        token1="currency",
        reserve0=Decimal("1000"),
        reserve1=Decimal("1000"),
    )
    action = SwapExactInActionConfig(
        src="currency",
        amount_in=Decimal("5.25"),
        max_slippage_bps=100,
        deadline_seconds=300,
    )

    call = asyncio.run(
        dex.build_swap_exact_in_call(
            snapshot,
            action,
            amount_out_min=Decimal("4.123456789"),
        )
    )

    assert (call.contract, call.function) == ("con_dex", "swapExactTokenForToken")
    assert call.kwargs["amountIn"] == Decimal("5.25")
    assert call.kwargs["amountOutMin"] == Decimal("4.123456789")
    assert call.kwargs["deadline"] == {"__time__": [2026, 7, 12, 12, 4, 55, 0]}


def test_strategy_vault_swap_calls_only_the_constrained_entrypoint() -> None:
    config = AutomationConfig(
        custody=CustodyConfig(
            mode="strategy_vault",
            strategy_vault=StrategyVaultConfig(
                contract="con_my_strategy",
                keeper_address="a" * 64,
                pair_id=1,
                src="currency",
                token_out="con_token",
                max_trade_size=Decimal("5"),
                total_spend_cap=Decimal("100"),
            ),
        )
    )
    dex = DexClient(config)
    dex._client = FakeClient()
    dex.wallet_address = "a" * 64
    snapshot = PairSnapshot(
        pair_id=1,
        token0="con_token",
        token1="currency",
        reserve0=Decimal("1000"),
        reserve1=Decimal("1000"),
    )
    action = SwapExactInActionConfig(
        src="currency",
        amount_in=Decimal("5"),
        max_slippage_bps=100,
        deadline_seconds=300,
    )

    call = asyncio.run(
        dex.build_swap_exact_in_call(
            snapshot,
            action,
            amount_out_min=Decimal("4.1"),
        )
    )

    assert (call.contract, call.function) == ("con_my_strategy", "execute_swap")
    assert call.kwargs["amount_in"] == Decimal("5")
    assert call.kwargs["amount_out_min"] == Decimal("4.1")
    assert "recipient" not in call.kwargs
    assert call.kwargs["deadline"] == {"__time__": [2026, 7, 12, 12, 4, 55, 0]}


def test_strategy_vault_execution_requires_the_configured_keeper_key(
    monkeypatch,
) -> None:
    wallet = Wallet()
    monkeypatch.setenv("TEST_STRATEGY_KEEPER_KEY", wallet.private_key)
    config = AutomationConfig(
        wallet={
            "private_key_env": "TEST_STRATEGY_KEEPER_KEY",
            "execute": True,
        },
        custody=CustodyConfig(
            mode="strategy_vault",
            strategy_vault=StrategyVaultConfig(
                contract="con_my_strategy",
                keeper_address="b" * 64,
                pair_id=1,
                src="currency",
                token_out="con_token",
                max_trade_size=Decimal("5"),
                total_spend_cap=Decimal("100"),
            ),
        ),
    )

    with pytest.raises(DexAutomationError, match="does not match"):
        asyncio.run(DexClient(config).__aenter__())


def test_exact_cap_deadline_uses_chain_time_and_explicit_margin() -> None:
    chain_time = datetime(2026, 7, 12, 12, 0, 0, tzinfo=UTC)

    deadline = xian_deadline(300, base_time=chain_time)

    assert DEADLINE_SAFETY_MARGIN_SECONDS == 5
    assert deadline == {"__time__": [2026, 7, 12, 12, 4, 55, 0]}


def test_short_deadline_clamps_margin_and_remains_after_chain_time() -> None:
    chain_time = datetime(2026, 7, 12, 12, 0, 0, tzinfo=UTC)

    deadline = xian_deadline(3, base_time=chain_time)

    assert deadline == {"__time__": [2026, 7, 12, 12, 0, 1, 0]}


@pytest.mark.parametrize(
    ("quoted", "cap", "supplied"),
    [(False, 200_000, 1244), (True, 1239, 1239), (False, 1237, 1237)],
)
def test_prepare_call_uses_sdk_bytes_and_does_not_broadcast(monkeypatch, quoted, cap, supplied):
    from xian_py.transaction import prepare_transaction

    policy = {"max_tx_chi": cap, "tx_fee_mode": "paid_metered", "chi_rate": 500}
    simulation = {"status": 0, "chi_used": 1234}
    if quoted:
        simulation.update(dict(policy, chi_rate="500", estimated_fee="2.468"))
    wallet = Wallet("1" * 64)
    dex = DexClient(AutomationConfig(network={"chain_id": "xian-local"}))
    dex.wallet_address = wallet.public_key
    dex._client = SimpleNamespace(
        wallet=wallet,
        node_url="http://127.0.0.1:26657",
        session=object(),
        get_chain_id=AsyncMock(return_value="xian-local"),
        get_fee_policy=AsyncMock(return_value=policy),
        estimate_chi=AsyncMock(return_value={"estimated": 1234, "simulation": simulation}),
    )
    monkeypatch.setattr("xian_py.transaction.get_nonce_async", AsyncMock(return_value=7))
    broadcast = AsyncMock()
    monkeypatch.setattr("xian_py.transaction.broadcast_tx_wait_async", broadcast)
    prepared = asyncio.run(
        dex.prepare_call_plan(
            ContractCallPlan(
                "con_dex",
                "swapExactTokenForToken",
                {"amountIn": Decimal("5.25")},
            )
        )
    )
    payload = json.loads(prepared.transaction.json_bytes)["payload"]
    assert payload["kwargs"] == {"amountIn": {"__fixed__": "5.25"}}
    assert payload["nonce"] == 7
    assert payload["chi_supplied"] == supplied
    assert dex.client.get_fee_policy.await_count == int(not quoted)
    assert payload["sender"] == wallet.public_key
    assert prepared.transaction == prepare_transaction(prepared.transaction.json_bytes)
    broadcast.assert_not_called()


def test_prepare_refuses_missing_signer_or_wrong_chain():
    dex = DexClient(AutomationConfig(network={"chain_id": "xian-local"}))
    plan = ContractCallPlan("con_dex", "swapExactTokenForToken", {})
    with pytest.raises(DexAutomationError, match="signing wallet"):
        asyncio.run(dex.prepare_call_plan(plan))
    dex.wallet_address = Wallet("1" * 64).public_key
    dex._client = SimpleNamespace(get_chain_id=AsyncMock(return_value="different-chain"))
    with pytest.raises(DexAutomationError, match="chain"):
        asyncio.run(dex.prepare_call_plan(plan))


@pytest.mark.parametrize("value", [Decimal("1.25"), "1.25", 1.25])
def test_numeric_quote_inputs_preserve_decimal_value(value):
    assert decimal_value(value) == Decimal("1.25")


def test_numeric_quote_inputs_reject_invalid_objects():
    assert decimal_value(5) == Decimal("5")
    with pytest.raises(DexAutomationError, match="expected numeric"):
        decimal_value(object())


def test_dex_context_uses_configured_signer_and_closes_session(monkeypatch):
    wallet = Wallet("1" * 64)
    monkeypatch.setenv("XIAN_DEX_AUTOMATION_PRIVATE_KEY", "1" * 64)

    async def scenario():
        dex = DexClient(AutomationConfig(wallet={"execute": True}))
        async with dex:
            assert dex.wallet_address == wallet.public_key
            assert dex.client.wallet.public_key == wallet.public_key
            session = dex.client.session
            assert not session.closed
        assert session.closed

    asyncio.run(scenario())


def test_direct_swap_requires_a_recipient_before_signing():
    dex = DexClient(AutomationConfig())
    snapshot = PairSnapshot(1, "currency", "con_token", Decimal("100"), Decimal("100"))
    with pytest.raises(DexAutomationError, match="recipient"):
        asyncio.run(dex.prepare_swap(
            snapshot, SwapExactInActionConfig(src="currency", amount_in=Decimal("1")),
            amount_out_min=Decimal("0.9"),
        ))


@pytest.mark.parametrize("recipient", ["abc", "ab" * 31 + "a", "AB" * 32, "0x" + "ab" * 32, "con_"])
def test_direct_swap_refuses_a_recipient_nobody_can_spend_from(recipient):
    dex = DexClient(AutomationConfig(wallet={"recipient": recipient}))
    dex.wallet_address = "ab" * 32
    dex.transaction_deadline = AsyncMock()
    snapshot = PairSnapshot(1, "currency", "con_token", Decimal("100"), Decimal("100"))
    with pytest.raises(DexAutomationError, match="recipient"):
        asyncio.run(dex.build_swap_exact_in_call(
            snapshot, SwapExactInActionConfig(src="currency", amount_in=Decimal("1")),
            amount_out_min=Decimal("0.9"),
        ))


def test_prepare_never_signs_a_swap_that_fails_in_simulation(monkeypatch):
    wallet = Wallet("1" * 64)
    dex = DexClient(AutomationConfig(network={"chain_id": "xian-local"}))
    dex.wallet_address = wallet.public_key
    simulation = {"status": 1, "result": "INSUFFICIENT_OUTPUT_AMOUNT", "chi_used": 900}
    dex._client = SimpleNamespace(
        wallet=wallet,
        node_url="http://127.0.0.1:26657",
        session=object(),
        get_chain_id=AsyncMock(return_value="xian-local"),
        estimate_chi=AsyncMock(return_value={"estimated": 900, "simulation": simulation}),
    )
    monkeypatch.setattr("xian_py.transaction.get_nonce_async", AsyncMock(return_value=7))
    plan = ContractCallPlan("con_dex", "swapExactTokenForToken", {})
    with pytest.raises(DexAutomationError, match="would fail: INSUFFICIENT_OUTPUT_AMOUNT"):
        asyncio.run(dex.prepare_call_plan(plan))


@pytest.mark.parametrize(
    ("estimated", "supplied"),
    [(3_850, 3_860), (199_989, 199_999), (199_995, 200_000), (200_000, 200_000)],
)
def test_swap_chi_adds_the_swap_margin_within_the_transaction_limit(estimated, supplied):
    assert swap_chi_to_supply(estimated) == supplied


def test_swap_chi_refuses_an_estimate_above_the_transaction_limit():
    with pytest.raises(TransactionError, match="exceeds the per-transaction limit"):
        swap_chi_to_supply(200_001)
