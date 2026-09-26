# khazlai-ctl lode map

## Docs

- `summary.md` -- what the tool is and its invariants
- `terminology.md` -- doctor/plan/stage/promote/rollback, manifest,
  pinned build, canary, Quadlet
- `practices.md` -- AMDD/TDD, safety and pinning rules

## Decisions

- `decisions/001-khazlai-ctl-boundary.md` -- accepted project
  boundary: portable installer+updater, manifest-driven, pinned
  builds, Podman-first, Fedora-first, no `latest` promotion
- `decisions/002-readonly-pinned-build-plan.md` -- `khazlai plan`
  strict profile validator emitting argv-only, always
  unverified, never executes
- `decisions/003-toml-and-json-profiles.md` -- `.toml`/`.json`
  suffix dispatch, TOML null normalization, Python >= 3.11 for
  tomllib

## Not in this repo

- Machine profiles, credentials, model weights, or any copied
  fleet paths/data.
