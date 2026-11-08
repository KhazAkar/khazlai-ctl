# khazlai-ctl practices

- **AMDD/TDD**: write the design decision (ADR) and the failing
  test before the feature. A capability is supported only when a
  test exercises it on real hardware or a faithful fixture.
- **Safety first**: `doctor`/`plan` never mutate; mutations
  always go through stage / verify / promote / rollback. Privileged
  actions require explicit opt-in and are never unattended.
- **Pinned everything**: releases and nightlies are addressed by
  commit + SHA-256; no floating channels, no `latest`.
- **YAGNI**: direct work at the migration readiness goal with
  fixed component adapters, not frameworks; unvalidated platforms
  stay explicitly unsupported.
- **Toolchain rule**: all pre-v1 work is Python managed
  exclusively by `uv` (`uv sync --locked`, `uv run --locked
  ...`); never pip, unmanaged venvs or PYTHONPATH invocations in
  docs. A Rust/Go implementation is an optional v1-or-later
  decision, not scheduled now.
- **Dev tools**: `ruff==0.16.9` and `ty==0.0.84` are locked
  project dev dependencies; gates run via `uv run --locked
  ruff ...`, `uv run --locked ty ...` and
  `uv run --locked python -m unittest ...`. Every Python change,
  tests included, must pass Ruff lint, Ruff format and ty before
  completion; see `AGENTS.md` for the full working agreement,
  including the lightweight control-plane constraints. Use Ruff's
  --fix --unsafe-fixes workflow and review its changes;
  the final gate requires zero findings without new suppressions.
- **Maintainability**: write for developers new to this repo -
  descriptive names, one responsibility per helper, and the
  README's user workflow and code map kept current when commands
  or safety boundaries change.
- **Declarative ownership**: ctl generates all managed backend
  configuration and units from resolved user intent; users should
  not hand-author vendor files (ADR 009).
- **Host honesty**: a platform is "supported" only after the
  gate checks have passed on that hardware class; baselines are
  measured, not assumed.
- Keep docs ASCII-only and under 250 lines; update `lode-map.md`
  whenever a decision is added.

## Licensing

- Original project material: `GPL-3.0-or-later`; see `../LICENSE`.
- Preserve third-party notices and license terms.
- Attribution/compliance guidance and commercial support: `../AGENTS.md`.
