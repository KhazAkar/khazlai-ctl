# 009 - Declarative ownership with generated configuration

Status: accepted design; guided setup is not implemented, but
pure text generation of backend configuration and units now
exists (ADR 011). Clarifies ADR 001 and the future use of
ADR 008.

## Context

The intended user experience is not writing stack profiles, vendor
configuration and units by hand. Users choose capabilities, models
and operating constraints; ctl probes the host and proposes a
setup. The current profile-driven commands are lower-level
building blocks, not the finished setup interface.

The declarative ownership rule applies to the whole managed stack,
not just Bifrost. Guix/Nix inspire reproducible desired state and
deployment generations, not a new package manager or configuration
language for users to learn.

## Decision

### One source of desired configuration

ctl owns all managed backend configuration, gateway routing,
model presets, environment wiring and systemd/Quadlet definitions.
They are generated together from the same resolved setup. Changes
belong in user choices/intent, not edits to generated files or
independent backend dashboards.

The normal workflow is:

1. Probe capabilities read-only and report unknowns explicitly.
2. Collect service/model choices and resource/exposure constraints.
3. Offer bounded tuning only with explicit opt-in; show proposals.
4. Resolve choices and approved evidence into a versioned manifest.
5. Preview the configuration, dependencies, changes and blockers.
6. Stage pinned payloads and generated configuration; validate.
7. Activate with approval, retaining the previous generation.
8. Reconfigure/update through another generation or roll back.

Interactive guidance and eventual noninteractive inputs must use
one resolver and the same validation gates. No new DSL is needed.
A saved manifest is inspectable/exportable for auditing and replay;
users are not required to author it or vendor files themselves.
Unsupported combinations block, rather than receive guessed values.

### Separate choices, observations and decisions

Keep user intent, observed host facts, tuning evidence and resolved
configuration distinguishable. Explain where proposed settings
came from and let users review them. Identical resolved inputs and
generator version must produce identical configuration bytes;
probing or retuning is an explicit input refresh, not a side effect
of rendering. This does not make builds bit-reproducible: the
current host toolchain remains unpinned.

Tuning that loads models, runs inference, downloads artifacts or
changes host settings requires its own explicit operational gate.
Ordinary probing/rendering never does those things incidentally.
Artifact pins still require a trust decision; observed build hashes
must not silently become trusted expected pins.

### Configuration generations are not application data

A deployment generation records resolved inputs, artifact
references and generated backend configuration/units together.
Activated generations are not edited in place. A change creates a
new candidate; drift and unmanaged-file conflicts must be reported,
not overwritten or silently reconciled. Validation covers agreement
between the manifest, backend configuration and unit wiring, as
well as the existing artifact and runtime gates.

Keep secret values, shared model weights and mutable application
data outside generated configuration. Reference them explicitly;
do not duplicate weights or embed secrets in exports, previews or
logs. Reference checks do not grant permission to expose values.

Restoring a configuration/payload generation is not rolling back a
database, cache or user data. Incompatible state migrations require
an explicit backup/restore or compatibility plan; never promise
that switching a pointer alone makes a multi-service cutover atomic.

Bifrost follows the same rule: generated file-only configuration,
not a separately dashboard-edited configuration database. Logging
or other necessary mutable backend data is a separate storage
concern, not a second source of desired configuration. Other
backends must likewise consume generated settings without a
competing mutable configuration source.

### Preserve the current mechanisms and migration safety

Existing commands and the ADR 008 v1 input contract remain valid.
Do not silently reinterpret its external `config` references as
write destinations. A generated-setup contract needs an explicit
versioned interface before implementation.

Legacy configuration can inform an explicit import/adoption step,
with unsupported settings reported for review. It is not the new
source of truth, and import must not rewrite the old deployment.
Migration still requires capability coverage, qualification, an
approved parallel rehearsal and demonstrated rollback.

Implementation should remain an on-demand CLI with a small data
flow: probe/choices -> resolve -> render -> validate -> stage/apply.
Keep pure transformations separate from filesystem/subprocess
operations. Prefer clear fixed component adapters and existing
systemd/Podman mechanisms; no resident reconciler, permanent ctl
database, generic orchestration framework or OS-wide takeover.

### User-led tuning and scoped switching

ctl proposes a sensible baseline with its assumptions and evidence,
then offers granular adjustments. The user makes the final tuning
and activation decisions. Valid explicit choices take precedence
within supported capability/safety constraints; refreshed probes
or tuning must not silently overwrite those choices. Recommendations
are not measured tuning unless a measurement actually occurred.

Support both per-service and whole-stack changes: operational
start/stop/restart and configuration/model/backend variants are
separate concerns. A service change includes its owned helper units;
gateway/catalog or shared-resource effects must appear in the
approval preview. Unrelated services must not be restarted merely
because a new stack generation was recorded. Keep unchanged service
revisions stable rather than changing every path on every update.

Component rollback must be checked against the remaining stack;
whole-stack rollback restores a coherent selection of component
revisions. Neither scope bypasses qualification, drift checks or
explicit approval. The current declared-profile comparison is only
a foundation; it neither generates configuration nor operates services.

Bench supplies versioned evidence bound to a ctl deployment, not
activation authority. ADR 015 defines the consumer boundary;
exchange adapters and guided evidence-based tuning remain unimplemented.

## Consequences

- Users get guided setup and generated configurations, not a pile
  of configuration files they must learn to author.
- Backend configurations and units cannot be independent renderers
  with conflicting defaults; they share one resolved setup.
- Updates and rollback must include configuration and payload
  references together while treating mutable data separately.
- Next implementation slice: define the minimal versioned intent
  and resolved-generation contract, then deterministic backend
  configuration and unit generation. Reuse the existing gates.
- Current code does not yet implement this user experience.

## Alternatives considered

- Hand-authored vendor files as the normal input: rejected by the
  desired user experience; retain only explicit migration import.
- Declarative Bifrost but imperative settings elsewhere: rejected;
  the ownership rule covers every managed component.
- Copying Guix/Nix wholesale or inventing a DSL: rejected; reuse
  their lifecycle principles without their user-facing complexity.
- Silent self-tuning or background reconciliation: rejected;
  surprising workload/host changes violate lightweight operation
  and explicit mutation gates.
