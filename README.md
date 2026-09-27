# khazlai-ctl

Part of the KhazLAI Stack: <https://gitlab.com/khazlabz/khazlai-ctl>.
Source is Apache-2.0 (`LICENSE`). The GitLab project is public.

A portable local-LLM fleet installer and updater: one tool that
probes a host, plans, stages, validates, promotes and rolls back
inference runtimes, models and supporting services.

## Status

`doctor` exists as a read-only probe
(`khazlai doctor [--json]`); it reports observed host facts
(os-release, kernel, presence of seven toolchain executables)
and prints `Support status: not evaluated`.

`plan` exists as a read-only plan printer
(`khazlai plan --profile PATH --source-dir ABS --build-dir ABS
[--json]`): it validates a versioned llama.cpp HIP build profile
(`.json` or `.toml`, same strict schema) and emits argv-only
CMake command arrays (printed as JSON token
arrays, never copyable shell). It never reads a checkout, never
invokes CMake, and always reports `status: unverified` /
`promotes: false`.

`verify-source` exists as a read-only checkout inspection
(`khazlai verify-source --profile PATH --source-dir ABS
[--json]`): it validates the profile, then runs fixed argv-only
local Git queries to confirm the worktree root, the pinned HEAD
commit, the release tag (release profiles only) and a clean
staged/unstaged/untracked/ignored state. It also hashes tracked
bytes against the pinned tree, including executable modes and
symlink text, rather than trusting Git's stat cache. Configured
content filters, partial clones, sparse checkouts, submodules and
masked index entries fail closed. It never fetches, writes,
checks out or promotes: exit 0 verified, 1 failed inspection,
2 invalid input. Normalized (for example CRLF-converted)
checkouts may fail; symlink targets are not followed or verified.
The result is a point-in-time local observation, not upstream
authentication, artifact verification or host support.

`verify-artifacts` exists as read-only artifact verification
(`khazlai verify-artifacts --manifest PATH [--json]`). The
manifest (JSON or TOML, no profile normalization) pins every
entrypoint, transitive library and interpreter by absolute path
and SHA-256; ctl hashes each pinned file, parses ELF segments as
data (DT_NEEDED, DT_SONAME, DT_RUNPATH, PT_INTERP) and resolves
the static dependency closure under an explicit
`library_path`-then-`DT_RUNPATH` policy. It never runs ldd, a
loader or the artifacts themselves. Exit 0 verified, 1 failed
inspection, 2 invalid manifest.

Every transitive host library and the ELF interpreter must be
pinned explicitly; there are no implicit host defaults. The TOML
below is a schematic example, not a runnable manifest:

```toml
schema_version = 1
kind = "elf_artifact_set"
entrypoints = ["/abs/bin/llama-server"]
library_path = ["/abs/lib"]

[[files]]
path = "/abs/bin/llama-server"
sha256 = "<64 lowercase hex>"

[[files]]
path = "/abs/lib/libggml.so"
sha256 = "<64 lowercase hex>"
```

```sh
uv run --locked khazlai verify-artifacts \
    --manifest /path/to/artifacts.toml --json
```

Static verification limits: no loader cache, default directory,
preload, hardware-capability or `dlopen` resolution; DT_RPATH and
unknown runpath tokens are rejected; hashes are caller-supplied
pins, not provenance; nothing is executed, so this is not runtime
or hardware proof.

`stage-build` exists as the first gated mutation step
(`khazlai stage-build --profile PATH --source-dir ABS
--stage-dir NEW_ABS [--artifact-manifest PATH] [--jobs N]
[--timeout SECONDS] [--execute] [--json]`). The default is a
read-only preview: profile validation, source verification and
sandbox argv planning only. `--execute` is explicit opt-in that
runs the source's own build logic inside a new
bubblewrap-isolated stage slot: pinned snapshot, unshared
user/pid/net/ipc/uts namespaces, read-only host `/usr` toolchain,
clean env, no network, GPU, home or `/opt` exposure. It ends
`built_unverified`, or `staged_verified` only when a
caller-supplied artifact manifest pinning both staged
entrypoints and all linked dependencies passes the static gate.
Observed output hashes are never trusted pins. Exit 0 on
planned/built_unverified/staged_verified, 1 on failed, blocked
or timed-out runs, 2 invalid input, 130 interrupted.

```sh
uv run --locked khazlai stage-build \
    --profile /path/to/profile.json \
    --source-dir /path/to/checked-out-source \
    --stage-dir /path/to/new-stage-slot --json
```

Adding `--execute` runs the source-provided build logic inside
the new sandbox slot; supplying `--artifact-manifest` upgrades
the result to `staged_verified` when the static gate passes:

```sh
uv run --locked khazlai stage-build \
    --profile /path/to/profile.json \
    --source-dir /path/to/checked-out-source \
    --stage-dir /path/to/new-stage-slot \
    --artifact-manifest /path/to/artifacts.toml \
    --execute --json
```

