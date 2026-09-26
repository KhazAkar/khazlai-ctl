# khazlai-ctl

Part of the KhazLAI Stack. Planned home: `gitlab.com/khazlabz/khazlai-ctl`
(private pending license and publication review).

A portable local-LLM fleet installer and updater: one tool that
probes a host, plans, stages, validates, promotes and rolls back
inference runtimes, models and supporting services.

## Status

`doctor` exists as a read-only probe
(`PYTHONPATH=src python3 -m khazlai_ctl doctor [--json]`); it
reports observed host facts (os-release, kernel, presence of
seven toolchain executables) and prints
`Support status: not evaluated`. `plan`, stage/verify/promote/
rollback and the updater are not implemented. Nothing here
claims the installer works or that any OS is validated.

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
