# 002 - Read-only pinned build plan

Status: accepted; `khazlai plan` implemented as a pure,
read-only plan emitter.

## Context

`doctor` reports host facts; the next step was a planner that
turns a caller-supplied, versioned build profile into a concrete
argv sequence -- without mutating anything. Provenance: [fleet
ADR
022](https://gitlab.com/r3xxar/fw16-ai-inference/-/blob/main/lode/decisions/022-khazlai-ctl-boundary.md).

## Decision

`build_plan(manifest, source_dir, build_dir)` validates a strict
logical schema (the manifest may be authored as JSON or TOML;
ADR 003 governs suffix dispatch and normalization) and returns
a plan dict; the CLI prints it.

- Schema: exact top keys `schema_version`, `kind`, `channel`,
  `source`, `cmake`, `reference_build`; `schema_version` must be
  integer 1 (not bool); `kind` is `llama_cpp_hip_build`;
  `channel` is `release` or `nightly` only.
- Source pin: repository fixed to
  `https://github.com/ggml-org/llama.cpp`; release requires a
  `vX.Y.Z` tag, nightly forbids a tag; commit is 40 lowercase
  hex.
- Cmake options: required safety pins (`GGML_HIP=ON`,
  `GGML_VULKAN=OFF`, `GGML_HIP_NO_VMM=ON`,
  `LLAMA_BUILD_SERVER=ON`), `GPU_TARGETS` restricted to gfx
  targets, all keys/values restricted to safe literals. `;`
  inside `GPU_TARGETS` is by design one literal argv element and
  never passed through a shell, so it is not interpreted.
- Output: argv arrays only (no shell strings, never rendered
  copyable); always `status: unverified`, `promotes: false`;
  fixed preconditions note that the checkout, toolchain, GPU
  compatibility and output hashes are not verified.
- `reference_build` is reported verbatim as evidence only: a
  recorded Fedora reference hash is NOT an expected hash on
  Ubuntu or any other host.

## Hazards carried by design

- A plan proves the profile is well-formed; it says nothing
  about whether the pinned tag+commit is actually checked out,
  the toolchain exists, the GPU arch matches `GPU_TARGETS`, or
  the produced binaries equal the reference hashes.
- Reference hashes document one measured Fedora build; they are
  not a verdict for another host.
- No install, update, or production action is performed by plan.

## Consequences

- The installer's first mutation boundary is testable in
  isolation: malformed profiles fail closed before any command
  is composed.
- Consumers must verify source checkout and binary hashes
  independently before acting on a plan.
