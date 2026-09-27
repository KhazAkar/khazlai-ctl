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
  Host specifics arrive only through a versioned manifest the
  caller supplies.
- Read-only entry points: `doctor` and `plan` probe and report
  without mutation.
- Safe mutations only: stage -> verify -> promote -> rollback;
  no unattended privileged actions.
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
- MVP: `doctor`/`plan` plus one pinned stock HIP build on
  Fedora; Ubuntu follows only after validation.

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

`doctor` (host facts) and `plan` (read-only argv-only plan)
exist. Stage, verify, promote, rollback and the updater are not
implemented. khazlai-ctl has no tested installer on ANY
operating system; the Fedora ROCm 7.1.1 figure is only the prior
fleet's measured host baseline, not evidence that ctl works
there. No host OS is validated.
