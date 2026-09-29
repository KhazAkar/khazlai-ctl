# khazlai-ctl lode map

## Docs

- `summary.md` -- purpose, invariants, target stack and source
  migration inventory with implementation gaps
- `terminology.md` -- doctor/plan/stage/promote/rollback, manifest,
  pinned build, canary, Quadlet
- `practices.md` -- AMDD/TDD, safety and pinning rules

## Decisions

- `decisions/001-khazlai-ctl-boundary.md` -- accepted project
  boundary: portable installer+updater, manifest-driven, pinned
  builds, Podman-first, Fedora-first, no `latest` promotion
- `decisions/002-readonly-pinned-build-plan.md` -- `khazlai plan`
  strict profile validator emitting argv-only, always
  unverified, never executes
- `decisions/003-toml-and-json-profiles.md` -- `.toml`/`.json`
  suffix dispatch, TOML null normalization, Python >= 3.11 for
  tomllib
- `decisions/004-readonly-source-verification.md` -- `khazlai
  verify-source`: read-only pinned checkout verification via
  bounded local Git inspection; fail-closed, never promotes
- `decisions/005-readonly-artifact-verification.md` -- `khazlai
  verify-artifacts`: pinned SHA-256 plus static ELF dependency
  closure; data-only inspection, never promotes
- `decisions/006-isolated-stage-build.md` -- `khazlai stage-build`:
  new-stage pinned snapshot plus opt-in bubblewrap sandboxed
  build; unverified or statically verified, never promotes
- `decisions/007-bounded-startup-checks.md` -- `khazlai
  check-startup`: read-only static gate plus optional fixed
  `--version` smoke run in the sandbox; lazy CLI imports and
  bounded streamed output
- `decisions/008-whole-stack-deployment-plan.md` -- `khazlai
  plan-stack`: strict whole-stack profile validation and pure
  deployment planning (units, graph, routes); never renders or
  executes
- `decisions/009-declarative-generated-configuration.md` --
  ctl declaratively owns all managed configuration/units from
  user choices plus probing; preview generation implemented
  (ADR 011), guided resolution not yet
- `decisions/010-scoped-stack-change-previews.md` -- `khazlai
  compare`: read-only declared-settings comparison between two
  stack profiles with per-service scope and availability impacts;
  never executes
- `decisions/011-generated-configuration-contract.md` --
  `khazlai generate`: pure preview rendering of backend configs
  and systemd/Quadlet units with stable per-service revisions;
  preview only, never writes
- `decisions/012-inert-generation-staging.md` --
  `stage-generation`/`verify-generation`: inert private archive
  (blob digests, manifest written last) with descriptor-relative
  no-follow verification and opt-in native ELF/pin checks
- `decisions/013-configuration-store-publication.md` --
  `publish-generation`/`verify-store`: owned configuration-only
  store, `.template` definitions, renameat2 no-replace atomic
  publication, cooperative flock, retained transactions
- `decisions/014-session-deployment.md` -- `preflight`/`apply`/
  `rollback`/`stop`/`recover`/`status`/`logs`: user-session-only
  lifecycle, runtime-dir session state + pending journal,
  no-replace generations, fake-manager fixture tests
- `decisions/015-bench-evidence-and-tuning.md` -- deployment context ->
  bench evidence -> reviewed tuning; consumer boundary accepted,
  minimum contract; adapters unimplemented
- `decisions/016-renderer-version-retention.md` -- recorded renderer
  versions keep historical generations verifiable/recoverable across
  ctl upgrades; bifrost v2/v3 exercise the mechanism
- `decisions/017-localai-utility-adapter.md` -- typed CPU LocalAI
  utility adapter: fixed settings/model package, clean-env Quadlet,
  local image-ID adoption; bounded five-API rehearsal passed
- `migration-plan.md` -- dependency-ordered migration readiness plan
  (renderer retention through full-fleet rehearsal)
- `decisions/018-response-cache.md` -- disposable Valkey cache and
  explicit Bifrost response-cache policy: ephemeral-only storage,
  generated valkey.conf/unit, namespace identity, read-only
  cache-status observation; bounded direct-mode rehearsal passed

## Not in this repo

- Machine profiles, credentials, model weights, or any copied
  fleet paths/data.
