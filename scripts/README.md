# Scripts

## Purpose

Setup and test helpers for local networks.

## Contents

- `bootstrap_strategy_vault.py` — sets up a strategy vault and can run a real trade
- `recovery_smoke.py` — tests recovery after a crash against the disposable five-node chain of
  `xian-stack`, which supplies funded test wallets. Never use it with a production wallet or
  database.

## Strategy Vault Setup

`bootstrap_strategy_vault.py` is the localnet setup and end-to-end exercise
entrypoint for the strategy-vault custody model. It reads the RPC port from
`xian-stack/.malachite-localnet/network.json` and the disposable founder key
from the adjacent `founder.key` on standard localnets.

The helper uses 100 currency as a minimum keeper-balance floor, not a guessed
final budget. After the exact quote and deadline kwargs exist, it estimates that
same `execute_swap` call as the keeper, adds the fixed 10-chi swap margin
(`swap_chi_to_supply`), reads the state key `chi_cost.S:value`, and calculates
`ceil(supplied_chi / chi_cost)`. The funding target is the greater of that live
requirement and `--keeper-gas-funding`. The unchanged call plan then supplies
that chi, so the estimate cannot drift from the executed kwargs.

The default invocation is a read-only plan. Chain writes, keeper-key creation,
and config-file creation require `--execute`; a real keeper-triggered swap
requires the additional `--execute-swap` flag. Safe JSON includes the estimate,
chi cost, required currency, funding target, and top-up.
A swap is only reported as
successful after submission acceptance, finalization, and a successful receipt.

See [docs/WALLET_MODEL.md](../docs/WALLET_MODEL.md) for the exact localnet commands and security model.