`check-startup` re-verifies a caller-supplied artifact manifest
against an existing stage, then (only with `--execute`) runs the
two pinned staged binaries' fixed `--version` commands inside the
same sandbox with the build tree mounted read-only:

```sh
uv run --locked khazlai check-startup \
    --stage-dir /path/to/stage-slot \
    --manifest /path/to/artifacts.toml \
    --execute --json
```

This is a bounded smoke check, not runtime qualification: no
model load, GPU probe or service start. Command modules load
lazily. Build and startup workload output is streamed under
per-command byte caps and per-operation deadlines (16MiB builds,
64KiB startup). See
`lode/decisions/006-isolated-stage-build.md` and
`lode/decisions/007-bounded-startup-checks.md` for the full
contracts.

`plan-stack` validates a caller-owned `local_ai_stack` profile
(strict schema, standalone mode) and prints a pure, read-only
deployment plan: unit names, dependency ordering, admission-guard
nodes, routes, endpoints and pending checks. It renders nothing,
reads only the profile, and never executes:

```sh
uv run --locked khazlai plan-stack \
    --profile /path/to/stack.toml --json
```

See `lode/decisions/008-whole-stack-deployment-plan.md` for the
profile schema and plan contract.

All Python work is managed exclusively by Astral `uv`
(Python >= 3.11, locked to 3.12 locally):

```sh
uv sync --locked
uv run --locked khazlai doctor --json
# read-only plan against a versioned profile (paths must exist
# only when you later execute the plan yourself):
uv run --locked --project /path/to/khazlai-ctl khazlai plan \
    --profile /path/to/profile.toml \
    --source-dir /abs/source --build-dir /abs/build --json
uv run --locked khazlai verify-source \
    --profile /path/to/profile.toml --source-dir /abs/source --json
```

Offline flags (`--offline`) apply only when artifacts are
already cached; the lockfile (`uv.lock`) is committed truth for
the dev environment.

Lint/type/test gates run through the locked dev dependencies
(`ruff==0.16.9`, `ty==0.0.84` in `uv.lock`):

```sh
uv run --locked ruff check --fix src tests
uv run --locked ruff format src tests
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked ty check src tests
uv run --locked python -m unittest discover -s tests -v
```

Runtime qualification, promotion, rollback and the updater are
not implemented; `verify-artifacts` is static inspection only and
`stage-build` is an isolated opt-in build, not an installer.
Nothing here claims the installer works or that any OS is
validated.

## Intended scope (design boundary)

- `doctor` / `plan`: inspect host capability (GPU arch, ROCm,
  memory headroom) and print a concrete plan without modifying
  the system.
- Fedora first (known ROCm 7.1.1 host baseline -- this is a
  measured baseline, not fresh-install proof). Ubuntu support is
  gated on real hardware validation and an explicit opt-in
  privileged AMD apt repository for ROCm 10 with
  gfx1102/gfx1103 + UMA + cwsr support.
- Pinned builds only: official release tags and nightly commits
  are separate artifacts; server binaries and linked libraries
  are hashed; relocatable installs handle loader paths
  explicitly (e.g. `LD_LIBRARY_PATH` when RUNPATH is absolute).
- Required gateway: Bifrost now, with LiteLLM as a future
  alternative. A gateway-free stack is not the target.
- llama.cpp plus a standalone stable-diffusion.cpp
  (stablediffusion-ggml) image service for FLUX.2 Klein 4B by
  default; full LocalAI mode uses LocalAI's own backends and
  service conventions wherever possible, including image
  generation.
- Updater stages, validates, promotes and rolls back
  LocalAI/Bifrost/container runtime/llama payloads; it never
  auto-promotes `latest`.
- Podman packaged first (Quadlet units); a static fallback is
  used only where capabilities require it. Docker needs a
  different service adapter and is not a Quadlet substitute.
- Consumes an optional versioned fleet-supplied profile
  manifest; it does not import fleet code or hardcode any
  machine-specific ports, models or paths. No credentials ever
  live in this repo.

Project memory lives in `lode/`. See `lode/lode-map.md` for the
map, `lode/summary.md` for the target stack and migration inventory,
and `lode/decisions/001-khazlai-ctl-boundary.md` for the accepted
boundary. The migration source is `r3xxar/fw16-ai-inference`,
locally cloned as `local-llm-setup`; fleet-specific data stays there.

## Next extraction seam

The delivery goal is readiness to migrate the current fleet to ctl.
That goal is not met yet; `lode/summary.md` tracks the remaining
acceptance blockers. Next: native systemd/Quadlet definition
rendering and external-configuration validation, then
lifecycle/update/rollback and approved parallel rehearsal.
Machine-specific values remain in caller-owned profiles, and no
live cutover is implied by publishing tested checkpoints.
