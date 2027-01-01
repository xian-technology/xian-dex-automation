import asyncio
from unittest.mock import AsyncMock

import pytest
from xian_py import XianAsync
from xian_py.account import AccountWallet
from xian_py.exception import AccountError
from xian_py.hybrid import AccountTransitionDraft
from xian_py.wallet import Wallet

from xian_dex_automation.config import AutomationConfig
from xian_dex_automation.dex import ContractCallPlan, DexClient, resolve_wallet
from xian_dex_automation.storage import AutomationStore


@pytest.fixture
def custody(tmp_path):
    legacy = Wallet()
    draft = AccountTransitionDraft("local-test", legacy.public_key, 0)
    path = tmp_path / "active.json"
    path.write_text(draft.export_backup("active", "backup test password"))
    return legacy, draft, path


def test_service_custody_uses_original_address(custody, monkeypatch):
    legacy, draft, path = custody
    monkeypatch.setenv("TEST_BACKUP_PASSWORD", "backup test password")
    config = AutomationConfig.model_validate(
        {
            "network": {"chain_id": "local-test"},
            "wallet": {"active_backup_file": path, "backup_password_env": "TEST_BACKUP_PASSWORD"},
        }
    )
    assert resolve_wallet(config).public_key == legacy.public_key
    monkeypatch.setenv(config.wallet.private_key_env, legacy.private_key)
    with pytest.raises(ValueError, match="exactly one"):
        resolve_wallet(config)


@pytest.fixture
def keeper(tmp_path, monkeypatch):
    """A keeper with an account made for it."""
    account = AccountWallet.generate()
    path = tmp_path / "active.json"
    path.write_text(account.on_chain("local-test").export_active_backup("backup test password"))
    monkeypatch.setenv("XIAN_DEX_AUTOMATION_BACKUP_PASSWORD", "backup test password")
    config = AutomationConfig.model_validate(
        {"network": {"chain_id": "local-test"}, "wallet": {"active_backup_file": path}}
    )
    return account, DexClient(config)


def prepare(dex, record, monkeypatch):
    simulation = {
        "status": 0, "chi_used": 1000, "max_tx_chi": 200_000,
        "tx_fee_mode": "paid_metered", "chi_rate": "500", "estimated_fee": "2",
    }
    estimate = {"estimated": 1000, "simulation": simulation}
    policy = {"version": 2, "transition_chi": 4096}

    async def get_state(_client, _contract, name, *_keys):
        return policy if name == "policy" else record

    monkeypatch.setattr(XianAsync, "get_state", get_state)
    monkeypatch.setattr(XianAsync, "get_chain_id", AsyncMock(return_value="local-test"))
    monkeypatch.setattr(XianAsync, "estimate_chi", AsyncMock(return_value=estimate))
    monkeypatch.setattr("xian_py.transaction.get_nonce_async", AsyncMock(return_value=4))

    async def sign():
        async with dex:
            plan = ContractCallPlan("currency", "transfer", {"amount": 1, "to": "b" * 64})
            return await dex.prepare_call_plan(plan)

    return asyncio.run(sign())


@pytest.mark.parametrize("known,form", [(False, b"XIAN\x02"), (True, b"XIAN\x01")])
def test_the_journal_reproduces_what_a_strict_keeper_signed(
    tmp_path, monkeypatch, keeper, known, form
):
    account, dex = keeper
    swap = prepare(dex, account.public_record if known else None, monkeypatch)
    prepared = swap.transaction
    store = AutomationStore(tmp_path / "state.sqlite3")
    store.begin_execution(rule_id="r1", prepared=swap, reason="test", details={})
    resumed = AutomationStore(store.path).pending_execution().prepared.transaction
    assert resumed.submitted_bytes.startswith(form)
    assert resumed.submitted_bytes == prepared.submitted_bytes
    assert resumed.tx_hash == prepared.tx_hash


def test_a_keeper_whose_keys_were_replaced_signs_nothing(monkeypatch, keeper):
    with pytest.raises(AccountError):
        prepare(keeper[1], AccountWallet.generate().public_record, monkeypatch)
