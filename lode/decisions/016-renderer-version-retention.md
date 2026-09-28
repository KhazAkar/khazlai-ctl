# 016 - Renderer version retention for session records

Status: implemented and covered by renderer-selection and mixed-version
session regression tests.

## Context

Previously, session status, stop, recovery and rollback regenerated
each generation from its stored setup with the *current* renderer
defaults. Upgrading renderer output (for example the Bifrost
`file_only_startup` flag) changed rendered bytes and revisions, so
historical records would stop verifying under a newer ctl and could no
longer be recovered or rolled back to byte-identical form. Retaining
the renderer choice in the record fixes verification to what was
actually written.

## Decision

- `generate_stack` gains an explicit `renderer_versions` map covering
  `generation` plus exactly the used components. Supported sets:
  generation {1}, llama_cpp {1}, stable_diffusion_cpp {1}, bifrost
  {2, 3}, localai {1, 2} (ADR 017). The frozen legacy map is
  unchanged. Unknown, missing, extra or wrong-typed versions fail;
  the caller receives a sorted copy and the input is never mutated.
- Current defaults: bifrost renderer 3 keeps absent
  `file_only_startup` meaning `True`; renderer 2 keeps the previous
  absent-means-`False` semantics. Explicit `False`/`True` are honored
  by both. Only the gateway revision changes between v2 and v3.
- Session `record.json` schema 2 adds `renderer_versions`; schema 1
  (no field) is interpreted as frozen legacy: generation 1, llama_cpp
  1, stable_diffusion_cpp 1, bifrost 2. Schema-1 writes must match
  that map for the used components or fail; schema-1 bytes are
  canonical without the new field.
- Loading regenerates with the *recorded* versions. A missing, null,
  malformed or unsupported map fails closed; there is no fallback to
  latest and no rewriting of old records. Reused existing generation
  directories are validated against their recorded schema, so legacy
  generations stay byte-identical.
- The store catalog schema stays 1: it pins files and never
  serializes a whole bundle. `verify_store` accepts an optional
  renderer map for internal callers; CLI flags do not change.

## Consequences

Historical sessions remain verifiable, recoverable and
rollback-capable after renderer upgrades. New explicit applies still
use latest renderers. This is a dependency for future
utility/cache/admission adapters (migration plan step 1). No live
deployment approval is implied.

Retention requires byte-stable renderer implementations for a given
version, including shared helpers, the stack target and input
normalization; it does not claim every future code revision stays
backwards compatible. An unknown or unsupported recorded version still
fails closed. CLI `generate`/`stage`/`publish` keep using latest
renderers; historical recovery/rollback use the recorded map internally;
old inert stages must be restaged after a default-renderer upgrade.

Implementation: `src/khazlai_ctl/generation.py` (`select_renderer_versions`,
`generate_stack`), `src/khazlai_ctl/session_io.py` (`recorded_bundle`,
`record_bytes`), `src/khazlai_ctl/lifecycle.py` (record-scoped bundle
regeneration). Coverage: `tests/test_generation.py`
(`RendererVersionTests`), `tests/test_lifecycle_regressions.py`
(`RendererVersionRetentionTests`).
