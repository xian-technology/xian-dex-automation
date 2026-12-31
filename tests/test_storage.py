from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction

from xian_dex_automation.rules import RuleRuntimeState
from xian_dex_automation.storage import AutomationStore


def test_rule_state_round_trip(tmp_path) -> None:
    store = AutomationStore(tmp_path / "automation.sqlite3")
    now = datetime.now(UTC)

    store.save_rule_state(
        "r1",
        RuleRuntimeState(
            baseline_price=Decimal("1.23"),
            last_action_at=now,
        ),
    )

    state = store.get_rule_state("r1")
    assert state.baseline_price == Decimal("1.23")
    assert state.last_action_at == now


def test_existing_decimal_baseline_and_cooldown_survive_upgrade(tmp_path):
    path = tmp_path / "automation.sqlite3"
    now = datetime.now(UTC)
    with sqlite3.connect(path) as old:
        old.execute("""create table rule_state (
            rule_id text primary key, baseline_price text, last_action_at text, updated_at text not null
        )""")
        old.execute(
            "insert into rule_state values ('r1', '1.23', ?, ?)", (now.isoformat(), now.isoformat())
        )
    assert AutomationStore(path).get_rule_state("r1") == RuleRuntimeState(Decimal("1.23"), now)


def test_older_worker_can_read_and_replace_new_baseline(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    store.save_rule_state("r1", RuleRuntimeState(Fraction(1, 3)))
    assert store.get_rule_state("r1").baseline_price == Fraction(1, 3)
    with store.connect() as old:
        price = old.execute(
            "select baseline_price from rule_state where rule_id = 'r1'"
        ).fetchone()[0]
        assert Decimal("0.333") < Decimal(price) < Decimal("0.334")
        old.execute("update rule_state set baseline_price = '1.23' where rule_id = 'r1'")
    assert store.get_rule_state("r1").baseline_price == Decimal("1.23")


def test_runs_and_cursor_round_trip(tmp_path) -> None:
    store = AutomationStore(tmp_path / "automation.sqlite3")

    store.append_run(
        rule_id="r1",
        status="dry_run",
        reason="price_move_threshold_reached",
        tx_hash=None,
        details={"pair_id": 1},
    )
    store.save_cursor("con_pairs:Sync", 42, generation=store.config_generation())

    assert store.get_cursor("con_pairs:Sync") == 42
    runs = store.list_runs()
    assert runs[0]["status"] == "dry_run"
    assert runs[0]["details"] == {"pair_id": 1}


def test_competing_watchers_cannot_move_cursor_backwards(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    other = AutomationStore(store.path)
    store.save_cursor("con_pairs:Sync", 42, generation=store.config_generation())
    other.save_cursor("con_pairs:Sync", 41, generation=other.config_generation())
    assert store.get_cursor("con_pairs:Sync") == 42
