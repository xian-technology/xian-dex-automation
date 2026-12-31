from __future__ import annotations

import decimal
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from xian_dex_automation.config import (
    AutomationConfig,
    SwapExactInActionConfig,
    load_config,
    normalize_config_paths,
    parse_config_text,
    save_config,
    write_private_file,
)
from xian_dex_automation.dex import install_contracting_decimal_context


def test_load_example_config() -> None:
    path = Path(__file__).resolve().parents[1] / "config.example.yaml"
    config = load_config(path)

    assert config.network.rpc_url == "http://127.0.0.1:26657"
    assert config.dex.router_contract == "con_dex"
    assert config.wallet.execute is False
    assert config.rules[0].action.amount_in == Decimal("1")
    assert config.database_path.is_absolute()


def test_normalize_config_paths_returns_normalized_copy(tmp_path: Path) -> None:
    config = AutomationConfig()
    config.wallet.private_key_file = Path("wallet.key")

    normalized = normalize_config_paths(
        config,
        config_path=tmp_path / "automation.yaml",
    )

    assert normalized is not config
    assert normalized.wallet is not config.wallet
    assert normalized.database_path == tmp_path / "state/xian-dex-automation.sqlite3"
    assert normalized.wallet.private_key_file == tmp_path / "wallet.key"
    assert config.database_path == Path("state/xian-dex-automation.sqlite3")
    assert config.wallet.private_key_file == Path("wallet.key")


def test_install_contracting_decimal_context_for_async_tasks() -> None:
    from xian_runtime_types.decimal import ContractingDecimal

    previous = decimal.getcontext().copy()
    try:
        decimal.setcontext(decimal.Context(prec=28))

        install_contracting_decimal_context()

        assert decimal.getcontext().prec > 28
        assert str(ContractingDecimal("9980.099711")) == "9980.099711"
    finally:
        decimal.setcontext(previous)


@pytest.mark.parametrize("value", ["0", "-1", "nan", True, "1e61", 2**512])
def test_min_price_must_be_a_positive_exact_amount(value) -> None:
    with pytest.raises(ValidationError):
        SwapExactInActionConfig(src="currency", amount_in="1", min_price=value)


