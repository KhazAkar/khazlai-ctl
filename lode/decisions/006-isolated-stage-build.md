# 006 - Isolated stage and sandboxed build

Status: accepted; implemented and covered by fixture tests plus a
real bwrap/CMake integration fixture.

## Context

Read-only source and artifact gates prove inputs, not freshly
built outputs. The first mutation step must be reversible: a
brand-new caller-owned stage that never overwrites anything.
Building executes source-provided build logic, so it is explicit
opt-in and always runs inside bubblewrap isolation.

## Decision

`khazlai stage-build --profile PATH --source-dir ABS
--stage-dir NEW_ABS [--artifact-manifest PATH] [--jobs N]
[--timeout SECONDS] [--execute] [--json]`. Default is a read-only
preview: profile validation, source verification and argv
planning only. `--execute` creates exactly one new stage
directory (mode 0700); any existing path (including broken
symlinks), missing parent or source/stage overlap fails before
mutation. `jobs` and `timeout` are positive integers; timeout is
a shared configure+build wall-time deadline.

`stage_snapshot.snapshot_source`
(`src/khazlai_ctl/stage_snapshot.py`) materializes only the pinned
`ls-tree` contents into `stage/source`: no `.git`, no untracked or
ignored data, bounded raw-byte copies through O_NOFOLLOW handles,
and a `_check_tree` re-proof of blob, executable and link identity.
Internal relative symlinks are preserved; absolute, dangling,
looping or escaping links fail. A stage has no Git metadata, so
Git-dependent version discovery may report unknown versions.

`build_sandbox` (`src/khazlai_ctl/build_sandbox.py`) wraps each
command in bwrap: user/pid/net/ipc/uts namespaces unshared, all
caps dropped, clean env, read-only `/usr` with faithful usr-merge
symlink handling, skeleton `/etc`, proc/dev/tmpfs, ro-bind of the
snapshot at `/source` and rw bind of `/build`; fixed PATH/HOME/
TMPDIR/XDG_CACHE_HOME/LC_ALL/TZ, no home, `/opt`, GPU device or
network exposure and no unsandboxed fallback. The runner bounds
wall time, kills only its own session process group on timeout or
interrupt and captures output to stage logs with a fixed 16MiB
per-command cap; exceeding the cap kills the child group and
fails the stage.

`stage.stage_build` (`src/khazlai_ctl/stage.py`) validates all
inputs before writing, verifies the pinned source, then
snapshots, configures and builds under one deadline. The two
`build/bin` outputs must be regular executable files inside the
build tree. The stage ends `built_unverified`, or
`staged_verified` only when a supplied artifact manifest passes
the existing static gate; entrypoints must name exactly the two
staged outputs. Observed output hashes are `trusted: false` and
never become pins. Failed, timed-out and interrupted stages keep
private records; interruption returns a structured `interrupted`
report (CLI exit 130), and a pre-existing `.report.json.tmp`
fails closed rather than being deleted. There is no cleanup,
resume, promotion or rollback, and `runtime_verified`/`promotes`
always stay false.

## Consequences

Sandboxing is filesystem/network/process isolation, not a VM,
resource quota or reproducible toolchain: host `/usr` is
read-only but unpinned, CPU/RAM are uncapped, the network is off
and GPU devices are absent. Preview and execution remain
point-in-time observations of caller-owned inputs.

## Alternatives considered

- Copying the whole worktree or `git archive`: rejected (would
  carry untracked/ignored data and export-subst surprises).
- Host-root read-only bind or unsandboxed fallback: rejected
  (exposes credentials, devices and writable state).
- Deriving artifact pins from observed outputs: rejected
  (self-attestation).
