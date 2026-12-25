# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-dex-automation/releases).

## Unreleased

### Added

- `min_price` sets an absolute lower limit for a rule. Below it the rule skips
  and stays active.

### Changed

- A swap gets 10 chi more than its simulated cost. One that fails in the
  simulation is no longer signed.

### Fixed

- A swap no longer triggers its own rule again through the price it moved.
- The previous key is kept when the service wallet is replaced.
- A swap to an address that nobody can use is refused.
- The vault setup script reads the chi price again.
- The web page names the field of a rule that was refused, and why.
