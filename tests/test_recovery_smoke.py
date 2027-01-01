import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/recovery_smoke.py"
SPEC = importlib.util.spec_from_file_location("recovery_smoke", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


def test_submission_diagnostic_distinguishes_rejection_without_dumping_journal():
    run = {
        "status": "failed",
        "reason": "submission_failed",
        "tx_hash": "not-needed",
        "details": {
            "error": "TransactionException: Transaction sender has too few chi for this transaction",
            "private_key": "secret-wallet-key",
            "tx_json": '{"payload":"secret-signed-payload"}',
        },
    }
    with pytest.raises(RuntimeError) as failure:
        smoke.require_submitted(run, "independent rule did not submit")
    message = str(failure.value)
    summary = json.loads(message.split(": ", 1)[1])
    assert summary == {
        "status": "failed",
        "reason": "submission_failed",
        "error": run["details"]["error"],
    }
    assert "secret-wallet-key" not in message
    assert "secret-signed-payload" not in message


def test_submission_diagnostic_redacts_long_hex_and_accepts_success():
    key = "ab" * 32
    with pytest.raises(RuntimeError) as failure:
        smoke.require_submitted(
            {"status": "failed", "reason": "submission_failed", "details": {"error": key}},
            "follow-up failed",
        )
    assert key not in str(failure.value)
    assert "redacted" in str(failure.value)
    smoke.require_submitted({"status": "submitted"}, "must not fail")


@pytest.fixture
def validators(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    state = SimpleNamespace(balances=["10"] * 5, calls=[], wrong_receipt=None, divergent=False)

    class Client:
        def __init__(self, url, **kwargs):
            self.node = int(url)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def wait_for_tx(self, tx_hash, **kwargs):
            await asyncio.sleep(0)
            state.calls.append(("receipt", self.node, tx_hash))
            if tx_hash == "followup":
                state.balances[self.node] = "8" if state.divergent and self.node == 4 else "9"
            result = SimpleNamespace(tx_hash=tx_hash, success=tx_hash != "revert")
            if state.wrong_receipt is not None and self.node == 4 and tx_hash == "followup":
                setattr(result, *state.wrong_receipt)
            return result

        async def get_node_status(self):
            return SimpleNamespace(latest_block_height=409)

        async def get_state(self, *args):
            state.calls.append(("balance", self.node))
            return state.balances[self.node]

    monkeypatch.setattr(smoke, "XianAsync", Client)
    monkeypatch.setattr(smoke, "Wallet", lambda key: SimpleNamespace(public_key="public-test-key"))
    settings = {
        "rpc_urls": list(map(str, range(5))),
        "chain_id": "local-test",
        "token_in": "con_token",
        "private_key": "never-used",
    }
    return settings, state


def test_run_waits_for_revert_and_followup_on_every_validator(monkeypatch, tmp_path, validators):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    settings, state = validators
    config = SimpleNamespace(database_path=tmp_path / "fresh", network=SimpleNamespace(rpc_url="0"))
    store = SimpleNamespace(list_runs=lambda: [None] * 8)
    monkeypatch.setattr(smoke, "make_config", lambda settings: config)
    monkeypatch.setattr(smoke, "AutomationStore", lambda path: store)

    class Dex:
        def __init__(self, config):
            self.client = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def contract(self, name):
            return self

        async def send(self, *args, **kwargs):
            return SimpleNamespace(receipt=SimpleNamespace(success=True))

    settings["router"] = "con_router"
    monkeypatch.setattr(smoke, "DexClient", Dex)
    monkeypatch.setattr(smoke, "concurrent_evaluations", AsyncMock(return_value="concurrent"))
    monkeypatch.setattr(
        smoke, "crash_and_reload", AsyncMock(return_value=(config, "crash", "other"))
    )
    monkeypatch.setattr(
        smoke, "missing_receipt_then_independent", AsyncMock(return_value=(config, {}))
    )

    async def submit_pair(*args):
        # Both transactions exist, but only the first validator has applied the
        # followup so far. Reading after just the revert yields a false mismatch.
        state.calls.clear()
        state.balances[0] = "9"
        return "revert", "followup"

    monkeypatch.setattr(smoke, "reverted_then_followup", submit_pair)
    result = asyncio.run(smoke.run(settings, tmp_path / "settings.json"))
    assert result["ok"] is True
    first_balance = next(i for i, call in enumerate(state.calls) if call[0] == "balance")
    assert set(state.calls[:first_balance]) == {
        ("receipt", node, tx_hash) for node in range(5) for tx_hash in ("revert", "followup")
    }
    assert len([call for call in state.calls if call[0] == "balance"]) == 5


@pytest.mark.parametrize("wrong_receipt", [("tx_hash", "wrong-hash"), ("success", False)])
def test_receipt_mismatch_fails_before_any_balance_read(validators, wrong_receipt):
    import asyncio

    settings, state = validators
    state.wrong_receipt = wrong_receipt
    with pytest.raises(RuntimeError, match="validators disagree on transaction outcome"):
        asyncio.run(smoke.verify_nodes(settings, [("revert", False), ("followup", True)]))
    assert not any(call[0] == "balance" for call in state.calls)


def test_completed_batch_still_rejects_real_balance_mismatch(validators):
    import asyncio

    settings, state = validators
    state.divergent = True
    with pytest.raises(RuntimeError, match="validator token balances diverged") as failure:
        asyncio.run(smoke.verify_nodes(settings, [("revert", False), ("followup", True)]))
    details = json.loads(str(failure.value).split(": ", 1)[1])
    assert len(details) == 5
    assert details[4]["node_index"] == 4
    assert details[4]["height_before"] == details[4]["height_after"] == 409
    assert details[4]["receipts"] == [
        {"tx_hash": "revert", "success": False},
        {"tx_hash": "followup", "success": True},
    ]
    assert "never-used" not in str(failure.value)
    assert len([call for call in state.calls if call[0] == "balance"]) == 5


def test_revert_probe_signs_a_swap_that_only_the_chain_refuses(monkeypatch):
    import asyncio
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from xian_py import Wallet

    from xian_dex_automation.config import AutomationConfig
    from xian_dex_automation.dex import ContractCallPlan, DexClient

    async def estimate_chi(contract, function, kwargs):
        refused = kwargs["amountOutMin"] > 1
        simulation = {"status": int(refused), "result": "INSUFFICIENT_OUTPUT_AMOUNT"}
        return {"estimated": 900, "simulation": simulation}

    async def build(self, snapshot, action, *, amount_out_min):
        return ContractCallPlan("con_dex", "swap", {"amountOutMin": amount_out_min})

    async def connect(self):
        wallet = Wallet("1" * 64)
        self.wallet_address = wallet.public_key
        self._client = SimpleNamespace(
            wallet=wallet,
            node_url="http://127.0.0.1:26657",
            session=object(),
            get_chain_id=AsyncMock(return_value="xian-local"),
            estimate_chi=estimate_chi,
            get_fee_policy=AsyncMock(return_value={
                "tx_fee_mode": "paid_metered", "max_tx_chi": 200_000, "chi_rate": 500,
            }),
        )
        return self

    monkeypatch.setattr(DexClient, "__aenter__", connect)
    monkeypatch.setattr(DexClient, "__aexit__", AsyncMock(return_value=None))
    monkeypatch.setattr(DexClient, "get_pair_snapshot", AsyncMock())
    monkeypatch.setattr(DexClient, "build_swap_exact_in_call", build)
    monkeypatch.setattr("xian_py.transaction.get_nonce_async", AsyncMock(return_value=7))
    rule = SimpleNamespace(trigger=SimpleNamespace(pair_id=1), action=None)
    config = SimpleNamespace(network=AutomationConfig().network, rules=[rule])

    for revert in (True, False):
        _, prepared = asyncio.run(smoke.prepare_probe(config, revert=revert))
        signed = json.loads(prepared.transaction.json_bytes)["payload"]["kwargs"]
        assert (Decimal(signed["amountOutMin"]["__fixed__"]) > 1) is revert
