from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from contracting.local import ContractingClient
from xian_runtime_types.time import Datetime

ROOT = Path(__file__).resolve().parents[1]
VAULT_PATH = ROOT / "contracts" / "con_dex_strategy_vault.py"

TOKEN_CODE = """
balances = Hash(default_value=0)
approvals = Hash(default_value=0)
sender_fee = Hash(default_value=0)

@construct
def seed():
    balances[ctx.caller] = 1000000

@export
def balance_of(address: str):
    return balances[address]

@export
def transfer(amount: decimal, to: str):
    assert amount > 0
    assert balances[ctx.caller] >= amount
    balances[ctx.caller] -= amount + sender_fee[ctx.caller]
    balances[to] += amount

@export
def approve(amount: decimal, to: str):
    assert amount >= 0
    approvals[ctx.caller, to] = amount

@export
def transfer_from(amount: decimal, to: str, main_account: str):
    assert amount > 0
    assert approvals[main_account, ctx.caller] >= amount
    assert balances[main_account] >= amount
    approvals[main_account, ctx.caller] -= amount
    balances[main_account] -= amount + sender_fee[main_account]
    balances[to] += amount

@export
def mint(amount: decimal, to: str):
    balances[to] += amount
"""

PAIRS_CODE = """
pairs = Hash()

@construct
def seed():
    pairs[1, "token0"] = "currency"
    pairs[1, "token1"] = "con_output"

@export
def get_pair_tokens(pair: int):
    return pairs[pair, "token0"], pairs[pair, "token1"]
"""

DEX_CODE = """
precision = Variable(default_value=30)

@export
def getAmountsOut(amountIn: decimal, src: str, path: list):
    assert src == "currency"
    assert path == [1]
    amountIn = quantize(amountIn, precision.get(), "floor")
    return [amountIn, amountIn * 2]

@export
def swapExactTokenForToken(
    amountIn: decimal,
    amountOutMin: decimal,
    pair: int,
    src: str,
    to: str,
    deadline: datetime.datetime,
):
    assert now < deadline
    assert pair == 1
    assert src == "currency"
    amountIn = quantize(amountIn, precision.get(), "floor")
    output = amountIn * 2
    assert output >= amountOutMin
    importlib.import_module(src).transfer_from(amountIn, ctx.this, ctx.caller)
    importlib.import_module("con_output").mint(output, to)
    return output
"""


