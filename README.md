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

Stage/verify/promote/rollback and the updater are not
implemented. Nothing here claims the installer works or that any
OS is validated.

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
map and `lode/decisions/001-khazlai-ctl-boundary.md` for the
accepted boundary.

## Next extraction seam

Next: read-only verification of the pinned source checkout and
artifact loader dependencies, without building or installing;
keep staging, host changes and promotion behind separate
explicit gates. OS, paths, flags, services, models and route
choices belong to caller-supplied profiles, never hardcoded
here.
