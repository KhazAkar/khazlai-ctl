# 003 - TOML and JSON profile formats

Status: accepted; `khazlai plan` accepts both `.json` and `.toml`
profiles.

## Context

The fleet ships its pinned build profile as TOML
(`ctl.toml`) while the original manifest contract was JSON.
Two formats should not fork the schema: the strict validator in
`plan.py` must see the same normalized dict regardless of
syntax.

## Decision

- `--profile` dispatch is by file suffix only: `.json` parses
  via `json`, `.toml` via stdlib `tomllib`; any other extension
  is rejected (`invalid profile`, rc 2). Nothing is sniffed from
  content.
- TOML has no null, so the loader normalizes before
  `build_plan` sees the manifest: a missing top-level
  `reference_build` becomes `None`, and a missing `source.tag`
  becomes `None` only when `channel` is `nightly` (a release
  still must carry its `vX.Y.Z` tag).
- All other validation is unchanged: same key sets, same value
  constraints, same rejection paths.
- Python >= 3.11 is required for stdlib `tomllib` (was >=3.10);
  the requirement is declared in `pyproject.toml` and reflected
  in `uv.lock`.

## Consequences

- One logical schema, two serializations; a profile can be
  authored in either syntax without losing strictness.
- The normalization is the only TOML-specific compromise --
  missing keys mean null, exactly like the JSON profile's
  explicit `null`.
- Still read-only: no commands execute, no network, no mutation;
  `status: unverified`, `promotes: false`.
