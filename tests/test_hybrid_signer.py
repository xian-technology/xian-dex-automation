import pytest
from xian_py.hybrid import AccountTransitionDraft
from xian_py.wallet import Wallet


@pytest.fixture
def custody(tmp_path):
    legacy = Wallet()
    draft = AccountTransitionDraft("local-test", legacy.public_key, 0)
    path = tmp_path / "active.json"
    path.write_text(draft.export_backup("active", "backup test password"))
    return legacy, draft, path


def test_service_custody_uses_original_address(custody, monkeypatch):
    from xian_dex_automation.config import AutomationConfig
    from xian_dex_automation.dex import resolve_wallet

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


def test_strict_keeper_journal_reproduces_compact_submission(tmp_path, monkeypatch):
    from decimal import Decimal

    from xian_py.account_master import MasterAccountTransitionDraft
    from xian_py.transaction import create_tx, prepare_transaction

    from xian_dex_automation.config import AutomationConfig
    from xian_dex_automation.dex import resolve_wallet
    from xian_dex_automation.storage import AutomationStore
    from xian_dex_automation.submission import PreparedSwap

    draft = MasterAccountTransitionDraft.create("local-test")
    path = tmp_path / "active.json"
    path.write_text(draft.export_backup("active", "backup test password"))
    monkeypatch.setenv("XIAN_DEX_AUTOMATION_BACKUP_PASSWORD", "backup test password")
    config = AutomationConfig.model_validate(
        {"network": {"chain_id": "local-test"}, "wallet": {"active_backup_file": path}}
    )
    signer = resolve_wallet(config)
    payload = {
        "chain_id": "local-test",
        "sender": signer.public_key,
        "nonce": 4,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"amount": 1, "to": "b" * 64},
        "chi_supplied": 1234,
    }
    prepared = prepare_transaction(create_tx(payload, signer))
    store = AutomationStore(tmp_path / "state.sqlite3")
    store.begin_execution(
        rule_id="r1",
        prepared=PreparedSwap("http://localhost:26657", "local-test", prepared),
        next_baseline_price=Decimal(1),
        reason="test",
        details={},
    )
    resumed = AutomationStore(store.path).pending_execution().prepared.transaction
    assert resumed.submitted_bytes.startswith(b"XIAN\x01")
    assert resumed.submitted_bytes == prepared.submitted_bytes
    assert resumed.tx_hash == prepared.tx_hash
