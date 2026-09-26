# khazlai-ctl summary

khazlai-ctl is the KhazLAI Stack installer+updater: probe,
plan, stage, validate, promote and roll back a local LLM stack
(llama runtimes, LocalAI, Bifrost, container runtime) on Linux
hosts.

## Current state

- `doctor` implemented (`src/khazlai_ctl/doctor.py`, `cli.py`):
  read-only host fact collection with fixed JSON schema; unit
  tests cover structure, missing tools and os-release failure.
- `plan` implemented (`src/khazlai_ctl/plan.py`, loader in
  `cli.py`): strict profile validation for `.json` and `.toml`
  (normalized to the same schema) plus argv-only
  configure/build commands; read-only, always `unverified`,
  never promotes. Requires Python >= 3.11 (stdlib `tomllib`).
- Staging, promotion and the updater are NOT implemented.

## Invariants

- Read-only probing first; every mutation is a reversible stage /
  verify / promote / rollback cycle.
- Pinned artifacts only; hashes pinned for executables and their
  linked libraries; `latest` is never auto-promoted.
- No unattended privileged actions; capability gates are
  verified on real hardware before a platform is claimed.
- Machine-specific data enters only via a versioned manifest
  supplied by the caller; nothing machine-local is baked in.
- No secrets, model weights or private fleet paths in the repo.