def test_min_price_survives_saving_the_configuration_exactly(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    rule = """
rules:
  - id: r
    trigger: {pair_id: 1, threshold_bps: 100}
    action: {src: currency, amount_in: 3, min_price: 0.123456789012345678901234567891}
"""
    path.write_text(rule, encoding="utf-8")
    save_config(load_config(path), path)
    assert load_config(path).rules[0].action.minimum_at_min_price == Decimal(
        "0.370370367037037036703703703673"
    )


def test_the_minimum_from_min_price_rounds_up_to_a_contract_amount() -> None:
    action = SwapExactInActionConfig(src="currency", amount_in="0.5", min_price=f"1.{'0' * 29}1")
    assert action.minimum_at_min_price == Decimal(f"0.5{'0' * 28}1")


def test_strategy_vault_config_accepts_rules_inside_on_chain_envelope() -> None:
    config = AutomationConfig.model_validate(
        {
            "custody": {
                "mode": "strategy_vault",
                "strategy_vault": {
                    "contract": "con_my_strategy",
                    "keeper_address": "a" * 64,
                    "pair_id": 1,
                    "src": "currency",
                    "token_out": "con_token",
                    "max_trade_size": "5",
                    "total_spend_cap": "100",
                    "max_slippage_bps": 100,
                    "cooldown_seconds": 300,
                    "max_deadline_seconds": 300,
                },
            },
            "rules": [
                {
                    "id": "bounded",
                    "trigger": {
                        "pair_id": 1,
                        "threshold_bps": 100,
                        "cooldown_seconds": 300,
                    },
                    "action": {
                        "src": "currency",
                        "amount_in": "5",
                        "max_slippage_bps": 100,
                        "deadline_seconds": 300,
                    },
                }
            ],
        }
    )

    assert config.custody.strategy_vault is not None
    assert config.custody.strategy_vault.total_spend_cap == Decimal("100")


def test_strategy_vault_config_rejects_rules_outside_on_chain_envelope() -> None:
    payload = {
        "custody": {
            "mode": "strategy_vault",
            "strategy_vault": {
                "contract": "con_my_strategy",
                "keeper_address": "a" * 64,
                "pair_id": 1,
                "src": "currency",
                "token_out": "con_token",
                "max_trade_size": "5",
                "total_spend_cap": "100",
                "max_slippage_bps": 100,
                "cooldown_seconds": 300,
                "max_deadline_seconds": 300,
            },
        },
        "rules": [
            {
                "id": "unbounded",
                "trigger": {
                    "pair_id": 2,
                    "threshold_bps": 100,
                    "cooldown_seconds": 299,
                },
                "action": {
                    "src": "con_other",
                    "amount_in": "6",
                    "max_slippage_bps": 101,
                    "deadline_seconds": 301,
                    "recipient": "attacker",
                },
            }
        ],
    }

    with pytest.raises(ValidationError):
        AutomationConfig.model_validate(payload)


def test_unquoted_yaml_amount_keeps_all_source_digits(tmp_path):
    source = (Path(__file__).resolve().parents[1] / "config.example.yaml").read_text()
    source = source.replace('amount_in: "1"', "amount_in: 1.000000000000000000000000000001")
    config = parse_config_text(source, config_path=tmp_path / "automation.yaml")
    assert config.rules[0].action.amount_in == Decimal("1.000000000000000000000000000001")


@pytest.mark.parametrize("other_pair, enabled", [(1, True), (2, True), (2, False)])
def test_configuration_rejects_duplicate_rule_identity(other_pair, enabled):
    rule = {
        "id": "shared-state",
        "trigger": {"pair_id": 1, "threshold_bps": 100},
        "action": {"src": "currency", "amount_in": "1"},
    }
    other = {
        **rule,
        "enabled": enabled,
        "trigger": {"pair_id": other_pair, "threshold_bps": 200},
    }

    with pytest.raises(ValidationError, match="rule ids must be unique"):
        AutomationConfig.model_validate({"rules": [rule, other]})


def test_distinct_rule_identities_keep_independent_market_state():
    config = AutomationConfig.model_validate(
        {
            "rules": [
                {
                    "id": identifier,
                    "trigger": {"pair_id": pair, "threshold_bps": 100},
                    "action": {"src": "currency", "amount_in": "1"},
                }
                for identifier, pair in [("first", 1), ("second", 2)]
            ]
        }
    )
    assert [(rule.id, rule.trigger.pair_id) for rule in config.rules] == [
        ("first", 1),
        ("second", 2),
    ]


def test_a_failed_write_keeps_the_previous_file_and_leaves_no_copy(tmp_path, monkeypatch):
    target = tmp_path / "keys" / "bot" / "wallet.key"
    write_private_file(target, "first\n")

    def full_disk(_descriptor):
        raise OSError("no space left on device")

    monkeypatch.setattr("os.fsync", full_disk)
    with pytest.raises(OSError, match="no space"):
        write_private_file(target, "second\n")
    assert target.read_text() == "first\n"
    assert list(target.parent.iterdir()) == [target]


TYPOS = {
    "min_prise: '0.95'": "rules.0.action.min_prise",
    "cooldown: 300": "rules.0.trigger.cooldown",
    "disabled: true": "rules.0.disabled",
    "privat_key: 5eed": "wallet.privat_key",
    "recipent: abc": "wallet.recipent",
    "rule: []": "rule",
}


@pytest.mark.parametrize("typo", TYPOS)
def test_a_misspelled_setting_is_refused_instead_of_ignored(tmp_path, typo):
    name, value = typo.split(": ")
    config = {
        "wallet": {},
        "rules": [
            {
                "id": "r1",
                "trigger": {"pair_id": 1, "threshold_bps": 100},
                "action": {"src": "currency", "amount_in": 1, "min_price": "0.9"},
            }
        ],
    }
    target = config
    *path, _ = TYPOS[typo].split(".")
    for part in path:
        target = target[int(part) if part.isdigit() else part]
    target[name] = value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(ValidationError) as refused:
        load_config(path)

    assert TYPOS[typo] in str(refused.value)
    # The value may be a key pasted into the wrong place.
    assert "5eed" not in str(refused.value)


@pytest.mark.parametrize("url", ["", "127.0.0.1:26657", "ws://127.0.0.1:26657"])
def test_the_node_address_must_be_a_url(tmp_path, url):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"network": {"rpc_url": url}}), encoding="utf-8")
    with pytest.raises(ValidationError, match="network.rpc_url"):
        load_config(path)
