# khazlai-ctl summary

khazlai-ctl is the KhazLAI Stack setup, control and update tool:
probe, plan, stage, validate, promote and roll back a local AI
stack on Linux hosts. Migration and generalization are incomplete.

## Current state

- `doctor` implemented (`src/khazlai_ctl/doctor.py`, `cli.py`):
  read-only host fact collection with fixed JSON schema; unit
  tests cover structure, missing tools and os-release failure.
- `plan` implemented (`src/khazlai_ctl/plan.py`, loader in
  `cli.py`): strict profile validation for `.json` and `.toml`
  (normalized to the same schema) plus argv-only
  configure/build commands; read-only, always `unverified`,
  never promotes. Requires Python >= 3.11 (stdlib `tomllib`).
- `verify-source` implemented (`src/khazlai_ctl/verify.py`,
  `cli.py`): read-only local Git inspection of a checkout
  (worktree root, pinned HEAD commit, release tag, clean
  tracked/untracked/ignored state) via fixed argv-only Git
  calls; raw bytes, executable modes and symlink text of tracked
  files are hashed against pinned Git blobs instead of trusting
  the stat cache; fails closed on configured content filters,
  partial clones, sparse checkouts, submodules and masked index
  entries.
  Point-in-time local observation only: no upstream
  authentication, no artifact or loader verification, no host
  support verdict.
- `verify-artifacts` implemented (`src/khazlai_ctl/artifacts.py`,
  `elf_reader.py`, `artifact_manifest.py`, `cli.py`): read-only
  SHA-256 pin check plus static ELF dependency closure under an
  explicit library_path-then-RUNPATH policy; never executes
  binaries or the loader; fails closed on unpinned, missing,
  ambiguous-alias or mismatched inputs; always reports
  `runtime_verified: false` and `promotes: false`.
- `stage-build` implemented (`stage.py`, `stage_snapshot.py`,
  `build_sandbox.py`, `cli.py`): read-only preview by default;
  explicit `--execute` snapshots the pinned tree into a brand-new
  private stage and runs the build inside bubblewrap (namespaces
  unshared, no network/home/GPU, read-only `/usr`, clean env,
  shared deadline). Ends `built_unverified`, or `staged_verified`
  with a caller-supplied artifact manifest; observed output
  hashes are never trusted pins. `runtime_verified`/`promotes`
  always false; no cleanup/resume.
- `generate` implemented: `local_ai_setup` renders backend config
  + unit text as a preview bundle with stable revisions; never
  writes or applies (ADR 011).
- `stage-generation`/`verify-generation` implemented (ADR 012):
  inert blob+manifest archive, descriptor-relative no-follow IO,
  opt-in `--verify-native`; no promotion.
- `publish-generation`/`verify-store` implemented (ADR 013):
  owned config-only store, renameat2 NOREPLACE + flock, inert
  `.template` names; catalog is the completion record.
- Session lifecycle implemented (ADR 014): `preflight`, `apply`,
  `rollback`, `stop`, `recover`, `status`, `logs` over
  `$XDG_RUNTIME_DIR/khazlai/<stack>` state with pending journal +
  cooperative flock (`host.py`/`session_io.py`/`preflight.py`/
  `lifecycle.py`); fixture coverage plus an approved FW16 session/API/
  chat-only rollback rehearsal; no boot enablement or full-fleet qualification.
- `plan-stack` implemented (`stack_schema.py`, `stack_plan.py`,
  `stack_changes.py`, `cli.py`): strict `local_ai_stack` profile
  validation plus a pure deterministic plan; never renders,
  fetches or executes. `compare` (ADR 010) previews declared-only
  changes between two profiles with per-service scope and
  availability impacts - no restart commands.
- `check-startup` implemented (`startup.py`, `cli.py`):
  read-only re-verification plus argv planning by default;
  `--execute` runs the two fixed `--version` commands for staged
  binaries inside the same bwrap isolation with a shared deadline
  and 64KiB per-command output caps; reports `startup_verified`/
  `startup_passed` but never `runtime_verified`/`promotes`.
- GPU qualification, model fitness and production cutover are NOT
  implemented or claimed by the session lifecycle.

## Invariants

- Read-only probing first; mutations stay reversible stage /
  verify / publish / apply / rollback cycles.
- Pinned artifacts only; hashes pinned for executables and their
  linked libraries; `latest` is never auto-promoted.
