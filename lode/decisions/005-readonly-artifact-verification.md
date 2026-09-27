# 005 - Read-only artifact and static dependency verification

Status: accepted; implemented and covered by static ELF fixture tests.

## Context

`verify-source` proves a pinned checkout, not the built outputs.
The next boundary is local artifact identity and static ELF
dependency closure: no binary, loader or ldd is ever executed.

## Decision

`khazlai verify-artifacts --manifest PATH [--json]` loads a raw
JSON/TOML document (no profile normalization) with strict schema:
`schema_version: 1`, `kind: "elf_artifact_set"`, nonempty unique
`entrypoints`, unique absolute normalized `library_path` entries,
and nonempty `files` records of `{path, sha256}` (64 lowercase
hex). All paths are absolute, normalized, nonempty and free of
NUL/newline/CR/colon/`$`. Every entrypoint must name a pinned
`files` record. Invalid manifests exit 2; inspection failures exit
1; verified exits 0.

`elf_reader.inspect_elf` (`src/khazlai_ctl/elf_reader.py`)
canonicalizes a pinned path, opens O_NOFOLLOW regular files only,
streams SHA-256 against the declared pin before parsing, then reads
ELF data via pyelftools segment APIs. Only ET_EXEC/ET_DYN with at
least one PT_LOAD, at most one PT_DYNAMIC and one PT_INTERP, and
in-bounds segment ranges are accepted. Needed names, SONAME,
RPATH/RUNPATH and the interpreter are recorded; audit/filter/config
dynamic tags, duplicate singletons and duplicate NEEDED fail.
PT_DYNAMIC entries are parsed only within p_filesz and must
terminate at a bounded DT_NULL; dynamic strings are decoded only
from bytes DT_STRTAB/DT_STRSZ map through PT_LOAD, and section
string tables never override the dynamic pointer. PT_INTERP reads
are bounded to p_filesz. $ORIGIN expands only as an exact token;
SONAME owners must agree with filename resolution and one needed
name may not resolve to different pinned files. A stat snapshot
is rechecked before success; changes fail closed.

`artifacts.verify_artifacts` (`src/khazlai_ctl/artifacts.py`)
inspects every declared file, rejects duplicate canonical aliases,
requires executable entrypoints, then resolves each DT_NEEDED via
explicit `library_path` first, then the object's own DT_RUNPATH
with `$ORIGIN`/`${ORIGIN}` expansion. RPATH, relative or
unsupported-token runpaths, glibc-hwcaps directories, unpinned first
candidates, cross-directory library aliases, conflicting name
resolutions, ambiguous SONAMEs and architecture-mismatched
dependencies all fail. PT_INTERP must pin a canonical path;
cross-directory interpreter aliases are allowed only without
RPATH/RUNPATH. Everything is parsed as data; nothing executes.

## Consequences

A verified report means declared files hash to their pins and the
static closure resolves under the declared policy. It is not
runtime proof, loader-cache/dlopen coverage, symbol-version
compatibility, source-build provenance or hardware support.
Manifest pins come only from the caller; no Fedora reference
hashes are inferred or reused. There is no installer side effect.

## Alternatives considered

- ldd or executing the loader for dependency data: rejected; it
  runs untrusted code paths and answers a different question.
- Inferring trusted pins from observed bytes: rejected; pins must
  be caller-supplied or verification means nothing.
- Skipping an unpinned first candidate to reach a later pinned
  one: rejected; that diverges from deterministic loader order.
