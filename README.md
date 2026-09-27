# khazlai-ctl

A small control tool for planning, verifying and building a local
AI stack on Linux. Project home:
[gitlab.com/khazlabz/khazlai-ctl](https://gitlab.com/khazlabz/khazlai-ctl).
License: Apache-2.0.

**Not yet a migration-ready installer.** The current target is a
Fedora host with packaged Podman and user-scope systemd services
in standalone mode: a required Bifrost gateway, a standalone
stable-diffusion.cpp image service and optional LocalAI utility
services. Full LocalAI mode, Ubuntu, Docker, static Podman and
LiteLLM remain unvalidated future targets. Nothing here installs,
promotes or cuts over a stack.

## Intended setup experience (not implemented yet)

The design direction is declarative ownership of the whole stack:
you choose capabilities, models and constraints; ctl probes and
proposes a setup, with retuning only on explicit opt-in.
ctl will resolve your choices and approved evidence into a saved
manifest, then generate every managed backend configuration and
unit from it - inspectable, never hand-authored:

probe -> choose -> review -> generate/validate -> activate ->
rollback

ctl proposes a sensible baseline and granular adjustments with its
evidence; you make the final tuning and activation decisions. It
supports per-service and whole-stack changes without restarting
unrelated services. Secret values, model weights and mutable data stay
outside generations; no DSL required. See
[ADR 009](lode/decisions/009-declarative-generated-configuration.md).
Generation is already implemented as preview (`generate`, ADR
011); guided resolution is not.

## Start here

All Python work uses `uv` only (Python >= 3.11, locked to 3.12
here). From the repository root:

```sh
uv sync --locked
uv run --locked khazlai --help
```
`uv run --locked` only works offline with cached dependencies.
Host tools are prerequisites, not provisions: Git, Bubblewrap
(sandboxed builds/startup checks) and a C toolchain plus CMake.
khazlai-ctl does not install or provision them for you.

## Low-level inputs available today

Today's commands require supplied documents - guided setup is not
implemented. These documents are not interchangeable:

| Document | `kind` | Contents | Contract |
|---|---|---|---|
| Stack profile | `local_ai_stack` | services, routes, models, devices, env file *references* | [ADR 008](lode/decisions/008-whole-stack-deployment-plan.md) |
| Setup profile | `local_ai_setup` | typed settings and native manifest pins; generation input | [ADR 011](lode/decisions/011-generated-configuration-contract.md) |
| Build profile | `llama_cpp_hip_build` | pinned source commit/channel and HIP build flags | [ADR 002](lode/decisions/002-readonly-pinned-build-plan.md), [003](lode/decisions/003-toml-and-json-profiles.md) |
| Artifact manifest | `elf_artifact_set` | expected SHA-256 pins for entry points, linked libraries and the interpreter, plus explicit library search paths | [ADR 005](lode/decisions/005-readonly-artifact-verification.md) |

Both JSON and TOML are accepted. Keep real profiles, secrets and
model weights outside this repository; sample paths and `<sha256>`
placeholders in the ADRs are not runnable until replaced. Expected
pins are trusted inputs you supply; observed build hashes never
become pins automatically, `reference_build` records are not
portable, and no pin-approval workflow exists yet.

## Current low-level workflow

Each step says what it reads, writes and what success means.
Replace `/path/to/...` with your locations: the source checkout
must already exist, be clean and pinned; the stage *parent* must
exist but the stage leaf must not yet exist and must sit outside
the source checkout. Examples to adapt, not ready-made commands.

### 1. Observe the host

```sh
uv run --locked khazlai doctor --json
```
Reports OS, kernel and executable presence only; no GPU/ROCm
checks.

### 2. Plan the whole deployment

```sh
uv run --locked khazlai plan-stack --profile /path/to/stack.toml --json
```

Reads only the stack profile. Prints namespaced unit/definition
names, dependency order, admission-guard nodes, routes and pending
verification steps. A `unit` is the systemd `.service` name that
would exist; a `definition` is the renderable input file
(`.container` for Quadlet, `.service` for native; guards have
none). No external config, env file or weight is read and no unit
text is written. Report blockers mean the stack is **not**
deployable even though the command exits 0.

`plan-stack` plans one profile. A separate `compare` command
previews the difference between two profiles; repeat `--service`
to restrict the scope:

```sh
uv run --locked khazlai compare --current /path/to/current.toml \
  --candidate /path/to/new.toml --service worker --json
```

Declared settings only (no files, running state or tuning):
changed nodes/fields, changes outside the selected scope and
availability impacts for unchanged dependents - nothing restarts
and a satisfied scope is not approval. See ADR 010.

A `local_ai_setup` document can be rendered as pure preview:

```sh
uv run --locked khazlai generate --setup /path/to/setup.toml \
  --store-root /path/to/store --json
```

It prints the `models.ini` presets, native units, the Bifrost
`config.json` + `.container` and the stack target under stable
per-service revisions - all as content in the report; nothing is
written, started or activated (`generated_unverified` keeps the
qualification blockers). Unsupported shapes exit 1 (`blocked`),
invalid input exits 2. See ADR 011.

### 3. Inspect build intent and source state (optional)

Standalone diagnostics; `stage-build` repeats the source gate.

```sh
uv run --locked khazlai plan --profile /path/to/build.toml \
  --source-dir /path/to/checkout --build-dir /path/to/build-output --json
uv run --locked khazlai verify-source --profile /path/to/build.toml \
  --source-dir /path/to/checkout --json
```

`plan` prints build argv without executing it; `verify-source`
hashes tracked state against your pinned commit/tag - no fetch,
checkout or remote access.

### 4. Preview, then explicitly build

```sh
uv run --locked khazlai stage-build --profile /path/to/build.toml \
  --source-dir /path/to/checkout --stage-dir /path/to/new-stage --json
```
The default run validates inputs and the pinned source checkout,
then reports `planned` without creating the stage leaf (it does
not verify future outputs). Review it, then rerun the **same**
command with `--execute`. Do not `mkdir` the stage leaf first.

`--execute` snapshots pinned tracked files into a new private
stage and builds in a Bubblewrap sandbox: read-only source and
`/usr`, no network/home/GPU, clean environment, no unsandboxed
fallback. `--jobs` (default 1) and `--timeout` (3600 s) bound the
build; output is capped at 16 MiB per command and a cap hit is an
explicit failure, logs retained. CPU/RAM are not quotas. Success
ends `built_unverified`; `--artifact-manifest` can yield
`staged_verified` by hashing staged bytes against your pins.
Nothing is installed, restarted or promoted.

### 5. Verify artifacts and check startup

```sh
uv run --locked khazlai verify-artifacts --manifest /path/to/artifacts.toml --json
uv run --locked khazlai check-startup --stage-dir /path/to/new-stage \
  --manifest /path/to/artifacts.toml --json
```

`verify-artifacts` is a standalone static check; `check-startup`
repeats the static gate and its manifest must pin both staged
binaries and their library closure.
Default is a read-only preview. Add `--execute` to run
`llama-server --version` and `llama-bench --version` in the same
sandbox: read-only build tree, shared 30 s deadline (`--timeout`),
64 KiB per command, logs returned, stage unchanged. Not a model
load, inference run or GPU check.

### 6. Stop at the current boundary

`generate` is text preview only - no apply/installation, host
provisioning, model/GPU qualification, activation, update or
rollback yet. Do not work around that with manual `cp`,
`systemctl` or `podman run` commands. Remaining blockers are in
[lode/summary.md](lode/summary.md); next planned work is lifecycle
apply/update/rollback plus guided setup resolution (ADR 009/011).
Generation previews and startup success are not readiness.

## Read results correctly

| Status | Meaning |
|---|---|
| `planned` | Preview/validation succeeded; nothing was created or run |
| `unverified` (`plan`, `plan-stack`, `compare`) | A plan/diff, not a verified runtime; stack reports retain `deployment_ready: false` |
| `generated_unverified`/`blocked` (`generate`) | Bundle text previewed / unsupported combination refused; nothing written |
| `verified` | The requested source or static-artifact gate passed; inspect `operation` to distinguish them |
| `built_unverified` | Sandbox build ran and completed; outputs are not trusted |
| `staged_verified` | Staged pins and the static ELF dependency gate passed |
| `startup_passed` | Both `--version` commands exited 0 in the sandbox; not runtime qualification |

Prefer `--json` for automation: exit 0 can mean a preview, not a
verified result. Exit codes: 0 for the success statuses, 2 for
invalid input, 1 for failed/blocked (and `doctor` host errors),
130 for interruption during staging or startup.
`runtime_verified` and `promotes` stay false wherever emitted.

Troubleshooting:

- Dirty/unpinned source checkout: `verify-source`/`stage-build`
  refuse by design; clean it first.
- Stage leaf exists: pick a fresh name; stages are never reused.
- Missing `bwrap`: reports `blocked`; no unsandboxed fallback.
- Untrusted/missing pins: verification blocks; pins are never
  auto-filled.

## For contributors

Mental model: `CLI -> input validation -> pure plan OR explicit
gated I/O -> report`; modules load on demand per command.
Modules live in `src/khazlai_ctl/`; read order:

- `doctor.py` + `tests/test_doctor.py`: smallest read-only command.
- `cli.py`: loaders, argument dispatch, output, exit codes.
- `stack_schema.py`, `stack_plan.py`, `stack_changes.py`,
  `setup_schema.py`, `generation.py`, `generation_checks.py`,
  `backend_config.py`, `unit_text.py`: pure validation/planning/
  preview rendering, no I/O.
- `plan.py` (build argv) and `verify.py` (source proof).
- `artifact_manifest.py`, `elf_reader.py`, `artifacts.py`: pins
  and static ELF analysis (binary handling is specialized).
- `stage.py` (orchestration), `stage_snapshot.py` (snapshot),
  `build_sandbox.py` (isolation/bounds), `startup.py` (smoke).
- `tests/test_*.py`: fixtures/mocks only; no live-fleet tests.

Start small: failing test, a small clear helper, then the gates.
See `AGENTS.md` and `lode/lode-map.md`. Developer commands
(review unsafe-fix diffs first; zero findings required):

```sh
uv run --locked ruff check --fix --unsafe-fixes src tests
uv run --locked ruff format src tests
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked ty check src tests
uv run --locked python -m unittest discover -s tests -v
```
