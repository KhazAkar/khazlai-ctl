# 014 - Reversible user-session deployment

Status: implemented with fixtures and an approved FW16 live rehearsal
on 2026-09-28: gateway chat/image requests, a chat-only change, runtime
rollback and owned stop passed. Full-fleet migration remains incomplete.
No permission to start the existing fleet or load models is implied.

## Context

Configuration publication is not a running deployment. The next acceptance
target is an isolated default trio beside the existing Fedora fleet, with
a demonstrated configuration change and rollback. More independent
inspection commands alone do not satisfy that target.

## Decision

Implement an on-demand, user-session lifecycle for the standalone
llama.cpp, stable-diffusion.cpp and Bifrost trio. Adopt explicitly pinned
local inputs; do not install packages, fetch weights/images, enable boot
services, change drivers or replace unmanaged units.

The initial lifecycle keeps service IDs, components, listeners and device
placement fixed within a deployment. Configuration/model/payload changes
are supported; topology changes require a separate stack name for now.
Per-service scope must include every changed revision, including gateway
changes. Unchanged services are not restarted unnecessarily.

### Contract

- `preflight --setup PATH --store-root ABS`: read-only local input and
  host-access checks for an already published generation.
- `apply --setup PATH --store-root ABS [--service ID ...] [--execute]`:
  preview by default; execute adopts/registers the session definitions
  and starts the approved scope.
- `rollback --name NAME [--execute]`: preview or select the previous
  recorded setup through the same verification and apply path.
- `stop --name NAME [--service ID ...] [--execute]`: stop only owned
  session services; stopping does not require intact model weights.
- `status --name NAME` and `logs --name NAME --service ID`: inspect
  recorded session units, never guess production unit names.
- `recover --name NAME [--execute]`: explicitly restore the pre-operation
  selection after an interrupted transaction; do not silently resume it.

All reports are versioned JSON with explicit mutation, active-selection,
recovery and qualification fields. Errors, timeouts and interrupts remain
structured. No persistent supervisor is introduced.

### Inputs and readiness

Recheck the configuration store, native manifest pins/ELF bindings, model
SHA-256 pins and cached container digest. Stream model files, never read
external environment-file contents for inspection, and reject aliases
between protected inputs. Adoption is not a build or pin-approval process.

Check Fedora, the user manager, packaged Podman/Quadlet/busctl, session
paths, unit/container conflicts, listener availability and GPU device
access. Manager property reads may omit empty exec arrays even with
`--all`; a typed read-only busctl get-property fallback proves the
omitted value is an empty command array before accepting it, and every
other missing property still fails closed. Runtime `user.control`
drop-ins are accepted only for the runtime default resource files
(`50-CPUWeight.conf`/`50-IOWeight.conf` containing exactly the default
`=100` weight), verified by content with parent revalidation; any other
control file still fails closed. `file_only_startup` limits rapid
gateway startup failures to three starts per 60 seconds.
Report observations and limits: these checks do not establish ROCm
compatibility, model fit, physical GPU placement or model quality.

Actual service starts can load image weights immediately. Execution is
explicit consent to the displayed resource-using operations. No resource
budget is invented from model file size. The real rehearsal requires a
separate operator-approved resource/placement review.

### Registration and state

Use the current user's standard runtime directories only:

- `$XDG_RUNTIME_DIR/khazlai/<stack>/`: private owned state, lock,
  immutable generation definitions/intent, current/previous selection,
  and a bounded pending-operation record.
- `$XDG_RUNTIME_DIR/systemd/user/`: namespaced native/target links.
- `$XDG_RUNTIME_DIR/containers/systemd/`: namespaced Quadlet links.

Validate runtime-directory ownership and bind commands to that user's
manager; reject a mismatched session path. Registration links point through
one owned current-generation link. No files in persistent service search
paths are overwritten. A reboot clears the session registration; published
configuration and external payloads remain.

Prepare and verify a complete generation before switching selection.
Record recovery intent before registering links, stopping services or
switching selection. Verify both filesystem ownership and manager
fragment/source ownership before operating on any unit.

For changes: stop affected units in reverse dependency order, switch the
selection, reload the manager, validate loaded definitions, and start in
dependency order. Preserve the previous intent. An ordinary failed apply
attempts restoration; an interruption retains explicit recovery state.
Do not clear a recovery record unless restoration completes.

Refuse foreign units, registration links and same-named containers rather
than adopt them. Disable Podman's replacement behavior for generated
Bifrost containers. SELinux relabeling, if requested by the generated
mount, is limited to ctl-generated Bifrost configuration, never arbitrary
models, secrets or host paths.

Locks are cooperative and verification is point-in-time, not protection
against root or a hostile process with the same UID. An interrupted
systemctl client can leave a manager job running; recovery must cancel
and settle owned jobs before restoring state.

### Qualification boundary

An applied selection means session activation completed, not that an
inference request succeeded. An opt-in API smoke may load models and must
remain separate from activation and performance/quality evaluation.
Physical GPU placement and safe concurrent residency still require real
host evidence. No automatic production cutover follows fixture success.

Rollback rechecks the previous setup's externally retained payloads and
models. It cannot restore an overwritten external binary, application
data, driver or kernel. A renderer mismatch blocks rather than inventing
historical configuration.

### Safety boundary

A generated runtime drop-in clears both Quadlet `ExecStop`/
`ExecStopPost` and sets `KillMode=control-group`; the merged
effective properties are checked before start. Stop relies on the
manager-owned cgroup; a leftover container may be removed only by
its verified 64-hex ID, never by name or with force/volume
deletion. The override body participates in the gateway revision;
raw name-based Quadlet cleanup is not trusted. Recovery rechecks
raw Quadlet/drop-in conflicts before any manager action. Config
and unit definitions are verified against regeneration; pointer
restoration plus prior-active touched services is exercised;
interrupted partial registration and temporary pointer state are
recoverable. General model/GPU qualification remains outside this evidence.

## Consequences

- fw16-ai-inference supplies a separate rehearsal setup, paths/pins and
  host choices; it does not duplicate the lifecycle implementation.
- Implemented in `src/khazlai_ctl/host.py` (bounded capture,
  runtime-dir validation, manager/image/device facts),
  `session_io.py` (owned session layout, records, links,
  pending journal) and `lifecycle.py` (preflight + orchestration);
  CLI dispatch in `cli.py`; `PodmanArgs=--replace=false` and the
  `relabel=shared` config mount live in `unit_text.py`.
- Existing fleet scripts, units and learned resource data stay untouched.
- Minimal runnable integration precedes package provisioning, guided
  tuning, extra backends and boot-persistent deployment.
- Full migration still needs utility/cache/admission coverage and an
  approved live rehearsal with demonstrated rollback.

## Alternatives

- Manual copy/start instructions: rejected; they leave rollback and
  ownership outside ctl.
- A resident reconciler or generic workflow engine: unnecessary.
- Persistent enablement on the first deployment: deferred until the
  session lifecycle has real-host evidence.

FW16 ADR 031 records the bounded live evidence and initial failures.
The initial pending operation recovered after the typed-property fix.
The successful sequence preserved image/gateway process identities
through the chat change and rollback, then stopped the owned trio.
This is not a benchmark score, universal model-fit claim or fleet cutover.
Recorded generations pin their renderer versions so later ctl upgrades
cannot silently reinterpret them (ADR 016).
