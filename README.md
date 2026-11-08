# khazlai-ctl

A small control tool for planning, verifying and building a local
AI stack on Linux. Home: [gitlab.com/khazlabz/khazlai-ctl](https://gitlab.com/khazlabz/khazlai-ctl) - GPL-3.0-or-later.

**Not yet a migration-ready installer.** The current target is a
Fedora host with packaged Podman and user-scope systemd services
running llama.cpp, standalone stable-diffusion.cpp and Bifrost.
LocalAI utilities, Valkey and admission integration remain pending.
Full LocalAI mode, Ubuntu, Docker, static Podman and LiteLLM
remain unvalidated targets. The default trio passed an approved
FW16 session/API/rollback rehearsal; no boot activation or fleet cutover.

## Intended setup experience (not implemented yet)

The design direction is declarative ownership of the whole stack:
choose capabilities, models and constraints; ctl proposes a
baseline plus granular adjustments and you decide (ADR 009):

probe -> choose -> review -> generate/validate -> activate ->
rollback

Secrets, weights and mutable data stay outside generations.
Guided resolution and [bench evidence exchange](lode/decisions/015-bench-evidence-and-tuning.md)
remain unimplemented; tuning and activation require your approval.

## Start here

All Python work uses `uv` only (Python >= 3.11, locked to 3.12;
`uv run --locked` needs cached deps offline). Host tools are
prerequisites, not provisions: Git, Bubblewrap (sandboxed
builds/startup checks) and a C toolchain plus CMake; khazlai-ctl
does not install them. From the repository root:

```sh
uv sync --locked
uv run --locked khazlai --help
```

## Low-level inputs available today

Today's commands require supplied documents - guided setup is not
implemented; documents are not interchangeable:

| Document | `kind` | Contents | Contract |
|---|---|---|---|
| Stack profile | `local_ai_stack` | services, routes, models, devices, env file *references* | [ADR 008](lode/decisions/008-whole-stack-deployment-plan.md) |
| Setup profile | `local_ai_setup` | typed settings and native manifest pins; generation input | [ADR 011](lode/decisions/011-generated-configuration-contract.md) |
| Build profile | `llama_cpp_hip_build` | pinned source commit/channel and HIP build flags | [ADR 002](lode/decisions/002-readonly-pinned-build-plan.md), [003](lode/decisions/003-toml-and-json-profiles.md) |
| Artifact manifest | `elf_artifact_set` | expected SHA-256 pins for entry points, linked libraries and the interpreter, plus explicit library search paths | [ADR 005](lode/decisions/005-readonly-artifact-verification.md) |

Both JSON and TOML are accepted. Keep real profiles, secrets and
model weights outside this repository; sample paths and `<sha256>`
placeholders in the ADRs are not runnable until replaced. Expected
pins are trusted inputs; observed build hashes never become pins;
`reference_build` pins are not portable. No approval workflow exists
yet.

## Current low-level workflow

Each step says what it reads, writes and what success means. The
source checkout must already exist, be clean and pinned; the stage
*parent* must exist but the leaf must not and must sit outside it.

### 1. Observe the host

```sh
uv run --locked khazlai doctor --json
```
Reports OS, kernel and executable presence only; no GPU/ROCm checks.

### 2. Plan the whole deployment

```sh
uv run --locked khazlai plan-stack --profile /path/to/stack.toml --json
```

Reads only the stack profile. Prints namespaced unit/definition
names, dependency order, admission-guard nodes, routes and pending
verification steps (`unit` = the systemd `.service` name that
would exist; `definition` = native `.service` or Quadlet
`.container` file). Report blockers mean the stack is **not**
deployable even though the command exits 0.

`plan-stack` plans one profile; `compare` previews the difference
between two profiles (repeat `--service` to restrict scope), with
changed nodes/fields, outside-scope changes and availability
impacts - declared settings only, nothing restarts (ADR 010):

```sh
uv run --locked khazlai compare --current /path/to/current.toml \
  --candidate /path/to/new.toml --service worker --json
uv run --locked khazlai generate --setup /path/to/setup.toml \
  --store-root /path/to/store --json
```

`generate` renders `models.ini`, native units, the Bifrost
`config.json` + `.container` and the stack target under stable
per-service revisions as report content only (ADR 011).

```sh
uv run --locked khazlai stage-generation --setup /path/to/setup.toml \
  --store-root /path/to/store --stage-dir /path/to/stage --json
uv run --locked khazlai verify-generation --setup /path/to/setup.toml \
  --store-root /path/to/store --stage-dir /path/to/stage --json
```
Preview first, then `--execute` before verification. This writes
a private archive, not the live store; `--verify-native` also
reads pinned manifests and ELFs (ADR 012).
```sh
uv run --locked khazlai publish-generation --setup /path/to/setup.toml \
  --store-root /path/to/store --stage-dir /path/to/stage --json
uv run --locked khazlai verify-store --setup /path/to/setup.toml \
  --store-root /path/to/store --json
```

`publish-generation` previews; review, repeat with `--execute`,
then run `verify-store`. Use a new or ctl-marked config-only root
with an existing parent. `.template` names keep units unregistered;
no current pointer. Re-runs reuse completed revisions, refuse
drift and retain pending workspaces (ADR 013).

### 3. Inspect build intent and source state (optional)

Standalone diagnostics; `stage-build` repeats the source gate.
`plan` prints build argv without executing it; `verify-source`
hashes tracked state against your pinned commit/tag; no fetch or remote access.

```sh
uv run --locked khazlai plan --profile /path/to/build.toml \
  --source-dir /path/to/checkout --build-dir /path/to/build-output --json
uv run --locked khazlai verify-source --profile /path/to/build.toml \
  --source-dir /path/to/checkout --json
```

### 4. Preview, then explicitly build

```sh
uv run --locked khazlai stage-build --profile /path/to/build.toml \
  --source-dir /path/to/checkout --stage-dir /path/to/new-stage --json
```
The default run validates inputs and the pinned source checkout,
then reports `planned` without creating the stage leaf. Review,
then rerun the **same** command with `--execute`; do not `mkdir`
the leaf first.

`--execute` snapshots pinned tracked files into a private stage
and builds in a Bubblewrap sandbox: read-only source and `/usr`,
no network/home/GPU, clean environment, no unsandboxed fallback.
`--jobs` (1) and `--timeout` (3600 s) bound the build; output is
capped at 16 MiB per command, a cap hit fails with logs retained.
CPU/RAM are not quotas. Success ends `built_unverified`;
`--artifact-manifest` can yield `staged_verified` by hashing
staged bytes against your pins. Nothing is installed.

### 5. Verify artifacts and check startup

```sh
uv run --locked khazlai verify-artifacts --manifest /path/to/artifacts.toml --json
uv run --locked khazlai check-startup --stage-dir /path/to/new-stage \
  --manifest /path/to/artifacts.toml --json
```

`verify-artifacts` is a standalone static check; `check-startup`
repeats it and the manifest must pin both staged binaries and
their library closure. Default is read-only preview;
`--execute` runs the two `--version` commands in the same sandbox
(read-only tree, shared 30 s `--timeout`, 64 KiB caps, stage
unchanged). Not a model load or GPU check.

### 6. Session lifecycle (ADR 014, ADR 016): trio plus optional CPU utility

```sh
uv run --locked khazlai preflight --setup /path/to/setup.toml \
  --store-root /path/to/store --json
uv run --locked khazlai apply --setup /path/to/setup.toml \
  --store-root /path/to/store --json
uv run --locked khazlai apply --setup /path/to/setup.toml \
  --store-root /path/to/store --execute --json
uv run --locked khazlai status --name example --json
uv run --locked khazlai cache-status --name example --json
uv run --locked khazlai logs --name example --service worker --json
uv run --locked khazlai stop --name example --json
uv run --locked khazlai rollback --name example --json
uv run --locked khazlai recover --name example --json
```

Every mutation previews first; add `--execute` after review for
explicit resource consent. State lives under
`$XDG_RUNTIME_DIR/khazlai/<stack>`; nothing enables boot. Apply
registers links and starts only changed or inactive owned units.
Interrupted work holds `pending.json` until `recover --execute` runs
deliberately. Retain your pinned binaries and weights; ctl does not
snapshot or prune them. Topology changes need a new stack name.
Optional CPU utilities use the [ADR
017](lode/decisions/017-localai-utility-adapter.md) contract; a
bounded rehearsal passed five utility APIs and scoped
change/rollback. The ephemeral cache ([ADR
018](lode/decisions/018-response-cache.md)) passed a bounded
direct-mode rehearsal. `cache-status` observes Valkey settings and
reports declared gateway policy; it cannot prove cache hits.

## Read results correctly
| Status | Meaning |
|---|---|
| `planned` | Preview/validation succeeded; nothing was created or run |
| `unverified` (`plan`, `plan-stack`, `compare`) | A plan/diff, not a verified runtime; stack reports retain `deployment_ready: false` |
| `generated_unverified`/`blocked` (`generate`) | Bundle text previewed / unsupported combination refused; nothing written |
| `staged_configuration`/`configuration_verified`/`native_artifacts_verified` (`stage-generation`/`verify-generation`) | Inert archive written / matches regenerated expectations / opt-in native gate passed; not installed (ADR 012) |
| `published_configuration`/`store_verified` (`publish-generation`/`verify-store`) | Config written to the owned store / store matches regenerated expectations; still not activated (ADR 013) |
| `preflight_passed`/`planned`/`applied`/`stopped`/`rolled_back`/`recovered`/`observed`/`logs_read` | Session lifecycle outcomes; `applied` is activation only, not API readiness (ADR 014) |
| `verified` | The requested source or static-artifact gate passed; inspect `operation` to distinguish them |
| `built_unverified` | Sandbox build ran and completed; outputs are not trusted |
| `staged_verified` | Staged pins and the static ELF dependency gate passed |
| `startup_passed` | Both `--version` commands exited 0 in the sandbox; not runtime qualification |

Prefer `--json` for automation: exit 0 can mean a preview, not a
verified result. Exit codes: 0 for success, 2 invalid input,
1 failed/blocked, 130 interruption. `runtime_verified`/`promotes`
stay false.

Troubleshooting: dirty/unpinned checkouts refused; an existing stage
leaf means pick a fresh name; missing `bwrap` or pins block.

## For contributors

Mental model: `CLI -> input validation -> pure plan OR explicit
gated I/O -> report`; modules load per command in `src/khazlai_ctl/`.
Read order:

- `doctor.py` + `tests/test_doctor.py`: smallest read-only command.
- `cli.py`: loaders, argument dispatch, output, exit codes.
- `stack_schema.py`, `stack_plan.py`, `stack_changes.py`,
  `setup_schema.py`, `generation.py`, `generation_checks.py`,
  `backend_config.py`, `unit_text.py`: pure validation/planning/
  preview rendering, no I/O.
- `generation_archive.py`/`generation_stage.py`/`generation_native.py`
  and the `store_*`/`generation_store.py` modules: inert archive IO,
  native pin checks (ADR 012) and store publication (ADR 013).
- `host.py`, `session_io.py`, `preflight.py`, `lifecycle.py`:
  bounded host calls, session state, input/host gates and session
  orchestration (ADR 014); records retain renderer versions
  (ADR 016); `plan.py`/`verify.py`: build argv + proof.
- `artifact_manifest.py`, `elf_reader.py`, `artifacts.py`: pins and
  static ELF analysis; `localai_schema.py`/`localai_config.py`: typed
  LocalAI adapter (ADR 017); `cache_*.py`: Valkey adapter (ADR 018).
- `stage.py`/`stage_snapshot.py`/`build_sandbox.py`/`startup.py`:
  orchestration, snapshots, bounds, smoke; tests use fixtures.
  Start with a failing test; see AGENTS.md gates.

## License

Unless otherwise noted, the original material in this repository is licensed
under the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version (SPDX: `GPL-3.0-or-later`).
See [LICENSE](LICENSE) for the full license text.

Third-party material retains its own copyright notices and license terms.
