# 004 - Read-only pinned source verification

Status: accepted; implemented and covered by local Git fixture tests.

## Context

The build planner validates a profile but never inspects its source
checkout. The next boundary is local source identity and cleanliness,
not building, installation, upstream authentication or promotion.

## Decision

`khazlai verify-source --profile PATH --source-dir ABS [--json]`
uses the existing JSON/TOML profile loader and shared validator.
It checks the worktree root, exact HEAD commit, release tag peeled
to a commit, and clean tracked/index/untracked/ignored state.
Nightly profiles require only the commit and carry no release tag.
A clean linked worktree or detached HEAD is acceptable.

Only bounded, argv-only, local Git inspection runs. Caller Git
selectors and global/system config are excluded; optional index
writes, replacement objects, fsmonitor and hooks are disabled.
Command-scoped full stat checks override relaxed repository
settings. Because stat caches can miss edits, tracked files are
also hashed against pinned Git blobs. Executable modes and symlink
text must match; symlink targets are not followed or verified.
Normalized checkouts may fail raw-byte comparison. Configured
content filters, partial clones, sparse checkouts,
submodules and masked/unmerged index entries fail closed in this
version. Ignored build outputs also fail: build outside the source.

JSON reports scope via `operation: verify_source`, individual checks,
observed root/commit/tag commit, `status: verified|failed` and
`promotes: false`. CLI exit codes are 0 for verified local source,
1 for a failed inspection, and 2 for invalid input. Git failures and
timeouts report controlled diagnostics, never raw config or stderr.

## Consequences

A verified checkout is only a point-in-time local observation.
It does not authenticate upstream origin or tag signatures, prevent
concurrent edits, verify artifacts/libraries or establish host support.
Existing doctor and plan remain non-executing and unchanged.
Source verification does not approve an install or production switch.

## Alternatives considered

- Trusting a configured remote URL: rejected; it is not authenticity.
- Fetching, checking out or cleaning automatically: rejected; mutation
  and network access belong behind separate explicit gates.
- Executing repository filters/hooks to inspect it: rejected; this
  read-only boundary must not run checkout-provided helper commands.
