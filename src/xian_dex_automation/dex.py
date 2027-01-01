from __future__ import annotations

import decimal as decimal_module
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from xian_py import MAX_TX_CHI, FeePolicy, chi_to_supply, fee_policy_from_simulation
from xian_py import transaction as tr
from xian_runtime_types.decimal import CONTEXT as CONTRACTING_CONTEXT
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed

from .config import AutomationConfig, SwapExactInActionConfig
from .credentials import credential_source
from .submission import PreparedSwap, parse_node_time

DEADLINE_SAFETY_MARGIN_SECONDS = 5
# Chi added to a swap's simulated cost. Swaps that land first change the
# reserves; on a new pool that raised the cost by up to 10 chi (measured
# 2026-12-22). Running out of chi pays the whole budget, while unused chi pays
# half, so this costs at most 5 chi.
SWAP_CHI_MARGIN = 10
# A token credits any string. Nobody can spend from an account outside these forms.
RECIPIENT = re.compile(r"[0-9a-f]{64}|con_[a-z0-9_]+")

logger = logging.getLogger(__name__)


class DexAutomationError(RuntimeError):
    pass


def swap_chi_to_supply(estimated: int, *, max_tx_chi: int = MAX_TX_CHI) -> int:
    """Keep the swap margin within the network's per-transaction limit."""
    minimum = chi_to_supply(estimated, max_tx_chi=max_tx_chi)
    return max(minimum, min(estimated + SWAP_CHI_MARGIN, max_tx_chi))


async def swap_budget(client: Any, estimate: dict) -> tuple[int, FeePolicy]:
    """Use the same governed limit for journaled swaps and keeper exercises."""
    policy = fee_policy_from_simulation(estimate["simulation"]) or await client.get_fee_policy()
    supplied = swap_chi_to_supply(estimate["estimated"], max_tx_chi=policy["max_tx_chi"])
    return supplied, policy


def install_contracting_decimal_context() -> None:
    from xian_runtime_types.decimal import CONTEXT

    decimal_module.setcontext(CONTEXT.copy())


def resolve_private_key_source(config: AutomationConfig) -> str | None:
    return credential_source(config)[1]


def resolve_wallet(config: AutomationConfig):
    from xian_py.signers import load_signing_wallet

    kind, source = credential_source(config)
    if source is None:
        return None
    if kind == "active_backup":
        return load_signing_wallet(
            active_backup_file=source,
            backup_password=os.environ.get(config.wallet.backup_password_env),
            policy_version=os.environ.get("XIAN_ACCOUNT_POLICY_VERSION"),
            chain_id=config.network.chain_id,
        )
    if kind == "environment":
        private_key = os.environ[source].strip()
    else:
        try:
            with open(source, encoding="utf-8") as file:
                private_key = file.read().strip()
        except OSError as exc:
            raise DexAutomationError(
                f"unable to read automation wallet key file: {source}"
            ) from exc
    return load_signing_wallet(private_key=private_key) if private_key else None


@dataclass(frozen=True)
class PairSnapshot:
    pair_id: int
    token0: str
    token1: str
    reserve0: Decimal
    reserve1: Decimal

    @property
    def price_token1_per_token0(self) -> Decimal | None:
        if self.reserve0 <= 0 or self.reserve1 <= 0:
            return None
        return self.reserve1 / self.reserve0

    def reserves_for_src(self, src: str) -> tuple[Decimal, Decimal, str]:
        if src == self.token0:
            return self.reserve0, self.reserve1, self.token1
        if src == self.token1:
            return self.reserve1, self.reserve0, self.token0
        raise DexAutomationError(f"source token {src!r} is not in pair {self.pair_id}")


@dataclass(frozen=True)
class ContractCallPlan:
    contract: str
    function: str
    kwargs: dict[str, Any]


