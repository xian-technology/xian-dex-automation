# xian-dex-automation

[![CI](https://github.com/xian-technology/xian-dex-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/xian-technology/xian-dex-automation/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`xian-dex-automation` trades on the Xian DEX by fixed rules. It watches the DEX for
price changes, checks your rules, and swaps from a wallet that exists only for this
purpose. It comes with an admin API and a built-in admin page.

It starts in dry-run mode: rules are evaluated and logged, but nothing is traded until
you turn execution on. The [user
guide](https://docs.xian.technology/tools/xian-dex-automation) explains the safety model.

Choose the right project:

| Project | For |
| --- | --- |
| `xian-dex-automation` | predictable trades by explicit rules |
| [`xian-dex`](https://github.com/xian-technology/xian-dex) | people who trade and provide liquidity in the SnakX web app |
| [`xian-intentkit`](https://github.com/xian-technology/xian-intentkit) | agents where an AI model decides what to do |

## Overview

```mermaid
flowchart LR
  Node["Xian node"] --> Events["DEX pair events"]
  Events --> Worker["Event worker"]
  Worker --> Rules["Rule evaluator"]
  Rules --> DryRun["Dry-run log"]
  Rules -->|when enabled| Wallet["Automation wallet"]
  Wallet --> Custody{"Custody mode"}
  Custody -->|direct| DEX["con_dex trade"]
  Custody -->|bounded| Vault["Strategy vault"]
  Vault --> DEX
  API["Admin API"] --> Rules
  UI["Admin page"] --> API
  Storage["SQLite state"] --> Worker
  Worker --> Storage
```

There are two ways to hold the funds. Both start in dry-run mode.

| Custody mode | What limits a loss |
| --- | --- |
| `direct_wallet` | the balance of the automation wallet. Fund it with a small budget. |
| `strategy_vault` | a contract you own holds the budget. The service can only trigger one fixed kind of swap, within limits the chain enforces: pair, direction, size, total spend, slippage, cooldown and deadline. |

## Quick Start

You need Python 3.14, [`uv`](https://docs.astral.sh/uv/), and the RPC URL of a node that
runs the DEX contracts. The event worker also needs a node with BDS, the indexed event
history.

```bash
uv sync --extra dev
cp config.example.yaml config.yaml
export XIAN_DEX_AUTOMATION_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

Set `network.rpc_url` in `config.yaml`, then check the file:

```bash
uv run xian-dex-automation validate-config --config config.yaml
```

Start the API with its admin page:

```bash
uv run xian-dex-automation serve --config config.yaml --host 127.0.0.1 --port 8787
```

Open `http://127.0.0.1:8787` and enter the admin token. For access over IPv6 loopback
only, use `--host ::1` and open `http://[::1]:8787`.

Start the worker, which follows the chain:

```bash
uv run xian-dex-automation run-worker --config config.yaml
```

For local testing, run both in one process:

```bash
uv run xian-dex-automation serve --config config.yaml --host 127.0.0.1 --port 8787 --with-worker
```

## Turning On Execution

Run in dry-run mode until the rules do what you expect. Then give the service its own
signer, in one of these ways:

- set `XIAN_DEX_AUTOMATION_PRIVATE_KEY`
- set `wallet.private_key_file` in `config.yaml`
- set `XIAN_DEX_AUTOMATION_PRIVATE_KEY_FILE` to the path of a key file
- generate or import a key in the admin page, which writes the configured key file
- set `wallet.active_backup_file` for a
  [hybrid Xian account](docs/OPERATIONS.md#hybrid-xian-accounts)

Set `wallet.execute: true` in `config.yaml` or in the admin page.

Every key change turns execution off again, so a new wallet always starts in dry-run mode.
Replacing a key moves no funds: the previous key stays beside the key file as
`<name>.<UTC time>`. The key file's path cannot be changed over HTTP.

For a strategy vault, set `custody.mode: strategy_vault` and copy the exact limits of the
deployed contract into `custody.strategy_vault`. Rules outside those limits are rejected.
The service calls the vault's `execute_swap` and cannot choose who receives the output.
[docs/WALLET_MODEL.md](docs/WALLET_MODEL.md) has the deployment commands.

## Rules

Each rule has a unique ID, a trigger and an action.
[config.example.yaml](config.example.yaml) shows the full shape.

- **Trigger `price_move`** stores the first price it sees as the baseline and fires when
  the pair price moves by at least `threshold_bps` in the configured direction.
  The worker compares exact reserve ratios, including after a restart. Existing
  decimal baselines keep their saved values until replaced.
  After a dry-run action, the current price
  becomes the baseline. After a confirmed swap, the next observed price does, so a swap's
  own price impact cannot trigger the rule again.
- **Action `swap_exact_in`** quotes the input, applies `max_slippage_bps` and calls
  `con_dex.swapExactTokenForToken`. The quote uses the source token's precision, and the
  minimum output rounds up at 30 decimal places. If the input or the quoted output rounds
  to zero, the run fails without changing the baseline or starting the cooldown.
- **`min_price`** is optional, and you should set it. It is the fewest output tokens per
  source token that the rule accepts, after the pool fee and price impact. Below it, the
  rule skips with `below_min_price` and stays armed. The limit is part of the signed
  minimum output, so the swap also reverts if the price falls before it runs. The
  worker multiplies the configured input by `min_price` exactly and rounds the
  result up to 30 decimal places. A minimum above every possible quote keeps
  the rule armed.

Without `min_price`, somebody can move the pool price on purpose to trigger the rule and
trade against it. The trigger, the quote and `max_slippage_bps` all use the pool's current
price, so none of them prevents that. The larger `amount_in` is compared with the pool,
the more such an attack pays.

Baselines, cooldowns and recovery holds belong to the rule ID, so duplicate IDs are
rejected.

The worker simulates each swap and adds up to 10 chi to cover reserve changes.
It clips this margin to the chain's transaction cap. An older response without
a fee quote triggers a committed policy read before signing.

## What Happens After an Interruption

- The worker saves the exact signed transaction before it sends it. After a crash it looks
  that transaction up, and may send the same bytes again. It never signs a replacement.
- Only one swap can be pending at a time, across all rules.
- If the outcome cannot be found, only the affected rule stops. A missing receipt never
  counts as success or failure.
- With execution disabled, expiry requires a block time with its time zone and a
  valid height on the saved chain, plus an unused nonce at that height or later.
- Do not delete the database to resume trading: the original transaction may have run.
- Use one signer and one database, on a local disk, per service.

[docs/OPERATIONS.md](docs/OPERATIONS.md) has the full recovery rules, live configuration
changes, credential selection and logs.

## API

`GET /` and `GET /health` are public. Every other route needs
`Authorization: Bearer <token>`.

| Route | Purpose |
| --- | --- |
| `GET /` | admin page |
| `GET /health` | health, configuration status and worker errors |
| `GET /rules` | list the rules |
| `PUT /rules/{rule_id}`, `DELETE /rules/{rule_id}` | change or remove a rule |
| `POST /evaluate/{pair_id}` | evaluate the matching rules once; in dry-run mode it only records the result |
| `GET /runs` | past and pending runs, with transaction hashes |
| `GET /wallet`, `PATCH /wallet` | read or change the wallet settings |
| `POST /wallet/generate`, `POST /wallet/import` | create or import the service key |
| `GET /custody` | the configured custody limits |
| `GET /config.yaml`, `PUT /config.yaml` | read or replace the configuration |

Rejected and failed transactions appear as failed runs, with their hash when there is one.
They leave the rule's baseline and cooldown unchanged.

## Principles

- **Rules, not judgement.** The service evaluates explicit rules. There is no learned
  policy and no agent loop.
- **Dry run by default.** Execution is opt-in.
- **A wallet of its own.** Browser wallets need a person for every transaction, so
  unattended trading uses a dedicated signer.
- **Clear custody limits.** The wallet balance limits direct mode; the contract limits
  vault mode.
- **Local by default.** The API binds to `127.0.0.1` and never returns private keys. It
  refuses other addresses unless `XIAN_DEX_AUTOMATION_ADMIN_TOKEN` is set.
- **Separate from the DEX.** `xian-dex` owns the contracts and the web app; this repo owns
  automation.

## Key Directories

- `src/xian_dex_automation/` — the service
  - `cli.py` — the commands `validate-config`, `serve` and `run-worker`
  - `service.py` — API, admin endpoints and the admin page
  - `worker.py`, `rules.py` — event loop, triggers and actions
  - `dex.py` — DEX reads, quotes and swap preparation
  - `execution.py`, `submission.py` — recovery and broadcasting
  - `storage.py` — SQLite state: rules, runs, baselines and wallet metadata
  - `config.py`, `configuration.py`, `credentials.py` — settings, live changes and signer
    selection
- `contracts/` — source and deployment notes of the strategy vault
- `scripts/` — vault bootstrap for a localnet (dry run by default) and the recovery test
- `state/` — local SQLite state
- `tests/` — unit, page and optional live-node tests
- `docs/` — architecture, wallet model and operations

## Validation

```bash
uv run --extra dev ruff check .
uv run --extra dev pytest
uv run --extra dev python -m compileall src tests
```

CI runs the same checks. Two tests need a node and run only on request.

Against a node with the DEX contracts and a pair that has liquidity:

```bash
XIAN_DEX_AUTOMATION_LIVE_RPC_URL=http://127.0.0.1:26657 \
XIAN_DEX_AUTOMATION_LIVE_PAIR_ID=1 \
uv run --extra dev pytest tests/test_live_node.py -q
```

Deploy a strategy vault on a localnet and let the keeper trigger a swap:

```bash
uv run --extra dev python scripts/bootstrap_strategy_vault.py --execute --execute-swap
```

The five-validator end-to-end run in
[`xian-stack`](https://github.com/xian-technology/xian-stack) also covers crash recovery;
see [the recovery test](docs/OPERATIONS.md#recovery-test).

## Related Docs

- [AGENTS.md](AGENTS.md) — guidance for AI agents and contributors
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components and dependency direction
- [docs/OPERATIONS.md](docs/OPERATIONS.md) — recovery, configuration changes, credentials and logs
- [docs/WALLET_MODEL.md](docs/WALLET_MODEL.md) — custody modes and their limits
- [contracts/README.md](contracts/README.md) — the strategy vault contract
- [config.example.yaml](config.example.yaml) — annotated example configuration

## License

MIT, see [LICENSE](LICENSE).
