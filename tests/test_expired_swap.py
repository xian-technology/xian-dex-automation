"""A swap that may have been sent, with execution disabled and nobody to send it again."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_execution_journal import prepared_swap
from test_reconciliation import Network, recover
from test_submission_recovery import nonce_answer, transport
from xian_py.models import NodeStatus
from xian_py.transaction import create_tx, prepare_transaction
from xian_py.wallet import Wallet

from xian_dex_automation.dex import xian_deadline
from xian_dex_automation.storage import AutomationStore

DEADLINE = datetime(2026, 12, 27, 12, 0, 0, 500_000, tzinfo=UTC)


def swap_with_deadline():
    prepared = prepared_swap()
    payload = json.loads(prepared.transaction.json_bytes)["payload"]
    payload["nonce"] = 7
    payload["kwargs"]["deadline"] = xian_deadline(1, base_time=DEADLINE - timedelta(seconds=1))
    return replace(prepared, transaction=prepare_transaction(create_tx(payload, Wallet("1" * 64))))


def attempted(tmp_path):
    store = AutomationStore(tmp_path / "state.sqlite3")
    pending = store.begin_execution(
        rule_id="r1", prepared=swap_with_deadline(), reason="price", details={}
    )
    store.mark_broadcast_attempted(pending.run_id)
    return store


def node(monkeypatch, *, block, time, nonce, nonce_block, reads=None, network=None):
    """A node, or a load balancer whose answers come from different heights."""
    result = transport()
    result.prepared = swap_with_deadline()
    reads = [] if reads is None else reads

    async def status():
        reads.append("time")
        return NodeStatus.from_status_response(
            {
                "result": {
                    "node_info": {"network": network or result.prepared.chain_id},
                    "sync_info": {"latest_block_height": block, "latest_block_time": time},
                }
            }
        )

    async def query(url, path, **_):
        reads.append("nonce")
        return nonce_answer(nonce, height=nonce_block)

    result.client.get_node_status = status
    monkeypatch.setattr("xian_dex_automation.submission.tr.abci_query_async", query)
    return result


AFTER = "2026-12-27T12:00:00.500000001Z"
BEFORE = "2026-12-27T12:00:00.499999999Z"


@pytest.mark.parametrize(
    "block,time,nonce,nonce_block,expired",
    [
        (1, AFTER, None, 1, True),
        (90, AFTER, 6, 90, True),
        ("90", AFTER, 6, 90, True),
        ("90", "2026-12-27T13:00:00.500000+01:00", 6, 90, True),
        (90, AFTER, None, 90, True),
        (90, AFTER, 6, 91, True),
        (90, "2026-12-27T12:00:00.5Z", 6, 90, True),
        (90, BEFORE, 6, 90, False),
        # The nonce of a node that lags: block 90 may hold the swap.
        (90, AFTER, 6, 89, False),
        (90, AFTER, 7, 90, False),
        (90, AFTER, 8, 90, False),
        (None, AFTER, 6, 90, False),
        (90, None, 6, 90, False),
    ],
)
def test_expired_only_when_no_block_can_run_the_swap(
    monkeypatch, block, time, nonce, nonce_block, expired
):
    t = node(monkeypatch, block=block, time=time, nonce=nonce, nonce_block=nonce_block)
    assert asyncio.run(t.expired_unused()) is expired


def test_the_time_is_read_before_the_nonce(monkeypatch):
    reads = []
    t = node(monkeypatch, block=90, time=AFTER, nonce=6, nonce_block=90, reads=reads)
    assert asyncio.run(t.expired_unused())
    assert reads == ["time", "nonce"]


def test_another_chain_never_expires_a_swap(monkeypatch):
    t = node(monkeypatch, block=90, time=AFTER, nonce=6, nonce_block=90)
    t.client.get_chain_id = AsyncMock(return_value="other-chain")
    with pytest.raises(ValueError, match="chain"):
        asyncio.run(t.expired_unused())


@pytest.mark.parametrize("height", [True, -1, 0, 90.5, "090", "9_0"])
def test_a_coerced_status_height_is_not_proof_of_expiry(monkeypatch, height):
    t = node(monkeypatch, block=height, time=AFTER, nonce=6, nonce_block=90)
    assert not asyncio.run(t.expired_unused())


@pytest.mark.parametrize("time", ["2026-12-28", "2026-12-28T12:00:00", "2026-12-28T12:00:00.0"])
def test_a_status_without_an_explicit_time_zone_cannot_expire_a_swap(monkeypatch, time):
    t = node(monkeypatch, block=90, time=time, nonce=6, nonce_block=90)
    assert not asyncio.run(t.expired_unused())


def test_the_status_providing_the_clock_must_itself_match_the_chain(monkeypatch):
    t = node(monkeypatch, block=90, time=AFTER, nonce=6, nonce_block=90, network="another-chain")
    with pytest.raises(ValueError, match="chain"):
        asyncio.run(t.expired_unused())


@pytest.mark.parametrize("answer", ["-1", "true", "1.5", "07"])
def test_a_broken_nonce_is_no_evidence(monkeypatch, answer):
    t = node(monkeypatch, block=90, time=AFTER, nonce=answer, nonce_block=90)
    with pytest.raises(ValueError):
        asyncio.run(t.expired_unused())


@pytest.mark.parametrize(
    "fields",
    [
        {"value": None},
        {"value": "AA=="},
        {"value": "Ng==?"},
        {"info": "str"},
        {"height": 90.5},
        {"height": "9_0"},
    ],
)
def test_a_malformed_state_reply_cannot_expire_a_swap(monkeypatch, fields):
    t = node(monkeypatch, block=90, time=AFTER, nonce=6, nonce_block=90)
    reply = nonce_answer(6, height=90)
    reply["result"]["response"].update(fields)
    monkeypatch.setattr(
        "xian_dex_automation.submission.tr.abci_query_async", AsyncMock(return_value=reply)
    )
    with pytest.raises(ValueError):
        asyncio.run(t.expired_unused())


def test_an_untyped_absent_nonce_allows_expiry(monkeypatch):
    t = node(monkeypatch, block=90, time=AFTER, nonce=None, nonce_block=90)
    reply = nonce_answer(None, height=90)
    reply["result"]["response"].update(value="AA==", info="", height=90)
    monkeypatch.setattr(
        "xian_dex_automation.submission.tr.abci_query_async", AsyncMock(return_value=reply)
    )
    assert asyncio.run(t.expired_unused())


def test_recovery_keeps_the_same_signed_swap_until_the_clock_is_verified(tmp_path, monkeypatch):
    store = attempted(tmp_path)
    original = store.pending_execution()
    network = Network()

    @asynccontextmanager
    async def transport_for(prepared):
        assert prepared == original.prepared
        yield rpc

    network.transport = transport_for
    rpc = node(monkeypatch, block=90.5, time=AFTER, nonce=6, nonce_block=90)
    rpc.client.wait_for_tx = AsyncMock(side_effect=asyncio.TimeoutError)
    assert recover(store, monkeypatch, network, allow_broadcast=False)["status"] == "pending"

    reopened = AutomationStore(tmp_path / "state.sqlite3")
    assert reopened.pending_execution().prepared == original.prepared
    rpc = node(monkeypatch, block="90", time=AFTER, nonce=6, nonce_block=90)
    rpc.client.wait_for_tx = AsyncMock(side_effect=asyncio.TimeoutError)
    assert recover(reopened, monkeypatch, network, allow_broadcast=False)["status"] == "failed"
    assert reopened.pending_execution() is None


def test_an_expired_swap_ends_when_execution_is_disabled(tmp_path, monkeypatch):
    store = attempted(tmp_path)
    network = Network()
    assert recover(store, monkeypatch, network, allow_broadcast=False)["status"] == "pending"
    network.expired_unused = True
    result = recover(store, monkeypatch, network, allow_broadcast=False)
    assert result["status"] == "failed"
    assert result["details"]["error"] == "the deadline passed before the swap was executed"
    assert store.pending_execution() is None
    assert store.get_rule_state("r1").last_action_at is None
    assert not network.broadcasts


def test_an_expired_swap_is_still_sent_while_execution_is_enabled(tmp_path, monkeypatch):
    store = attempted(tmp_path)
    network = Network()
    network.expired_unused = True
    assert recover(store, monkeypatch, network)["status"] == "pending"
    assert len(network.broadcasts) == 1
