# 018 - Disposable Valkey and explicit response-cache policy

Status: implemented. A bounded direct-mode rehearsal passed on the
FW16 stack (FW ADR 033): miss/hit on two namespaces, namespace-bound
rollback, cache-off native forwarding and stop/recovery, all inside
explicit scope. True semantic mode remains fixture-only pending a
separate qualification; persistence is unsupported.

Renderer: valkey version 2 is current. Version 1 remains byte-frozen
for retained generations; its `Tmpfs=...mode=0700,uid=%U,gid=%G` is
rejected by Podman's tmpfs option parser at unit start, so v1 cannot
run. Version 2 uses `mode=1777` (private tmpfs, no host volume) under
keep-id; the operator-owned unixsocketperm 700 still restricts the
socket. The offline Quadlet parser accepts v1, so this defect was
only caught by a real (failed) start - dry-run parsing does not
validate mount options. A bounded container probe verified /data
write/read as the operator UID under keep-id with mode=1777.

## Evidence and scope

The source fleet uses Bifrost's semantic_cache plugin with dimension 1
and no embedding provider: direct hash lookup, not semantic matching.
Read-only inspection found the declared Valkey maxmemory was not effective.
Generate a configuration file rather than an argv containing empty strings.
The original fleet is not changed by this adapter.

The cached Bifrost binary's Go build metadata identifies
plugins/semanticcache v1.6.4 and framework v1.7.1. Reviewed source:
semanticcache at 561b5b705efa9df78554282ecfcec57786ae146d, framework
at fcf1e396ecefef3105bb82429a8df84cb6e4740b. Both direct and semantic
modes use the Redis vector store's FT.* index interface; plain Valkey
without search support is insufficient.

## Declarative inputs

- Valkey settings are exactly storage, maxmemory_mib, memory_max_mib,
  eviction_policy, scratch_size_mib, search_module.
- storage is exactly {"mode": "ephemeral"}. Save and appendonly are off;
  /data is bounded tmpfs, with no host directory or named volume.
  Persistent cache adoption, backup and data rollback are unsupported.
  This is deliberate: the current fleet disables cache persistence.
- Budgets are explicit positive integers; memory_max_mib must exceed
  maxmemory_mib plus scratch_size_mib. This is an input sanity check,
  not a claim of sufficient headroom for module overhead or workload.
  eviction_policy is allkeys-lru or noeviction. search_module is an
  absolute image path to a .so, with only portable path characters.
  The image must contain valkey-server, valkey-cli and that pinned module.
- CPU, loopback, pinned image and no environment files are required.
  A clean-env entrypoint bypasses the image's automatic module discovery.
  The unit is read-only with explicit operator UID/GID and memory/swap
  limits; only the selected search module is loaded.
- Bifrost retains {} and file_only_startup compatibility. Optional
  response_cache is exactly {"mode": "off"}, or an enabled policy with
  mode (direct/semantic), service, ttl_seconds,
  conversation_history_threshold and epoch. Semantic mode additionally
  requires embedding_service, embedding_model, dimension and threshold.
  No model, similarity threshold, TTL or memory budget is inferred.
- Enabled mode requires a managed Valkey dependency and file-only
  gateway startup without environment files. An explicit policy,
  including mode off, keeps that requirement so a benchmark-off
  declaration cannot be overridden by an environment file.
  Semantic mode requires an
  assigned embedding model exposed through this gateway, dimension > 1,
  and a finite threshold in (0, 1]. Direct mode fixes dimension 1 and
  an empty embedding provider. Modes never silently fall back.

## Generated behavior and identity

Valkey renderer 2 generates valkey.conf and a Quadlet. Its config fixes
loopback binding, protected mode, foreground execution, stdout logging,
save "", appendonly no, /data, the chosen memory/eviction settings and
loadmodule. Lifecycle ownership, pinned-image preflight, safety overrides
and verified-ID cleanup include Valkey alongside other managed containers.

Bifrost renderer 5 explicitly emits plugins=[] and omits the
vector_store block when off: the pinned binary rejects a vector_store
section without a concrete type even when disabled. Enabled mode
generates the plugin and Redis connection from typed intent.
cache_by_model/provider are true; exclude_system_prompt is false.
Version 2/3/4 output remains frozen, including v4's invalid disabled
vector_store block; historical renderer selection cannot silently
discard newly declared cache policy.

The cache namespace is khazlai_ plus SHA-256 of canonical resolved setup,
store root and selected renderer versions. This deliberately includes all
pinned models, payloads, tuning, routes and cache policy, including epoch.
Input ordering is normalized. It is configuration identity, not runtime
identity or evidence that the cache is working.

Changing a serving input changes the gateway's cache namespace and revision.
A service-only update then fails scope review unless the gateway is also
selected. Rollback restores the old namespace only with its matching setup.
No cache content is snapshotted, migrated, deleted or promised to survive a
restart; old indices may occupy memory until the disposable cache restarts.
Use an explicit epoch change to invalidate identical-input cache reuse.

## Observation and benchmark boundary

cache-status --name STACK is read-only. It holds the session read lock,
verifies recorded definitions and active Valkey ownership, then runs only
CONFIG GET and MODULE LIST through the verified container ID. Both
queries go through the private unixsocket `/data/valkey.sock`, not
the TCP listener: host networking would let an unrelated process
answer the port. It checks
the effective configuration against generated expectations and requires the
declared search module. Ownership/identity is rechecked after inspection.
It never executes CONFIG SET, clears data, loads a model or repairs state.
The report separates observed Valkey settings from declared gateway policy.
It cannot establish Bifrost's effective plugin configuration or cache
hits; endpoint rehearsals remain separate evidence.

Bench must use an explicitly cache-off generation or an explicitly selected
direct backend route when response caching would invalidate measurement.
An assumed bypass header is not a contract. The gateway remains part of the
stack; direct measurement does not authorize bypassing admission guards.
Prompt/KV caches are separate. ctl/bench wire adapters remain a later slice.

## Acceptance

Use fixture tests for strict schema rejection, generated directives, nested
store publication, cache identity/invalidation, historical renderer bytes,
scoped changes, interrupted recovery, rollback and foreign ownership.
Use the real offline Quadlet parser. No real model/cache endpoint is an
incidental test. A future approved isolated rehearsal must verify effective
Valkey settings, search commands, misses/hits, off behavior, stale-evidence
rejection and scoped rollback, using pinned inputs and reviewed resources.
Semantic relevance and false-positive policy require separate evidence.

Rehearsal notes: StartLimitIntervalSec=60/StartLimitBurst=3 count
intentional scoped starts too, so rapid apply/rollback sequences can
leave a unit rate-limited and block rollback or recovery until the
window expires; the approved run paced gateway transitions at 65
seconds. ctl does not pace operations or reset rate limits itself.
Cache content is not snapshotted; a restored namespace may hit
unchanged entries until expiry, but no data restore is promised.
