# Migration plan - dependency-ordered

Goal: readiness to begin current-fleet migration; no cutover authority.
Baseline ctl 6b8ccd1 / FW 1968d25 / bench 392b915. The default-trio
approved rehearsal completed (FW ADR 031); full parity is not met.

1. Done - renderer history retention: recorded renderer versions plus
   mixed-version recovery/rollback (ADR 016); byte-preserved historical
   records verified and no unrelated restarts, as tested with fake
   managers; the retained real stopped session verified read-only.
2. Bounded rehearsal done - LocalAI utilities: typed generation and
   owned lifecycle cover embeddings, direct rerank, STT, TTS and
   basic CPU chat with pinned backends and exact model assets.
   Approved five-API smoke plus utility-only change/rollback passed
   (ADR 017; FW ADR 032). Nested store publication and STT relative
   directory/launcher cwd fixes are covered by regressions. Speech
   returned a valid WAV with audio/mpeg Content-Type; resolve client
   compatibility before cutover. The old 131072-token preset and
   loaded co-resident model fit remain unqualified.
3. In progress - Valkey/response cache: typed ephemeral policy,
   bounded budgets, pinned module-enabled image, explicit cache
   identity/invalidation and read-only effective-config inspection
   are fixture-covered (ADR 018). Only ephemeral storage is
   supported; no persistence/adoption. Read-only cached-image
   inspection and inert a/b/off stage/publish/preflight passed on a
   private review root; an approved live rehearsal remains pending.
   The cache-off bench route is explicit, not assumed.
4. Admission and model control: shared resource coordination covering
   explicit and autoload, a reservation held through load, unknown
   budgets rejected, no footprints inferred from file bytes,
   serialized unload/freeze, owned cancellation with in-flight
   resource evidence. The current guard releases its lock before
   forwarding: do not port that gap. No resident ctl; any guard is a
   declaratively managed service. Policy budgets stay external;
   benchmark measurements remain separate.
5. Bench exchange: agree the nested v1 wire/runtime guard/cancellation
   with the bench producer first (ADR 015); shared synthetic
   conformance; export, producer return, read-only consumer;
   stale/unknown/partial/resource-stop results reject the affected
   objectives. No grades or tuning thresholds defined here.
6. Guided setup and asset adoption: capability choices, read-only
   host/device probe, approved pins and bounds; preserve user choices;
   no implicit package installs, fetches or promotion. Broad ROCm/HIP
   and vision qualification stays separate from the CPU chat/Vulkan
   image baseline.
7. Whole-fleet migration rehearsal: FW mapping, verified external
   pins, endpoint matrix, residency/cache/admission concurrency,
   service and stack update/failure/recovery/rollback; prepare an
   isolated concrete deployment, then obtain explicit approval.
   Production stays intact until cutover is separately authorized.

Milestones 2-7 need their own small ADR design before implementation;
they are not settled adapters. Utility references: FW
`systemd/containers/localai-utils.container`,
`utils/models/{embeddinggemma-300m,jina-reranker,faster-whisper,piper,granite-4.0-h-tiny-cpu}.yaml`;
cache: `valkey.container` plus Bifrost `config.json`; admission:
`llm-guard.py`, `llmctl.sh`. No private paths or budgets are copied.
Track done/evidence/blockers per step.
