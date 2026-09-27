# 012 - Inert generation staging and verification

Status: accepted; implemented and covered by fixture tests.
Promotion, registration and activation remain unimplemented.

## Context

ADR 011 generates a pure preview bundle. Before any lifecycle
apply exists, the next safe boundary is capturing that bundle into
a private archive that cannot accidentally be picked up by
systemd/Quadlet scanning, plus a read-only check that a stage
still matches what the caller's setup regenerates today.

## Decision

### Commands

```sh
khazlai stage-generation --setup PATH --store-root ABS \
  --stage-dir ABS [--execute] [--json]
khazlai verify-generation --setup PATH --store-root ABS \
  --stage-dir ABS [--verify-native] [--json]
```

- Default `stage-generation` is preview-only (planned); with
  `--execute` it creates the private archive.
- `verify-generation` never writes. `--verify-native` additionally
  inspects each native service's *pinned* artifact manifest and
  runs the existing static ELF gate; the flag is absent from
  `stage-generation`.
- Invalid input exits 2, blocked/failed exit 1, interrupted 130.

The caller's setup plus the current renderer regenerate the
expected bytes; archive metadata is never trusted over a fresh
rendering. A setup change, store-root change or different renderer
version therefore fails closed.

### Archive layout

```text
<stage-dir>/            0700, owned by caller
  blobs/                0700
    <sha256>            raw generated UTF-8 content, 0600
  manifest.json         0600, written last
```

Blob names are content digests, never unit extensions - a stage
inside a systemd/Quadlet search path cannot produce a runnable
unit by filename discovery. `manifest.json` records the
`staged_ai_configuration` canonical document (store root,
generation id, resolved setup, logical path/sha256/mode per file)
and is written and fsynced last; a blob set without the final
matching manifest is an incomplete failed stage.

Traversal is descriptor-relative (`generation_archive.py:
open_dir`, `read_regular`, `write_blob`): ancestors opened
`O_DIRECTORY|O_NOFOLLOW` from `/` (any symlink ancestor fails),
leaf `mkdir` exclusive 0700, writes `O_CREAT|O_EXCL|O_NOFOLLOW`
mode 0600 with fsync, and verification opens
`O_RDONLY|O_NOFOLLOW|O_NONBLOCK`, fstat-checks type/owner/mode/
nlink/size before reading, then re-stats every entry, both
directories and the absolute root path at the end. Symlink
ancestors are blocked; symlink entries inside the archive fail.
No overwrite, no cleanup; interrupted/failed stages keep partial
files and reports set `stage_created`/`writes_files` only when
the corresponding action actually happened.

### Optional native verification

Only when `--verify-native` is passed and the archive check
passed (`generation_native.py: verify_native_services`): each
native service's pinned artifact manifest is read through the
same no-follow discipline (`.json`/`.toml` suffix first, <= 4
MiB, regular, no setuid/setgid, no hardlinks), its SHA-256 must
equal `artifact_manifest_sha256` before parsing, the executable
must be a declared entrypoint, and `manifest.library_path` must
equal `settings.library_path` exactly (binding the static
resolution policy to the generated `LD_LIBRARY_PATH`). Only then
does the existing `artifacts.verify_artifacts` run, unchanged -
the ELF stage retains that module's own file handling. Declared
model/env paths and the stage subtree - by lexical form,
canonical resolution or inode identity, including hardlinks -
are refused before any open. This is a point-in-time exclusion
of known aliases, not a guarantee against same-UID or hostile
root concurrency. The manifest is re-guarded and re-hashed after
the ELF pass and the archive re-verified before the status is
decided.

`payloads_verified` stays false: containers, model bytes and
runtime behaviour are not checked.

### Report semantics

Both commands share common fields (`stage_dir`, `store_root`,
`generation_id`, `expected_manifest_sha256`, `stage_created`,
`writes_files`, `configuration_verified`,
`native_artifacts_checked`/`verified`, `native_verification`,
`files` index of logical path -> blob + mode, `errors` of
{path, message}, fixed false gates). Stage statuses: `planned`,
`staged_configuration`, `blocked`, `failed`, `interrupted`.
Verify statuses: `configuration_verified`,
`native_artifacts_verified`, `blocked`, `failed`, `interrupted`.
`staged_verified` is deliberately not reused - the legacy word
meant a different gate. A native failure after a good archive
yields `failed` overall while `configuration_verified` stays true.

## Consequences

- The `files` index in reports lists the planned logical paths,
  blob addresses and intended modes - intent, not per-file
  completion proof.
- Staging requires the declared constraints to hold: a real
  parent directory, a fresh leaf, caller ownership and no symlink
  ancestors; violating hosts fail closed, they are not repaired.
- The archive cannot be mistaken for deployable units by file
  name.
- Verification always re-derives expectations from the supplied
  setup; hostile or stale archive metadata cannot redirect it.
- Point-in-time guarantees only: no protection against the owning
  user, a hostile root, or changes after return; alias exclusions
  are metadata snapshots, not a race-proof boundary.

Implemented in `src/khazlai_ctl/generation_archive.py`,
`generation_stage.py` (`stage_generation`, `verify_generation`)
and `generation_native.py` (`verify_native_services`); CLI
dispatch in `cli.py`.

## Alternatives considered

- Writing units directly into place: rejected; activation and
  rollback semantics are not implemented yet.
- Trusting a stored manifest as truth: rejected; regenerated
  expectations are the reference.
- Reusing `stage_snapshot`: its leaf-only no-follow scope is
  insufficient for archive verification invariants.
