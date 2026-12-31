"""Signed submission identity and transport; no replacement signing on recovery."""

import json
import re
from base64 import b64decode
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from xian_py import XianAsync
from xian_py import transaction as tr
from xian_py.exception import TxTimeoutError
from xian_py.models import NodeStatus, TransactionReceipt
from xian_py.transaction import PreparedTransaction


@dataclass(frozen=True)
class PreparedSwap:
    rpc_url: str
    chain_id: str
    transaction: PreparedTransaction

    def __post_init__(self):
        if self.payload["chain_id"] != self.chain_id:
            raise ValueError("persisted transaction chain ID mismatch")

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.transaction.json_bytes)["payload"]

    @property
    def deadline(self) -> datetime:
        return datetime(*self.payload["kwargs"]["deadline"]["__time__"], tzinfo=UTC)


@dataclass(frozen=True)
class PendingExecution:
    run_id: int
    rule_id: str
    prepared: PreparedSwap
    broadcast_attempted: bool
    reason: str
    details: dict[str, Any]

    def result(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "status": "pending",
            "reason": "submission_pending",
            "tx_hash": self.prepared.transaction.tx_hash,
            "details": self.details,
        }


class SwapTransport:
    """Read and rebroadcast on the original network without loading a signing key."""

    def __init__(self, prepared: PreparedSwap):
        self.prepared = prepared
        self.client = XianAsync(
            prepared.rpc_url,
            chain_id=prepared.chain_id,
        )

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self.client.__aexit__(*args)

    def _require_chain(self, network: str | None):
        if network != self.prepared.chain_id:
            raise ValueError("RPC chain does not match the persisted transaction chain")

    async def _check_chain(self):
        self._require_chain(await self.client.get_chain_id())

    async def nonce_consumed(self) -> bool:
        used, _height = await self._read_nonce()
        return used

    async def expired_unused(self) -> bool:
        """Return whether no block has run this swap or can still run it.

        Every block after one past the deadline refuses the swap. The unused nonce
        proves that no earlier block ran it, but only when it is read at that block
        or later: behind a load balancer, a node that lags would not know the swap.
        """
        status = await self.client.get_node_status()
        self._require_chain(status.network)
        block = _committed_height(status)
        block_time = parse_node_time(status.latest_block_time_iso, require_timezone=True)
        if block is None or block_time is None or block_time < self.prepared.deadline:
            return False
        used, height = await self._read_nonce()
        return not used and height >= block

    async def _read_nonce(self) -> tuple[bool, int]:
        """Return whether the committed state used the saved nonce, and its height."""
        await self._check_chain()
        payload = self.prepared.payload
        data = await tr.abci_query_async(
            self.prepared.rpc_url, f"/get/__n.{payload['sender']}:", session=self.client.session
        )
        response = data["result"]["response"]
        nonce = _committed_nonce(response)
        height = _unsigned_integer(str(response["height"]))
        return nonce is not None and nonce >= payload["nonce"], height

    async def broadcast(self) -> str | None:
        await self._check_chain()
        data = await tr.broadcast_tx_wait_async(
            self.prepared.rpc_url,
            self.prepared.transaction,
            session=self.client.session,
        )
        return self._check_admission(data)

    def _check_admission(self, data: dict) -> str | None:
        if "error" in data:
            raise ValueError("RPC did not return a definitive CheckTx result")
        result = data.get("result", {})
        returned_hash = result.get("hash")
        if returned_hash is not None and returned_hash.upper() != self.prepared.transaction.tx_hash:
            raise ValueError("RPC transaction hash mismatch")
        if _admission_code(result) == 0:
            return None
        message = str(result.get("log") or "transaction rejected")
        if result.get("codespace") == "mempool" and message == "tx already exists in mempool":
            raise ValueError("transaction may already be pending or committed")
        if result.get("codespace") == "mempool" and message == "transaction pool is full":
            raise ValueError(message)
        return message

    async def lookup(self) -> TransactionReceipt | None:
        await self._check_chain()
        try:
            receipt = await self.client.wait_for_tx(
                self.prepared.transaction.tx_hash,
                timeout_seconds=1,
                poll_interval_seconds=0.25,
            )
        except TxTimeoutError:
            return None
        if receipt.tx_hash != self.prepared.transaction.tx_hash:
            raise ValueError("receipt transaction hash mismatch")
        return receipt


def _admission_code(result: dict) -> int:
    code = result.get("code")
    if type(code) is not int or not 0 <= code < 2**32:
        raise ValueError("CheckTx result is missing a valid status code")
    return code


def _unsigned_integer(text: str) -> int:
    if not re.fullmatch(r"0|[1-9][0-9]*", text):
        raise ValueError("invalid committed nonce or height")
    return int(text)


def _committed_nonce(response: dict) -> int | None:
    value = response["value"]
    if value in (None, "AA==") and response.get("info") in (None, ""):
        return None
    if response.get("info") != "int" or not isinstance(value, str):
        raise ValueError("invalid committed nonce")
    return _unsigned_integer(b64decode(value, validate=True).decode("ascii"))


def _committed_height(status: NodeStatus) -> int | None:
    # The SDK coerces display values to int, including booleans and fractional
    # numbers. Only an exact positive block height is evidence for recovery.
    height = status.latest_block_height
    raw = status.raw["result"]["sync_info"].get("latest_block_height")
    if height is None or height <= 0 or str(raw) != str(height):
        return None
    return height


def parse_node_time(value: str | None, *, require_timezone: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None if require_timezone else parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
