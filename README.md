# khazlai-ctl

A small control tool for planning, verifying and building a local
AI stack on Linux. Home: [gitlab.com/khazlabz/khazlai-ctl](https://gitlab.com/khazlabz/khazlai-ctl).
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
proposes a setup, with retuning only on explicit opt-in. ctl will
resolve your choices and approved evidence into a saved manifest,
then generate every managed backend configuration and unit from
it - inspectable, never hand-authored:

probe -> choose -> review -> generate/validate -> activate ->
rollback

ctl proposes a sensible baseline and granular adjustments with its
evidence; you make the final tuning and activation decisions. It
supports per-service and whole-stack changes without restarting
unrelated services. Secret values, model weights and mutable data
stay outside generations; no DSL required. See
[ADR 009](lode/decisions/009-declarative-generated-configuration.md).
Generation + inert staging are implemented (ADR 011/012); guided
resolution is not.

## Start here

All Python work uses `uv` only (Python >= 3.11, locked to 3.12
here; `uv run --locked` needs cached dependencies offline). Host
tools are prerequisites, not provisions: Git, Bubblewrap
(sandboxed builds/startup checks) and a C toolchain plus CMake;
khazlai-ctl does not install them. From the repository root:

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
pins are trusted inputs you supply; observed build hashes never
become pins automatically; `reference_build` pins are not portable.
No pin-approval workflow exists yet.

## Current low-level workflow

Each step says what it reads, writes and what success means. The
source checkout must already exist, be clean and pinned; the stage
*parent* must exist but the leaf must not yet exist and must sit
outside the source checkout.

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
would exist; `definition` = native `.service` or Quadlet `.container`). No
external config, env file or weight is read. Report blockers mean
the stack is **not** deployable even though the command exits 0.

`plan-stack` plans one profile; `compare` previews the difference
between two profiles (repeat `--service` to restrict scope):

```sh
uv run --locked khazlai compare --current /path/to/current.toml \
  --candidate /path/to/new.toml --service worker --json
```

Declared settings only (no files, running state or tuning):
changed nodes/fields, outside-scope changes and availability
impacts - nothing restarts and a satisfied scope is not
approval. See ADR 010.

A `local_ai_setup` document can be rendered as pure preview:

```sh
uv run --locked khazlai generate --setup /path/to/setup.toml \
  --store-root /path/to/store --json
```

It prints the `models.ini` presets, native units, the Bifrost
`config.json` + `.container` and the stack target under stable
per-service revisions - all as report content; nothing is written,
started or activated (`generated_unverified` keeps the blockers).
Unsupported shapes exit 1, invalid input 2. See ADR 011.

```sh
uv run --locked khazlai stage-generation --setup /path/to/setup.toml \
  --store-root /path/to/store --stage-dir /path/to/stage --json
uv run --locked khazlai verify-generation --setup /path/to/setup.toml \
  --store-root /path/to/store --stage-dir /path/to/stage --json
```

Review the stage preview, then repeat with `--execute` before
verification. This writes a private archive, not the live store.
`verify-generation` reads the archive; adding `--verify-native`
also reads pinned native manifests and ELF files (ADR 012).

### 3. Inspect build intent and source state (optional)

Standalone diagnostics; `stage-build` repeats the source gate.
`plan` prints build argv without executing it; `verify-source`
hashes tracked state against your pinned commit/tag - no fetch or
remote access.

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
(read-only tree, shared 30 s `--timeout`, 64 KiB caps, logs
returned, stage unchanged). Not a model load or GPU check.

### 6. Stop at the current boundary

`generate`/`stage-generation`/`verify-generation` reach preview +
inert archive only - no installation, host provisioning,
model/GPU qualification, activation, update or rollback yet. Do
not work around that with manual `cp`, `systemctl` or `podman
run`. Remaining blockers are in
[lode/summary.md](lode/summary.md); next planned work is lifecycle
apply/update/rollback plus guided setup resolution (ADR
009/011/012). Generation previews and startup success are not
readiness.

## Read results correctly
| Status | Meaning |
|---|---|
| `planned` | Preview/validation succeeded; nothing was created or run |
| `unverified` (`plan`, `plan-stack`, `compare`) | A plan/diff, not a verified runtime; stack reports retain `deployment_ready: false` |
| `generated_unverified`/`blocked` (`generate`) | Bundle text previewed / unsupported combination refused; nothing written |
| `staged_configuration`/`configuration_verified`/`native_artifacts_verified` (`stage-generation`/`verify-generation`) | Inert archive written / matches regenerated expectations / opt-in native gate passed; not installed (ADR 012) |
| `verified` | The requested source or static-artifact gate passed; inspect `operation` to distinguish them |
| `built_unverified` | Sandbox build ran and completed; outputs are not trusted |
| `staged_verified` | Staged pins and the static ELF dependency gate passed |
| `startup_passed` | Both `--version` commands exited 0 in the sandbox; not runtime qualification |

Prefer `--json` for automation: exit 0 can mean a preview, not a
verified result. Exit codes: 0 for the success statuses, 2 for
invalid input, 1 for failed/blocked (and `doctor` host errors),
130 for interruption. `runtime_verified` and `promotes` stay
false wherever emitted.

Troubleshooting: dirty/unpinned checkouts are refused; an existing
stage leaf means pick a fresh name; missing `bwrap` reports
`blocked`; untrusted/missing pins block verification.

## For contributors

Mental model: `CLI -> input validation -> pure plan OR explicit
gated I/O -> report`; modules load on demand per command and live
in `src/khazlai_ctl/`. Read order:

- `doctor.py` + `tests/test_doctor.py`: smallest read-only command.
- `cli.py`: loaders, argument dispatch, output, exit codes.
- `stack_schema.py`, `stack_plan.py`, `stack_changes.py`,
  `setup_schema.py`, `generation.py`, `generation_checks.py`,
  `backend_config.py`, `unit_text.py`: pure validation/planning/
  preview rendering, no I/O.
- `generation_archive.py`, `generation_stage.py`,
  `generation_native.py`: inert archive IO + opt-in native pin
  checks (ADR 012).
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
