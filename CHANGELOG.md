# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-dex-automation/releases).

## Unreleased

## 0.2.1 - 2027-01-01

### Fixed

- The swap margin now fits the chain's transaction cap, including for keeper
  exercises. A free metered network no longer raises keeper funding above the
  configured floor to cover a nonexistent fee.
- Strategy vaults reject blank keeper accounts on deployment and rotation.
  A rejected rotation leaves the running strategy and current keeper in place.
- A token fee charged on top of a transfer can no longer push a vault
  trade over its cap or overcharge a deposit or withdrawal.
- The strategy vault approves and records only the input the router
  spends when the source token has a lower precision than the request.
- Price triggers now include exact threshold moves even when the baseline
  price is a repeating decimal. Large price moves and long cooldowns no
  longer interrupt rule evaluation.
- During swap recovery, a malformed nonce or block height from a node keeps
  the swap pending until the service can verify its outcome. The status
  providing the deadline clock must itself identify the saved chain and
  include a time zone and an exact positive block height.
- Large or highly precise amounts respect the full `min_price` limit. A limit
  above any possible quote leaves the rule armed. Amounts outside the contract
  range produce a configuration error.

## 0.2.0 - 2026-12-28

### Added

- The keeper can be a new account on a network that takes only post-quantum
  accounts. It needs only a balance: its first swap carries the keys. The vault
  setup script no longer asks for a registered keeper.
- `min_price` sets an absolute lower limit for a rule. Below it the rule skips
  and stays active.

### Changed

- A setting with an unknown name is refused. A misspelled `min_price` was ignored
  and the rule traded without its price limit.
- A missing or invalid configuration file is reported in one line.
- A swap gets 10 chi more than its simulated cost. One that fails in the
  simulation is no longer signed.

### Fixed

- A swap no longer triggers its own rule again through the price it moved.
- The previous key is kept when the service wallet is replaced.
- A swap to an address that nobody can use is refused.
- The vault setup script reads the chi price again.
- The web page names the field of a rule that was refused, and why.
- After a crash between signing and sending a swap, the service did not start
  with execution turned off. The swap now ends as failed.
- With execution turned off, a swap whose answer was lost no longer blocks the
  start and changes of the settings without end. It ends as failed once its
  deadline has passed on the chain without a use of its nonce.
