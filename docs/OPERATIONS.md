# Operating the Service

How the service recovers interrupted swaps, applies configuration changes, picks its
credentials and writes logs. Start with the [README](../README.md); the custody choices
are in [WALLET_MODEL.md](WALLET_MODEL.md).

## Interrupted Swaps and Concurrent Evaluations

The worker journals the exact signed transaction in SQLite before broadcasting.
API evaluations and event workers using the same database on one host share an
execution lock. Only one potentially executable swap may be pending at a time,
across all rules.
Concurrent manual evaluations return `execution_busy`; event processing waits
before advancing its cursor. After a confirmed swap, the worker refreshes the
pair's reserves before evaluating another rule for that pair.

On startup and at each polling interval, recovery checks the saved transaction
hash on its original RPC and chain. When execution is enabled, it may rebroadcast
the same signed bytes, nonce, and deadline. It never signs a replacement for an
unresolved transaction. Recovery works even if the rule was removed or the
signing key is unavailable. With `wallet.execute: false`, recovery only reads
receipts, the block time and committed nonce state and does not broadcast. A swap
that was signed but never sent ends as failed then. One that may have been sent ends
as failed once a block is past its deadline and the nonce, read at that block or
later, is unused: no block can run the swap any more. With nodes at different heights
behind one RPC address, this can take a few polls longer.
A malformed nonce or block height keeps the swap pending. The status response
used to check the deadline must itself name the saved chain, with an explicit
time zone and a positive integer block height. Check the node response if the
same recovery error appears repeatedly.
A full node transaction pool keeps the swap pending so recovery can retry the
same signed bytes when the node has capacity.

`GET /runs` exposes the existing run as `pending`, including its hash and any
`details.recovery_error`. Confirmed success atomically records the run, clears
the baseline, and starts cooldown at reconciliation time. Confirmed failure or a
definitive rejection of the first broadcast records failure without advancing
rule state. When an attempted transaction has no readable receipt, recovery reads
its signer's committed nonce on the original chain. The mempool's next nonce is
not evidence of commitment. If the saved nonce is consumed, recovery reads the
receipt once more to account for a commit between the first lookup and the
nonce read. If the receipt is still missing, the run becomes
`outcome_unknown` (`nonce_consumed_receipt_missing`), its signed transaction is
retained, and the shared execution queue is released without rebroadcasting it.
Only that rule is held (`rule_outcome_unknown`); independent rules can trade from
fresh market state and transaction simulation, using the same wallet.

The held rule survives restarts and configuration changes. Each evaluation checks
for its original receipt with a bounded lookup. If the receipt becomes available,
the existing run records success or failure, the hold is removed, and the rule
initializes a fresh baseline with cooldown starting at reconciliation. It does
not replay the old decision, including when the recovered receipt reports a
revert. Until then that rule remains held; do not rename or recreate it to bypass
the hold. A missing receipt alone never counts as success or failure.

If the nonce is unconsumed, or committed state cannot be verified, recovery keeps
the shared queue pending. It may rebroadcast only the original signed bytes when
execution is enabled.

If recovery cannot establish an outcome, restore access to the original RPC and
its transaction history. Do not delete the journal or reset the database to
resume trading: the original transaction may already have executed. A pruned
receipt can leave the affected rule held; expiry alone, without the unused nonce,
does not prove it never executed. Pre-upgrade submissions without a journal
cannot be recovered automatically.

Use a dedicated signer and a single database path on a local filesystem, on
Linux or macOS. Separate databases, remote filesystems, external transactions
from the same signer, and duplicated deployments are outside this coordination
boundary. Keep the adjacent `.execution.lock` file in place while any process
is running. Database path changes through the API return HTTP 409: stop all
workers and API processes before migrating the existing database. Back up the
database, including its execution journal, as one consistent SQLite snapshot.

The pause covers this automation database and its dedicated signer. It does not
lock the DEX, other wallets, or other independent automation accounts. A confirmed
failed transaction releases the queue, allowing a follow-up evaluation. If no
node can establish either the receipt or nonce consumption, the shared queue can
remain paused. A consumed nonce with a missing receipt holds only its rule. No swap
counts as failed only because time has passed, and there is no unsafe force-clear
operation.

## Live Configuration Changes

API configuration and key changes automatically drain and restart workers. A
shared configuration gate blocks new evaluations while the current evaluation
finishes and any pending transaction is reconciled. The configuration is then
published with a new revision in SQLite. Embedded and standalone workers sharing
that database close their old watcher and recreate the RPC client and signer,
even on a quiet chain. Key replacement also advances the revision when its file
path is unchanged; execution is disabled before the key file is replaced.

