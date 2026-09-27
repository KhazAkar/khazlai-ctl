# 007 - Bounded startup smoke checks and shared output caps

Status: accepted; implemented and covered by fixture tests plus a
real bwrap integration fixture.

## Context

A statically verified stage still has no evidence its executables
start at all. The smallest useful probe is a fixed `--version`
invocation inside the same isolation boundary used for builds.
Meanwhile command-specific code (ELF parsing, sandbox plumbing)
must not load for unrelated lightweight commands, and captured
process output needs hard caps.

## Decision

`khazlai check-startup --stage-dir ABS --manifest PATH
[--timeout SECONDS] [--execute] [--json]`. Default is read-only:
the artifact manifest is re-verified statically, the stage's two
pinned outputs are re-checked as regular executables, and the
exact command vectors are planned. `--execute` runs only
`build/bin/llama-server --version` then `llama-bench --version`,
in that fixed order, inside `sandbox_base` plus a read-only bind
of the caller-selected `build` tree at its identical absolute
path. No source mount, no writable host-directory mount (the
private scratch tmpfs stays writable), no home/network/GPU
exposure, no extra SDK roots. The build tree is visible read-only
(not merely the pinned members); pins, declared `library_path`
entries (existing directories only, literal and canonical, no
`;`), and every interpreter path must resolve inside the build
tree or the distro roots `/usr`, `/bin`, `/sbin`, `/lib`,
`/lib64`, or the check is blocked before spawning. Optional `LD_LIBRARY_PATH` is
set only inside the sandbox from the declared list. No stored
`report.json` or stage record is read or written.

Every pinned file, canonical path and declared library directory
must be visible through that allowlist; no implicit mounts are
invented to satisfy resolution.

`build_sandbox.run_command`
(`src/khazlai_ctl/build_sandbox.py`) streams child output through
a selector with bounded chunks and a shared monotonic deadline;
`run_build_command` keeps the build path at a fixed 16MiB cap
(`BUILD_OUTPUT_LIMIT`), while startup commands use a 64KiB cap.
Exceeding the cap or deadline kills only the runner's own session
process group and fails the operation, keeping at most the capped
prefix in the owned log. cli.py imports command modules lazily so
`--help`, `doctor`, `plan` and `verify-source` load no ELF or
sandbox machinery.

## Consequences

`startup_passed` proves only that the two fixed `--version`
commands exited 0 inside the restricted namespace. It is not a
model load, inference, GPU, service-readiness, linker-trace or
provenance claim; host loader cache, defaults and `dlopen`
behavior remain outside the static model. Interrupted checks
return a structured `interrupted` report (CLI 130); timeouts
return `timed_out`; capped output returns `output_limited`. No
stage status is upgraded and nothing is promoted.

## Alternatives considered

- Running candidates without bwrap for "simple" checks: rejected
  (consistent isolation boundary, no unsandboxed fallback).
- Reusing the stage's writable build mount or `/source`: rejected
  (startup must not mutate the stage).
- A generic mount/orchestration framework: rejected (YAGNI; the
  allowlist covers staged build plus distro roots only).