- No unattended privileged actions; capability gates are
  verified on real hardware before a platform is claimed.
- Machine-specific data enters only via a versioned manifest;
  the target UX generates it from user choices and host
  observations (ADR 009), though today's commands still require
  caller-supplied documents. Nothing machine-local is baked in.
- No secrets, model weights or private fleet paths in the repo.

## Target stack (not implemented support)

- llama.cpp, with a selectable full LocalAI.io setup.
- ROCm: Fedora distribution packages with the stated 7.1.1
  baseline; Ubuntu requires AMD's ROCm repository targeting
  version 10. These are target requirements, not independently
  verified package availability or installer support.
- Container runtime: Fedora-packaged Podman, podman-static
  (<https://github.com/mgoltzsche/podman-static>), or Docker.
  ADR 001 currently prioritizes packaged Podman and gates the
  static fallback on capability checks.
- Required gateway: Bifrost now; LiteLLM is a future alternative.
  A gateway-free stack is not the target configuration.
- Default image service: standalone stable-diffusion.cpp
  (stablediffusion-ggml) for FLUX.2 Klein 4B. Full LocalAI mode
  uses LocalAI's native backends and service conventions wherever
  possible, including image generation.

The build profile covers llama.cpp HIP only. The default trio now
has configuration generation, readiness checks and session lifecycle.
ROCm provisioning, utility/cache/admission coverage and live model/GPU
qualification remain incomplete. Additional migration candidates
must be inventoried from the original implementation before
porting. The migration source is
<https://gitlab.com/r3xxar/fw16-ai-inference>, locally cloned as
`local-llm-setup`; these names refer to the same repository.

## Migration readiness (delivery goal)

The goal is readiness to begin moving the current fleet from
`fw16-ai-inference` to ctl, not merely a collection of build and
verification commands. This goal is NOT met yet. Publishing
checkpoints does not authorize the production cutover.

The first acceptance target is the current Fedora deployment.
Ubuntu, Docker, podman-static, full LocalAI mode and the future
LiteLLM alternative remain tracked targets; unvalidated adapters
must stay explicitly unsupported, not silently simulated. They
need not block the first migration unless selected for that fleet.

Implemented foundation: pinned-source and static-artifact gates,
isolated staging/build, bounded startup checks, lightweight CLI.
These have fixture coverage, not whole-stack migration evidence.
Remaining acceptance blockers:

- [x] A versioned whole-stack profile and useful end-to-end plan:
  roles, paths, ports, GPU placement, models, services, routes and
  external secret references; no embedded fleet-specific defaults.
  Implemented as strict profile validation plus pure read-only
  planning (`plan-stack`); units now render preview-only
  (`generate`, ADR 011); session apply exists (ADR 014).
- [ ] Host/ROCm/runtime readiness checks and an explicit way to
  adopt supported existing prerequisites or provision missing
  ones, without requiring a destructive rebuild of the host.
- [ ] Pinned payload/container acquisition and configuration for
  llama.cpp, LocalAI utility services, required Bifrost, and the
  standalone stable-diffusion.cpp image service; cache dependencies
  where enabled. Model diffusion/VAE/text-encoder pins stay external.
- [ ] Native systemd/Podman service lifecycle, model management,
  resource/admission coordination and gateway catalog/routes that
  cover the current chat, vision, utility and image use cases.
- [ ] Update, activation and rollback across payloads and generated
  configuration, with conflict detection and interrupted-operation
  recovery; no blind overwrite or floating-image promotion.
- [ ] Explicit model/GPU and gateway compatibility qualification,
  followed by an approved parallel rehearsal on the current host
  using separate service names/ports and a demonstrated rollback.
- [ ] Guided setup that resolves user choices, host probing and
  opt-in tuning into a versioned manifest and generates ALL
  backend configurations and units from it (ADR 009); the v1
  `plan-stack` profile stays a low-level caller-supplied input.
- [ ] A migration procedure with configuration mapping, external
  secrets/weights handling, cutover prerequisites, observable
  failures and an intact old deployment until cutover is approved.

Next: utility/cache/admission coverage, bench exchange (ADR 015) and
guided setup (ADR 009); no resident manager.

## Migration inventory

Source: `r3xxar/fw16-ai-inference` (`local-llm-setup`), inspected
read-only at commit `f6c8ade5b5416a3c726f841a5ea0700f9ad48a2b`.
Paths below are relative to that source repository. This is a
tracked-code inventory, not a fresh deployment or hardware test.

- **Bootstrap and ROCm:** `README.md:106-173` describes manual
  prerequisites, HIP compilation and unit copying. There is no
  tracked portable Fedora/Ubuntu provisioning implementation.
  `RESEARCH.md:276-319` records an isolated ROCm 10 SDK trial on
  Fedora, not an Ubuntu apt installation; it also records a
  first-request multimodal correctness blocker. Package/repository
  availability and Ubuntu compatibility still need verification.
- **Build provenance:** `khazlai/ctl.toml` is the existing portable
  build-profile input. `backends/*-rocm.conf` still selects a
  locally patched executable; source ADRs 020/021 describe a
  separate unpatched HIP-only candidate, hashed libraries, loader
  paths and reversible canaries, not permanent promotion.
- **Services and containers:** `systemd/user/` contains native
  llama routers and an aiohttp guard; `systemd/containers/` has
  LocalAI utilities, LocalAI Flux, Bifrost and Valkey Quadlets.
  Paths, GPU indices, ports and resource caps are fleet-specific.
  Container images use floating tags; network exposure and
  disabled security labels require review, not blind copying.
  `legacy-localai/compose.yaml` is retired reference material,
  not a current Docker adapter. No podman-static installer is
  present in the tracked source.
- **Control:** `llmctl.sh` implements status, model listing,
  load/solo/unload, backend switching, freeze/thaw, service
  start/stop/restart, logs, GPU inspection and gateway sync.
  It embeds lane names, endpoints, sysfs card numbers and model
  memory floors. Performance-mode writes require privilege;
  they are not a prerequisite for ordinary stack control.
- **Admission:** `llm-guard.py:143-182` locks the fit decision but
  releases the lock before forwarding a load-triggering request.
  The CLI also loads through the internal router directly.
  Generalization must address coordinated admission, not just
  move memory constants to a profile. Production admission does
  not include the experimental in-flight memory/PSI watchdog.
- **Gateway:** `bifrost/config.json` defines provider routes,
  model catalogs/aliases, timeouts, semantic cache and MCP.
  Valkey backs the enabled semantic cache in this fleet; it is
  not evidence that every gateway requires a cache. `llmctl.sh`
  rewrites catalogs in place and restarts Bifrost (`sync-gw`).
  Source `README.md:637-641` and `lode/practices.md:114-122`
  document request-field and rerank passthrough limitations.
  Required gateway support needs per-endpoint compatibility
  checks, not only a chat health check. Credentials remain
  external; cloud routes and MCP are not automatically required.
- **Image generation:** `flux/models/flux.2-klein-4b.yaml` uses
  LocalAI's `stablediffusion-ggml` backend with diffusion, VAE and
  text-encoder artifacts. `systemd/containers/localai-flux.container`
  serves it through LocalAI with Vulkan device settings. This is
  not a standalone stable-diffusion.cpp service. The target
  default is standalone stable-diffusion.cpp; full LocalAI
  mode uses the LocalAI wrapper. Artifact pins, placement and
  memory policy must cover all three models.
- **Models and utility services:** `dgpu/models.ini`,
  `igpu/models.ini` and `utils/models/` contain runtime-specific
  presets for context, KV cache, parallelism, projectors, drafts,
  CPU offload, embeddings, reranking, STT and TTS. These are inputs
  to generalize, not a universal model catalog. Full LocalAI GPU
  chat configuration is in `legacy-localai/` and needs fresh
  qualification; the current fleet is a hybrid deployment.
- **Updates and rollback:** source `lode/practices.md:89-91`
  describes pull/rebuild/restart. Candidate qualification and
  rollback are documented procedures, not a portable transaction
  engine. Source, binaries, libraries, container images, model
  artifacts and service/gateway configuration need coherent
  staged verification and rollback in ctl.
- **Regression seams:** `tests/test_llmctl.py` uses sandboxed
  command stubs; `tests/test_guard.py` uses mocked upstreams and
  local aiohttp test servers. Preserve fail-closed admission and
  error handling when rewriting; these tests were inspected,
  not executed during this inventory.
- **Separate or deferred:** benchmark suites and scoring remain
  outside ctl (`khazlai-bench` boundary). Voxtral, GLiNER/jeff,
  MCP utilities, cloud fallback and experimental backends are
  additional candidates, not implicitly accepted MVP requirements.

Do not copy fleet profiles, credentials, learned footprints,
model weights or local patches into the portable repository.