`GET /health` reports `configuration_status` as `draining`, `restarting`, or
`active` for the embedded worker, plus `worker_error` on startup/runtime failure.
A failed worker retries with the active settings. Configuration requests wait
while recovery is unresolved; competing writes return HTTP 409. A client timeout
does not prove the change was cancelled: read `/config.yaml` and `/health` again.

For an unavailable original RPC, submit the desired configuration with a healthy
replacement RPC on the **same chain**. Drain recovery can look up/rebroadcast the
saved transaction there, checking its original chain and hash. It falls back to
the original RPC if needed. A request to disable execution only reads during the
drain. A swap that may have been sent holds the request until it is settled or its
deadline has passed, normally at most `deadline_seconds`. An explicit chain change
finishes recovery on the original chain before applying the new settings.

Changing RPC, chain, or DEX contracts resets event cursors and price baselines;
changing a rule's pair resets that rule's baseline. Cooldown timestamps are kept.
Other rule edits retain their existing market baseline. Local file/environment
edits require restarting the affected processes; API changes are shared through
the database. Do not remove either `.execution.lock` or `.configuration.lock`
while any process is running. Event delivery remains replayable after a crash.

## Node Requirements

The event worker requires BDS-backed `con_pairs.Sync` history for its saved
cursor. Manual evaluation and pending-transaction recovery use direct RPC reads.
The worker reads both reserves through the DEX's read-only `getReserves` call,
so each price calculation uses one committed reserve snapshot.

## Credentials

Strategy-vault bootstrap refuses existing empty key files. Restore the intended keeper
key before retrying.

Inspect the configured credential source without reading key files or contacting
a node:

```bash
uv run python -m xian_dex_automation.credentials --config config.yaml
```

The JSON result contains only `kind` (`environment`, `file`, or `null`) and
`source` (the environment-variable name, absolute file path, or `null`). Selection
uses the same precedence as execution: the configured private-key environment
variable, then the configured file environment variable, then the configured
file path. Relative config paths resolve beside the configuration; relative
file environment overrides resolve from the process working directory. This
describes the selected source, not whether its key is present or valid.

## Hybrid Xian Accounts

Set `wallet.active_backup_file` to the encrypted active Xian credential of the keeper. It may belong to a new account, which needs only a balance. Put its password in `XIAN_DEX_AUTOMATION_BACKUP_PASSWORD`, or name another variable in `wallet.backup_password_env`. Clear legacy signer inputs when using the file. On a strict network the bootstrap script funds and deploys only for a keeper that can spend there: a new account, or one whose keys match those of the network. The keeper address in the strategy contract must match. The bootstrap owner can independently use `XIAN_ACTIVE_BACKUP_FILE` and `XIAN_BACKUP_PASSWORD`.

For a historical credential without a wire-policy marker, set `XIAN_ACCOUNT_POLICY_VERSION` to the confirmed chain policy (`1` or `2`). A native credential generated for policy 2 carries its own marker. Keep the offline master and recovery material separate from the active signer.

## Logs

Worker and API diagnostics go to stderr as UTC timestamp, severity,
`dex-automation/component`, message and named context. Unexpected worker failures
include exception types, bounded stack locations, configuration generation and
retry delay. Repeated worker failures log once per minute with attempt/suppression
counts; successful event processing logs recovery. Exception messages, locals, signing material and transaction payloads
are omitted. Routine HTTP access logs are disabled; the API still reports errors.
The service does not own a log file: configure retention in its Docker or host
supervisor. Workspace supervisors retain at most 250 MiB; host capture also
expires files after seven days. Size limits can discard older entries sooner.

## Recovery Test

The stack's mandatory `07-dex-automation-recovery` phase runs
`scripts/recovery_smoke.py` against the canonical DEX bundle on five validators.
It checks concurrent evaluation, process death after broadcast, recovery through
another validator during a config change, an on-chain revert followed by a
successful swap, and an unrelated wallet transacting while automation is pending.
It also hides receipts for both a successful and a reverted swap, verifies
independent trades from the same wallet, prevents the original decision from
repeating across worker recreation and RPC reload, and restores receipts to verify
safe rule resumption. Before comparing latest token balances, the probe waits for
every transaction in the submitted batch on all five validators, including both
the reverted swap and its follow-up. Receipt or balance mismatches still fail the
probe. Successful swaps must consume exactly one nonce and one input debit. The harness uses dedicated funded
test wallets and deletes its temporary private-input file.

The recovery smoke report includes each validator's receipt outcomes and heights
immediately before and after token balance reads. These are observations around
the read, not a claim that the state query was pinned to a particular height.
Balance mismatches remain failures even when those observed heights differ.
