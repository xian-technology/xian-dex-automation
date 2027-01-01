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

The default keeper balance floor is 100 XIAN. Once the quote and deadline
are set, the helper simulates the exact `execute_swap` call as the keeper.
It reads the fee mode, rate and transaction cap from the simulation or
fetches the committed policy on older nodes. It adds up to 10 chi without
exceeding that cap. Paid networks need `ceil(supplied_chi / chi_rate)` XIAN
for the planned budget. Free metered networks need zero. The funding target
is the greater of that requirement and `--keeper-gas-funding`. Submission
uses the same arguments and chi budget.

The default invocation is a read-only plan. Chain writes, keeper-key creation,
and config-file creation require `--execute`; a real keeper-triggered swap
requires the additional `--execute-swap` flag. Safe JSON includes the estimate,
chi cost, required currency, funding target, and top-up.
A swap is only reported as
successful after submission acceptance, finalization, and a successful receipt.

See [docs/WALLET_MODEL.md](../docs/WALLET_MODEL.md) for the exact localnet commands and security model.
