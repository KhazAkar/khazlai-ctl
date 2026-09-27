# 015 - ctl owns tuning using bench evidence

Status: accepted design; evidence export/import and tuning workflow are
not yet implemented. Complements ADRs 009 and 014.

## Context

The primary fw16-ai-inference repository already connects model setup,
benchmark residency and measured context/batch/resource findings. The
portable tools need a deliberate two-way contract, not independent
configuration writers or an automatic promotion of benchmark winners.

## Decision

ctl owns tuning intent, candidate settings/search bounds, supported
configuration, admission, residency, lifecycle, recommendations and
activation/rollback. The user approves objectives and changes.
Bench owns measurement/quality methods and returns evidence against
the concrete setup ctl enabled.

Adopt the canonical minimum version-1 contract in the khazlai-bench
repository at `lode/ctl-bench-contract.md` (bench ADR 010), also adopted
by fw16-ai-inference ADR 028. It defines immutable `bench_setup` and
`bench_evidence` descriptors bound by exact-byte SHA-256, explicit
coverage, setup/workload identity, measurement units and limitations.
This ADR does not claim those exchange commands exist today.
Canonical contract reviewed at bench commit `7cc619e`.

ctl imports evidence read-only, rejects stale/mismatched/incomplete
evidence for the relevant objective and preserves user choices.
It may propose a scoped change only with its evidence and uncertainty;
activation still uses the existing approved lifecycle/rollback gates.
Startup success, one benchmark pass or a faster truncated response
is not sufficient tuning evidence.

Gateway and direct-backend experiments are separate declared scopes.
Direct bench traffic can avoid response caching without removing the
gateway requirement from the deployed stack. Bench does not change
service settings, manage unmanaged PIDs or inherit secret values.

### Consumer safety and implementation gates

A generation identifies configuration, not a unique execution. Bind the
runtime instance as well as the generation, payloads and observed settings.
Check identity before and after measurement while holding a cooperative
ctl session read lock: endpoint checks alone miss an A -> B -> A change.
`lifecycle.locked_session` is a local prototype, not yet a cross-package
lease protocol or protection against noncooperating changes.

A shared lifecycle lock is not a benchmark reservation or GPU quota.
Arrange a controlled experiment scope or declare intentional concurrency.
Unknown contention, placement or missing telemetry prevents attribution
for the affected tuning objective. A sampled host-global memory peak is
not model-attributed demand or a safe admission bound. Evidence must never
silently lower safety floors or override explicit user constraints.

Direct routes must preserve applicable admission guards. Unsupported
endpoint capabilities block execution rather than widening bench's
text-only bridge. Raw reports and artifact references are data: importing
them cannot execute commands, fetch URLs or load producer-named plugins.
On alarm or lost identity, stop scheduling; a client exit does not prove
the backend stopped. Further owned cleanup needs the approved lifecycle
scope and fresh ownership checks, never an unmanaged production PID.

Before implementing adapters, agree the nested field validation, bounded
artifact handling, runtime-instance/lock lifetime and cancellation scope
with the producer. Pin the reviewed canonical contract revision and use
the same synthetic producer/consumer conformance artifacts. The minimum
version-1 contract is an architectural agreement, not evidence of wire
compatibility between unfinished adapters. No new rubric, metric formula,
sampling schedule or resource threshold is defined here.

## Consequences

Next implementation slices: setup descriptor export; bench validation/
evidence export; read-only ctl import; evidence-backed tuning proposals.
Use fixed adapters and on-demand commands, not another daemon/workflow
engine. Reuse setup/generation/lifecycle ownership and drift checks.
Legacy fleet runs remain explicitly labeled adapters, not ctl-managed
deployments. A complete acceptance exercise includes rejection of stale
evidence and an approved tuning change with rollback.

Implementation seams: `stack_schema.py`, `stack_plan.py`,
`generation.py`, `lifecycle.py` and a future evidence importer.
No runtime implementation is introduced by this decision.

## Alternatives considered

- Bench controls tuning/activation: rejected; ctl is the setup owner.
- ctl implements duplicate graders: rejected; consumes bench evidence.
- Automatically apply the best observed result: rejected; uncertainty,
  scope, provenance, user approval and rollback remain required.