def decimal_value(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        return Decimal(value)
    try:
        return Decimal(str(value))
    except Exception as exc:
        raise DexAutomationError(f"expected numeric value, got {value!r}") from exc


def floor_to_precision(amount: Decimal, precision: int | None) -> Decimal:
    if precision is None:
        return amount
    return amount.quantize(
        Decimal(1).scaleb(-precision),
        rounding=decimal_module.ROUND_FLOOR,
        context=CONTRACTING_CONTEXT,
    )


def with_basis_points(amount: Decimal, bps: int) -> Decimal:
    ratio = ContractingDecimal(bps) / 10_000
    return Decimal(canonical_fixed(ContractingDecimal(canonical_fixed(amount)) * ratio))


def minimum_output(quote: Decimal, max_slippage_bps: int) -> Decimal:
    if quote <= 0:
        raise DexAutomationError("quoted output must be positive")
    # Truncate the permitted loss so the minimum rounds up on the VM's decimal grid.
    loss = with_basis_points(quote, max_slippage_bps)
    return CONTRACTING_CONTEXT.subtract(quote, loss)


def xian_deadline(
    seconds_from_now: int,
    *,
    base_time: datetime | None = None,
) -> dict[str, list[int]]:
    if seconds_from_now <= 0:
        raise DexAutomationError("deadline seconds must be positive")
    margin = min(
        DEADLINE_SAFETY_MARGIN_SECONDS,
        max(0, seconds_from_now - 1),
    )
    effective_seconds = seconds_from_now - margin
    future = (base_time or datetime.now(UTC)) + timedelta(seconds=effective_seconds)
    return {
        "__time__": [
            future.year,
            future.month,
            future.day,
            future.hour,
            future.minute,
            future.second,
            future.microsecond,
        ]
    }


class DexClient:
    def __init__(self, config: AutomationConfig):
        self.config = config
        self._client: Any | None = None
        self.wallet_address: str | None = None

    async def __aenter__(self) -> DexClient:
        install_contracting_decimal_context()

        from xian_py import (
            RetryPolicy,
            WatcherConfig,
            XianAsync,
            XianClientConfig,
        )
        from xian_py.wallet import Wallet

        wallet = resolve_wallet(self.config)
        has_signer = wallet is not None
        if self.config.wallet.execute and not has_signer:
            raise DexAutomationError(
                f"wallet.execute is true but {self.config.wallet.private_key_env} is not set"
            )
        if wallet is None:
            wallet = Wallet()
        self.wallet_address = wallet.public_key if has_signer else None
        strategy = self.config.custody.strategy_vault
        if (
            strategy is not None
            and has_signer
            and self.config.wallet.execute
            and self.wallet_address != strategy.keeper_address
        ):
            raise DexAutomationError(
                "configured automation wallet does not match custody.strategy_vault.keeper_address"
            )
        client_config = XianClientConfig(
            retry=RetryPolicy(max_attempts=3, initial_delay_seconds=0.25),
            watcher=WatcherConfig(
                mode=self.config.network.watcher_mode,
                poll_interval_seconds=(self.config.network.poll_interval_seconds),
                batch_limit=100,
            ),
        )
        self._client = XianAsync(
            self.config.network.rpc_url,
            chain_id=self.config.network.chain_id,
            wallet=wallet,
            config=client_config,
        )
        await self._client.__aenter__()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._client is not None:
            await self._client.__aexit__(exc_type, exc, tb)
        self._client = None

    @property
    def client(self) -> Any:
        if self._client is None:
            raise DexAutomationError("DEX client is not connected")
        return self._client

    async def get_pair_snapshot(self, pair_id: int) -> PairSnapshot:
        pairs = self.config.dex.pairs_contract
        token0 = await self.client.get_state(pairs, "pairs", pair_id, "token0")
        token1 = await self.client.get_state(pairs, "pairs", pair_id, "token1")
        if not token0 or not token1:
            raise DexAutomationError(f"pair {pair_id} does not exist")
        reserve0, reserve1, _ = await self.client.contract(pairs).call("getReserves", pair=pair_id)
        return PairSnapshot(
            pair_id=pair_id,
            token0=str(token0),
            token1=str(token1),
            reserve0=decimal_value(reserve0),
            reserve1=decimal_value(reserve1),
        )

    async def trade_fee_bps(self) -> int:
        account = self.wallet_address
        value = await self.client.contract(self.config.dex.router_contract).call(
            "getTradeFeeBps", account=account
        )
        return int(value)

    async def quote_exact_in(
        self,
        snapshot: PairSnapshot,
        *,
        src: str,
        amount_in: Decimal,
    ) -> Decimal:
        reserve_in, reserve_out, token_out = snapshot.reserves_for_src(src)
        if reserve_in <= 0 or reserve_out <= 0:
            raise DexAutomationError("pair has insufficient liquidity")
        amount_in = floor_to_precision(amount_in, await self.token_precision(src))
        if amount_in <= 0:
            raise DexAutomationError("input amount rounds to zero at the source token's precision")
        fee_bps = await self.trade_fee_bps()
        amount_in_with_fee = ContractingDecimal(with_basis_points(amount_in, 10_000 - fee_bps))
        numerator = amount_in_with_fee * ContractingDecimal(canonical_fixed(reserve_out))
        denominator = ContractingDecimal(canonical_fixed(reserve_in)) + amount_in_with_fee
        quote = Decimal(canonical_fixed(numerator / denominator))
        return floor_to_precision(quote, await self.token_precision(token_out))

    async def token_precision(self, token: str) -> int | None:
        """Mirror the router: precision comes from ``get_metadata()`` when exported."""
        contract = self.client.contract(token)
        try:
            metadata = await contract.call("get_metadata")
        except Exception as exc:
            # A token without get_metadata has no precision to apply.
            logger.debug("no precision metadata for %s: %s", token, exc)
            return None
        precision = metadata.get("precision") if isinstance(metadata, dict) else None
        if type(precision) is int and precision >= 0:
            return min(precision, 30)
        return None

    async def transaction_deadline(
        self,
        seconds_from_now: int,
    ) -> dict[str, list[int]]:
        base_time: datetime | None = None
        try:
            status = await self.client.get_node_status()
            base_time = parse_node_time(getattr(status, "latest_block_time_iso", None))
        except Exception as exc:
            logger.debug(
                "unable to read latest block time; using wall-clock deadline base: %s",
                exc,
            )
        return xian_deadline(seconds_from_now, base_time=base_time)

    async def build_swap_exact_in_call(
        self,
        snapshot: PairSnapshot,
        action: SwapExactInActionConfig,
        *,
        amount_out_min: Decimal,
    ) -> ContractCallPlan:
        strategy = self.config.custody.strategy_vault
        if self.config.custody.mode == "strategy_vault":
            if strategy is None:
                raise DexAutomationError("strategy vault is not configured")
            _reserve_in, _reserve_out, token_out = snapshot.reserves_for_src(action.src)
            if snapshot.pair_id != strategy.pair_id:
                raise DexAutomationError("swap pair does not match the configured strategy vault")
            if action.src != strategy.src or token_out != strategy.token_out:
                raise DexAutomationError(
                    "swap direction does not match the configured strategy vault"
                )
            return ContractCallPlan(
                contract=strategy.contract,
                function="execute_swap",
                kwargs={
                    "amount_in": action.amount_in,
                    "amount_out_min": amount_out_min,
                    "deadline": await self.transaction_deadline(action.deadline_seconds),
                },
            )

        return ContractCallPlan(
            contract=self.config.dex.router_contract,
            function="swapExactTokenForToken",
            kwargs={
                "amountIn": action.amount_in,
                "amountOutMin": amount_out_min,
                "pair": snapshot.pair_id,
                "src": action.src,
                "to": self._recipient(action),
                "deadline": await self.transaction_deadline(action.deadline_seconds),
            },
        )

    def _recipient(self, action: SwapExactInActionConfig) -> str:
        recipient = action.recipient or self.config.wallet.recipient or self.wallet_address
        if recipient is None:
            raise DexAutomationError("swap recipient is not configured")
        if not RECIPIENT.fullmatch(recipient):
            raise DexAutomationError(
                "swap recipient must be a 64-character lowercase hex address or a con_ contract"
            )
        return recipient

    async def submit_call_plan(
        self,
        plan: ContractCallPlan,
        *,
        chi: int | None = None,
    ) -> Any:
        return await self.client.contract(plan.contract).send(
            plan.function,
            **plan.kwargs,
            chi=chi,
            wait_for_tx=True,
        )

    async def prepare_swap(
        self,
        snapshot: PairSnapshot,
        action: SwapExactInActionConfig,
        *,
        amount_out_min: Decimal,
    ) -> PreparedSwap:
        plan = await self.build_swap_exact_in_call(snapshot, action, amount_out_min=amount_out_min)
        return await self.prepare_call_plan(plan)

    async def prepare_call_plan(self, plan: ContractCallPlan) -> PreparedSwap:
        """Sign once; the execution journal must persist this before broadcast."""
        if self.wallet_address is None:
            raise DexAutomationError("execution requires a configured signing wallet")
        chain_id = await self.client.get_chain_id()
        if self.config.network.chain_id not in (None, chain_id):
            raise DexAutomationError("RPC chain does not match the configured chain")
        estimate = await self.client.estimate_chi(plan.contract, plan.function, plan.kwargs)
        simulation = estimate["simulation"]
        if simulation.get("status"):
            raise DexAutomationError(f"the swap would fail: {simulation.get('result')}")
        supplied, _ = await swap_budget(self.client, estimate)
        nonce = await tr.get_nonce_async(
            self.client.node_url,
            self.wallet_address,
            session=self.client.session,
        )
        wallet = self.client.wallet
        if hasattr(wallet, "for_network"):
            wallet = await wallet.for_network(chain_id, self.client.get_state)
        transaction = tr.prepare_transaction(
            tr.create_tx(
                {
                    "chain_id": chain_id,
                    "sender": self.wallet_address,
                    "contract": plan.contract,
                    "function": plan.function,
                    "kwargs": plan.kwargs,
                    "nonce": nonce,
                    "chi_supplied": supplied,
                },
                wallet,
            )
        )
        return PreparedSwap(self.client.node_url, chain_id, transaction)