class TestStrategyVaultContract(unittest.TestCase):
    def setUp(self) -> None:
        self._storage_home = tempfile.TemporaryDirectory()
        self.client = ContractingClient(storage_home=Path(self._storage_home.name))
        self.client.flush()
        self.client.submit(TOKEN_CODE, name="currency")
        self.client.submit(TOKEN_CODE, name="con_output")
        self.client.submit(PAIRS_CODE, name="con_pairs")
        self.client.submit(DEX_CODE, name="con_dex")
        self.owner = "sys"
        self.keeper = "a" * 64
        with VAULT_PATH.open() as contract_file:
            self.client.submit(
                contract_file.read(),
                name="con_strategy",
                constructor_args={
                    "keeper": self.keeper,
                    "pair": 1,
                    "src": "currency",
                    "token_out": "con_output",
                    "max_trade_size": 100,
                    "total_spend_cap": 150,
                    "max_slippage_bps": 100,
                    "cooldown_seconds": 300,
                    "max_deadline_seconds": 300,
                },
            )
        self.currency = self.client.get_contract_proxy("currency")
        self.output = self.client.get_contract_proxy("con_output")
        self.vault = self.client.get_contract_proxy("con_strategy")
        self.currency.approve(amount=1000, to="con_strategy", signer=self.owner)
        self.vault.deposit(token="currency", amount=1000, signer=self.owner)
        self.vault.set_paused(value=False, signer=self.owner)
        self.now = Datetime(2026, 1, 1, 12, 0, 0)

    def tearDown(self) -> None:
        try:
            self.client.flush()
        finally:
            self.client.raw_driver._store.close()
            self._storage_home.cleanup()

    def execute(self, *, amount_in=100, amount_out_min=198, minute=0, deadline_minute=4):
        return self.vault.execute_swap(
            amount_in=amount_in,
            amount_out_min=amount_out_min,
            deadline=Datetime(2026, 1, 1, 12, deadline_minute, 0),
            signer=self.keeper,
            environment={"now": Datetime(2026, 1, 1, 12, minute, 0)},
        )

    def test_keeper_executes_with_output_retained_and_budget_recorded(self) -> None:
        output = self.execute()

        self.assertEqual(output, 200)
        self.assertEqual(
            self.output.balance_of(address="con_strategy", signer=self.owner),
            200,
        )
        strategy = self.vault.get_strategy(signer=self.owner)
        self.assertEqual(strategy["spent_total"], 100)
        self.assertEqual(strategy["action"], "swap_exact_in")
        self.assertFalse(strategy["paused"])

    def test_spend_and_approval_follow_the_quoted_source_precision(self) -> None:
        self.client.raw_driver.set("con_dex.precision", 0)
        with self.assertRaisesRegex(AssertionError, "INVALID_QUOTE"):
            self.execute(amount_in=Decimal("0.99"), amount_out_min=1)
        self.assertEqual(self.vault.get_strategy()["spent_total"], 0)
        self.assertEqual(self.execute(amount_in=Decimal("2.99"), amount_out_min=4), 4)
        self.assertEqual(self.currency.balance_of(address="con_strategy"), 998)
        self.assertEqual(self.vault.get_strategy()["spent_total"], 2)
        self.assertEqual(self.currency.approvals["con_strategy", "con_dex"], 0)

    def test_sender_fees_cannot_exceed_the_trade_cap(self) -> None:
        self.client.raw_driver.set("currency.sender_fee:con_strategy", 1)
        with self.assertRaisesRegex(AssertionError, "EXCESSIVE_DEBIT"):
            self.execute()
        self.assertEqual(self.currency.balance_of(address="con_strategy"), 1000)
        self.assertEqual(self.output.balance_of(address="con_strategy"), 0)
        self.assertEqual(self.vault.get_strategy()["spent_total"], 0)
        self.assertIsNone(self.vault.get_strategy()["last_execution"])

    def test_sender_fees_cannot_overcharge_the_owner(self) -> None:
        self.client.raw_driver.set("currency.sender_fee:" + self.owner, 1)
        self.currency.approve(amount=100, to="con_strategy", signer=self.owner)
        with self.assertRaisesRegex(AssertionError, "EXCESSIVE_DEBIT"):
            self.vault.deposit(token="currency", amount=100, signer=self.owner)
        self.assertEqual(self.currency.balance_of(address="con_strategy"), 1000)
        self.assertEqual(self.currency.balance_of(address=self.owner), 999000)
        self.assertEqual(self.currency.approvals[self.owner, "con_strategy"], 100)

    def test_sender_fees_cannot_overcharge_the_vault_on_withdrawal(self) -> None:
        self.client.raw_driver.set("currency.sender_fee:con_strategy", 1)
        with self.assertRaisesRegex(AssertionError, "EXCESSIVE_DEBIT"):
            self.vault.withdraw(token="currency", amount=100, signer=self.owner)
        self.assertEqual(self.currency.balance_of(address="con_strategy"), 1000)
        self.assertEqual(self.currency.balance_of(address=self.owner), 999000)

    def test_keeper_authority_pause_and_owner_only_withdrawal(self) -> None:
        with self.assertRaises(AssertionError):
            self.vault.execute_swap(
                amount_in=10,
                amount_out_min=Decimal("19.8"),
                deadline=Datetime(2026, 1, 1, 12, 4, 0),
                signer="attacker",
                environment={"now": self.now},
            )
        with self.assertRaises(AssertionError):
            self.vault.withdraw(token="currency", amount=1, signer=self.keeper)

        self.vault.set_paused(value=True, signer=self.keeper)
        with self.assertRaises(AssertionError):
            self.vault.set_paused(value=False, signer=self.keeper)
        self.vault.withdraw(token="currency", amount=25, signer=self.owner)
        self.assertEqual(
            self.currency.balance_of(address=self.owner, signer=self.owner),
            999025,
        )

    def test_slippage_cannot_round_a_two_unit_quote_down_to_one(self) -> None:
        # A one-unit loss on two output units is 50%, beyond the vault's 1% cap.
        unit = Decimal("1e-30")
        quote = Decimal("2e-30")
        with self.assertRaisesRegex(AssertionError, "SLIPPAGE_EXCEEDED"):
            self.execute(amount_in=unit, amount_out_min=unit)
        self.assertEqual(self.vault.get_strategy()["spent_total"], 0)
        self.assertEqual(self.execute(amount_in=unit, amount_out_min=quote), quote)

    def test_slippage_trade_deadline_cooldown_and_total_caps_are_enforced(self) -> None:
        with self.assertRaises(AssertionError):
            self.execute(amount_out_min=197)
        with self.assertRaises(AssertionError):
            self.execute(amount_in=101, amount_out_min=200)
        with self.assertRaises(AssertionError):
            self.execute(deadline_minute=6)

        self.execute()
        with self.assertRaises(AssertionError):
            self.execute(amount_in=10, amount_out_min=Decimal("19.8"), minute=1)
        with self.assertRaises(AssertionError):
            self.execute(
                amount_in=51,
                amount_out_min=Decimal("100.98"),
                minute=5,
                deadline_minute=9,
            )

    def test_limits_can_only_tighten_and_keeper_change_pauses(self) -> None:
        with self.assertRaises(AssertionError):
            self.vault.tighten_limits(
                max_trade_size=101,
                total_spend_cap=150,
                max_slippage_bps=100,
                cooldown_seconds=300,
                max_deadline_seconds=300,
                signer=self.owner,
            )

        strategy = self.vault.tighten_limits(
            max_trade_size=50,
            total_spend_cap=100,
            max_slippage_bps=50,
            cooldown_seconds=600,
            max_deadline_seconds=120,
            signer=self.owner,
        )
        self.assertEqual(strategy["max_trade_size"], 50)
        self.assertTrue(strategy["paused"])

        new_keeper = "b" * 64
        self.vault.set_keeper(keeper=new_keeper, signer=self.owner)
        self.assertEqual(
            self.vault.get_strategy(signer=self.owner)["keeper"],
            new_keeper,
        )
        self.assertTrue(self.vault.get_strategy(signer=self.owner)["paused"])

    def test_blank_keeper_cannot_pause_or_disable_an_active_strategy(self) -> None:
        with self.assertRaisesRegex(AssertionError, "INVALID_KEEPER"):
            self.vault.set_keeper(keeper=" \t", signer=self.owner)
        strategy = self.vault.get_strategy(signer=self.owner)
        self.assertEqual(strategy["keeper"], self.keeper)
        self.assertFalse(strategy["paused"])
        self.assertEqual(self.execute(), 200)

    def test_constructor_rejects_a_blank_keeper(self) -> None:
        with self.assertRaisesRegex(AssertionError, "INVALID_KEEPER"):
            self.client.submit(
                VAULT_PATH.read_text(),
                name="con_blank_keeper",
                constructor_args={
                    "keeper": " \t",
                    "pair": 1,
                    "src": "currency",
                    "token_out": "con_output",
                    "max_trade_size": 1,
                    "total_spend_cap": 10,
                },
            )

    def test_constructor_rejects_tokens_outside_the_allowed_pair(self) -> None:
        with VAULT_PATH.open() as contract_file:
            with self.assertRaises(AssertionError):
                self.client.submit(
                    contract_file.read(),
                    name="con_invalid_strategy",
                    constructor_args={
                        "keeper": self.keeper,
                        "pair": 1,
                        "src": "currency",
                        "token_out": "con_not_in_pair",
                        "max_trade_size": 1,
                        "total_spend_cap": 10,
                    },
                )


if __name__ == "__main__":
    unittest.main()
