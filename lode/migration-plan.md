# Migration plan - dependency-ordered

Goal: readiness to begin current-fleet migration; no cutover authority.
Baseline ctl 6b8ccd1 / FW 1968d25 / bench 392b915. The default-trio
approved rehearsal completed (FW ADR 031); full parity is not met.

1. Done - renderer history retention: recorded renderer versions plus
   mixed-version recovery/rollback (ADR 016); byte-preserved historical
   records verified and no unrelated restarts, as tested with fake
   managers; the retained real stopped session verified read-only.
2. In progress - LocalAI utility parity: pinned CPU backend artifacts with
   configurable embeddings, rerank, STT and TTS, plus a tracked
   CPU-chat preset. Exact assets include GGUF, a Whisper directory
   manifest, and ONNX plus sidecars; no backend download on demand.
   Generate config and units from typed intent, keep mutable
   cache/data separate, include all containers in ownership/cleanup,
   and verify gateway routes/capabilities/direct-rerank exception
   against the pinned version. Accept offline fixtures plus an
   isolated approved endpoint rehearsal, not unit text only. Status:
   generation and lifecycle fixtures done (ADR 017); prepared-image
   startup/mount checks and real-input preflight passed (FW ADR 032).
   Approved endpoint rehearsal remains pending.
3. Valkey/semantic cache: typed ephemeral/persistent policy, bounded
   caller budgets, a pinned module-enabled image, API compatibility
   and cache identity/invalidation, effective-config inspection; the
   cache-off bench route is explicit, not assumed.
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
