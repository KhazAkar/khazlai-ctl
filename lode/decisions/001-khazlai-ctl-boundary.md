# 001 - khazlai-ctl boundary

Status: accepted. Provenance: [fleet ADR
022](https://gitlab.com/r3xxar/fw16-ai-inference/-/blob/main/lode/decisions/022-khazlai-ctl-boundary.md)
(the fleet origin remains private; this ADR is self-contained).

## Context

A known-good private fleet proves out a local-LLM lifecycle:
solo model loads, router presets, guarded UMA admission, ROCm
device pinning, and service rollback. That stack is
machine-local; the portable version must not import it or bake
in its ports, models or paths.

## Decision

khazlai-ctl is an independent, portable installer+updater.

- Portable and independent: no imports from any fleet repo.
  Host specifics enter through versioned manifests; the intended
  UX generates them from user choices and probing/tuning
  (ADR 009), without embedding machine-local defaults.
- Read-only entry points: `doctor` and `plan` probe and report
  without mutation.
- Safe mutations only: stage -> verify -> promote -> rollback;
  no unattended privileged actions.
- Deployment modes: standalone llama.cpp and stable-diffusion.cpp
  by default; full LocalAI mode uses LocalAI's own backend and
  service mechanisms wherever possible, including image generation.
- Declarative ownership: ctl generates all managed backend
  configuration and units from one resolved setup (ADR 009).
  Generation is the target experience, not a current capability.
- Gateway: required for the target stack. Bifrost is the current
  choice; LiteLLM is a future alternative. This requirement does
  not make cloud fallback, semantic caching or MCP mandatory.
- Backends: Podman is packaged first (Quadlet units); a static
  fallback is allowed only where capability checks require it.
  Docker is a distinct adapter, not a Quadlet substitute.
- Hosts: Fedora is the first target on its known ROCm 7.1.1
  baseline (a measured baseline, not fresh-install proof).
  Ubuntu uses an explicit opt-in privileged AMD apt repo for
  ROCm 10, gated on gfx1102/gfx1103 + UMA + cwsr support and
  real hardware validation.
- Artifacts: separate pinned builds per official release tag or
  nightly commit; server and linked libraries hashed; loader
  path handled explicitly (`LD_LIBRARY_PATH` where RUNPATH is
  absolute). The updater never auto-promotes `latest`.
- Delivery goal: readiness to migrate the current Fedora fleet,
  including generated configuration, qualified activation and
  demonstrated rollback; other platforms remain gated.

## Consequences

- A clean public boundary; private machine profile stays
  elsewhere.
- Promotion state stays coherent because installer and updater
  are one tool.

## Alternatives considered

- Forking the fleet scripts: rejected (machine coupling).
- Separate installer and updater tools: rejected (split
  promotion/rollback state).
- Docker-first packaging: rejected (different adapter model).

## Explicit non-claims

`doctor` (host facts), `plan` (read-only argv-only plan),
`verify-source` (read-only local checkout inspection) and
`verify-artifacts` (read-only static hash and ELF dependency
closure), `stage-build` (isolated opt-in snapshot and
sandboxed build into a new stage), `check-startup` (bounded
sandboxed `--version` smoke checks) and `plan-stack` (pure
read-only whole-stack planning) exist. Runtime verification,
promotion, rollback and the updater are not implemented.
khazlai-ctl has no tested installer on ANY operating system; the
Fedora ROCm 7.1.1 figure is only the prior fleet's measured host
baseline, not evidence that ctl works there. No host OS is
validated.
