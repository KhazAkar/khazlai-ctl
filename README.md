# khazlai-ctl

A small control tool for planning, verifying and building a local
AI stack on Linux. Project home:
[gitlab.com/khazlabz/khazlai-ctl](https://gitlab.com/khazlabz/khazlai-ctl).
License: Apache-2.0.

**Not yet a migration-ready installer.** The current target is a
Fedora host using packaged Podman and user-scope systemd services
in standalone mode, with a required Bifrost gateway, a standalone
stable-diffusion.cpp image service and optional LocalAI utility
services. Full LocalAI mode, Ubuntu, Docker, static Podman and
LiteLLM are future targets that remain explicitly unvalidated.
Nothing in this tool installs, promotes or cuts over a stack.

## Intended setup experience (not implemented yet)

The design direction is declarative ownership of the whole stack:
you choose capabilities, models and constraints; ctl probes the
host and proposes a setup, with retuning only on explicit opt-in.
ctl will resolve your choices and approved probe/tuning evidence
into a saved manifest, then generate every managed backend
configuration and unit from it. You can inspect/export that record
without having to hand-author it:

probe -> choose -> review -> generate/validate -> activate ->
rollback

Secret values, model weights and mutable application data stay
outside generated generations; no DSL is required. See
[ADR 009](lode/decisions/009-declarative-generated-configuration.md)
for the target lifecycle.

## Start here

All Python work uses `uv` only (Python >= 3.11, locked to 3.12
here). From the repository root:

```sh
uv sync --locked
uv run --locked khazlai --help
```

`uv run --locked` only works offline when the locked dependencies
are already cached. Host tools are prerequisites, not provisions:
Git for source checks, Bubblewrap for sandboxed builds and startup
checks, and a C toolchain plus CMake for actual builds. khazlai-ctl
does not yet install or provision them for you.

## Low-level inputs available today

Today's commands require supplied documents - guided generation is
not implemented yet. Three different documents, not
interchangeable:

| Document | `kind` | Contents | Contract |
|---|---|---|---|
| Stack profile | `local_ai_stack` | services, routes, models, devices, env file *references* | [ADR 008](lode/decisions/008-whole-stack-deployment-plan.md) |
| Build profile | `llama_cpp_hip_build` | pinned source commit/channel and HIP build flags | [ADR 002](lode/decisions/002-readonly-pinned-build-plan.md), [003](lode/decisions/003-toml-and-json-profiles.md) |
| Artifact manifest | `elf_artifact_set` | expected SHA-256 pins for entry points, linked libraries and the interpreter, plus explicit library search paths | [ADR 005](lode/decisions/005-readonly-artifact-verification.md) |

Both JSON and TOML are accepted. Keep real profiles, secrets and
model weights outside this repository. Sample paths and `<sha256>`
placeholders in the ADRs are not runnable until replaced. Expected
pins are trusted inputs you review and supply; hashes observed
from a build never become pins automatically, `reference_build`
records are not portable expectations, and no pin-approval
workflow exists yet.

## Current low-level workflow

Each step below says what it reads, what it writes and what success
means. Replace the `/path/to/...` placeholders with your own
locations: the source checkout must already exist, be clean and
pinned; the stage *parent* must exist, but the stage leaf directory
must not exist yet and must sit outside the source checkout. These
are examples to adapt, not ready-made commands for your fleet.

### 1. Observe the host

```sh
uv run --locked khazlai doctor --json
```

Reports OS, kernel and executable presence only. It does not check
GPU or ROCm compatibility.

### 2. Plan the whole deployment

```sh
uv run --locked khazlai plan-stack --profile /path/to/stack.toml --json
```

Reads only the stack profile. Prints namespaced unit and
definition names, the dependency order, derived admission-guard
nodes, routes and pending verification steps. A `unit` is the
systemd `.service` name that would exist; a `definition` is the
input file that would be rendered (`.container` for Quadlet,
`.service` for native; guards have none). No external config,
environment file or weight is read and no unit text is written.
Blockers in the report mean the stack is **not** deployable even
though the command exits 0.

### 3. Inspect build intent and source state (optional)

These are standalone diagnostics; `stage-build` repeats the source
gate itself, so you do not need to run them manually every time.

```sh
uv run --locked khazlai plan --profile /path/to/build.toml \
  --source-dir /path/to/checkout --build-dir /path/to/build-output --json
uv run --locked khazlai verify-source --profile /path/to/build.toml \
  --source-dir /path/to/checkout --json
```

`plan` prints the build argv without executing it. `verify-source`
hashes the local tracked state against your pinned commit/tag; it
never fetches, checks out or talks to a remote.

### 4. Preview, then explicitly build

```sh
uv run --locked khazlai stage-build --profile /path/to/build.toml \
  --source-dir /path/to/checkout --stage-dir /path/to/new-stage --json
```

The default run validates the inputs and pinned source checkout,
then reports `planned` without creating the stage leaf. It does not
verify future build outputs. Review it, then rerun
the **same** command with `--execute` added. Do not `mkdir` the
stage leaf first; it must not exist.

`--execute` snapshots only the pinned tracked files into a new
private stage and builds in a Bubblewrap sandbox: read-only source
and `/usr`, no network/home/GPU access, clean environment, no
fallback if the sandbox cannot start. `--jobs` (default 1) and
`--timeout` (default 3600 seconds) bound the build; each command's
output is capped at 16 MiB and a cap hit is an explicit failure,
with logs and the report retained. CPU and RAM are not quotas. A
successful build ends `built_unverified`; adding
`--artifact-manifest /path/to/artifacts.toml` can yield
`staged_verified` by hashing staged bytes against your pins, and
observed hashes never become pins. Nothing is installed, restarted
or promoted.

### 5. Verify artifacts and check startup

```sh
uv run --locked khazlai verify-artifacts --manifest /path/to/artifacts.toml --json
uv run --locked khazlai check-startup --stage-dir /path/to/new-stage \
  --manifest /path/to/artifacts.toml --json
```

`verify-artifacts` is a standalone static check for prebuilt
files; `check-startup` repeats the static gate itself, and its
manifest must pin both staged binaries and their library closure.
Its default is a read-only preview. Add `--execute` to run exactly
`llama-server --version` and `llama-bench --version` in the same
sandbox shape: build tree read-only, a shared 30-second total
deadline (`--timeout`), 64 KiB output cap per command, and logs
returned in the report while the stage stays unchanged. This is
not a model load, inference run or GPU check.

### 6. Stop at the current boundary

There is no unit rendering or installation, host provisioning,
model/GPU qualification, activation, update or rollback yet. Do not
work around that with manual `cp`, `systemctl` or `podman run`
commands. The remaining acceptance blockers are tracked in
[lode/summary.md](lode/summary.md); the next planned work is
setup resolution and generation of backend configuration plus
units (ADR 009). Planning and startup success are not production
readiness.

## Read results correctly

| Status | Meaning |
|---|---|
| `planned` | Preview/validation succeeded; nothing was created or run |
| `unverified` (`plan`, `plan-stack`) | A plan, not a verified runtime; stack plans retain `deployment_ready: false` |
| `verified` | The requested source or static-artifact gate passed; inspect `operation` to distinguish them |
| `built_unverified` | Sandbox build ran and completed; outputs are not trusted |
| `staged_verified` | Staged pins and the static ELF dependency gate passed |
| `startup_passed` | The two fixed `--version` commands exited 0 in the sandbox; not runtime qualification |

Prefer `--json` for automation: exit code 0 can mean a preview,
not a verified result. Exit codes: 0 for the success statuses
above, 2 for invalid input, 1 for failed/blocked results (and
`doctor` host errors), 130 for interruption during staging or
startup. `runtime_verified` and `promotes` stay false wherever
they appear.

Troubleshooting:

- Dirty or unpinned source checkout: `verify-source` and
  `stage-build` refuse by design; clean it up first.
- Stage leaf already exists: pick a fresh name; stages are never
  reused or cleaned automatically.
- Missing `bwrap`: the operation reports `blocked`; there is no
  unsandboxed fallback.
- Untrusted or missing pins: verification blocks; it never fills
  pins in for you.

## For contributors

The mental model: `CLI -> input validation -> pure plan OR
explicit gated I/O -> report`. Modules load on demand per command,
so `--help`, `doctor` and `plan` never import the binary parsers
or sandbox machinery.

Suggested read order:

- `src/khazlai_ctl/doctor.py` + `tests/test_doctor.py`: the
  smallest read-only command.
- `src/khazlai_ctl/cli.py`: loaders, argument dispatch, output
  formatting and exit codes.
- `src/khazlai_ctl/stack_schema.py` (shape and cross-reference
  validation) and `src/khazlai_ctl/stack_plan.py` (graph and
  report): pure, no I/O.
- `src/khazlai_ctl/plan.py` (build argv) and
  `src/khazlai_ctl/verify.py` (source proof).
- `src/khazlai_ctl/artifact_manifest.py`, `elf_reader.py` and
  `artifacts.py`: declared pins and static ELF analysis, kept
  separate because binary format handling is specialized.
- `src/khazlai_ctl/stage.py` (orchestration),
  `stage_snapshot.py` (filesystem snapshot), `build_sandbox.py`
  (process isolation and bounds), `startup.py` (version smoke).
- `tests/test_*.py`: disposable fixtures and mocks; a successful
  fixture is exercised before edge cases; there are no live-fleet
  tests.

Start small: write a failing test, implement a small clear helper,
then run the gates - do not add frameworks or generic adapter
architecture. See `AGENTS.md` for the workflow agreement and
`lode/lode-map.md` for where design decisions live and why.

Developer commands (review the unsafe-fix diff before accepting it;
the final gate requires zero findings without new suppressions -
prefer changed paths over `src tests` day to day to avoid unrelated
churn):

```sh
uv run --locked ruff check --fix --unsafe-fixes src tests
uv run --locked ruff format src tests
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked ty check src tests
uv run --locked python -m unittest discover -s tests -v
```
