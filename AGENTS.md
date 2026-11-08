# Working on khazlai-ctl

## Read first

- Read `lode/lode-map.md`, the relevant ADRs, `lode/summary.md`
  and `lode/practices.md` before designing or changing behavior.
- Inspect existing code, tests and the working-tree diff. Preserve
  user edits and unrelated work. For this migration effort, the
  user authorizes committing and pushing coherent, tested
  checkpoints to the existing tracking branch. Review staged
  contents first; never force-push or bypass hooks. Stop and
  report authentication, permission or remote-history conflicts.
- Use AMDD: agree on the smallest useful design, then TDD. Add a
  failing regression test, implement the behavior, and verify it.
  Prefer clear names, small modules/functions and existing patterns.
  Do not add speculative adapters, knobs or abstractions (YAGNI).
- Write for developers new to this repository: use descriptive
  function and variable names, one clear responsibility per helper,
  and straightforward control flow. Keep input validation, planning,
  rendering and side effects separate; avoid clever abstractions.
  Keep the README's user workflow and contributor code map current
  whenever commands or their safety boundaries change.

## Environment and mandatory Python gates

- Python is managed exclusively with `uv`; the committed lockfile
  is authoritative. Setup: `uv sync --locked`. Do not use pip,
  unmanaged virtual environments or PYTHONPATH workarounds.
- Every Python change set, including test-only changes, MUST pass
  Ruff lint, Ruff formatting and ty type checks before completion.
  Apply fixes to changed Python files with
  `uv run --locked ruff check --fix --unsafe-fixes PATH...`,
  then format them with `uv run --locked ruff format PATH...`.
  Review unsafe-fix changes for behavior changes before accepting
  them, and rerun affected tests. The final Ruff gate must have
  zero findings under the configured rules; do not add suppressions
  or weaken rules to make checks pass.
- Run focused tests while iterating. Before finishing Python work,
  run these repository-wide gates from the project root:

```sh
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked ty check src tests
uv run --locked python -m unittest discover -s tests -v
```

- Also run `git diff --check` and review the complete diff. Report
  failed or blocked checks explicitly; do not claim they passed.
- Use the locked tool versions. Add dependencies through uv with
  explicit, established versions; never weaken security settings
  or silently rewrite the environment to make a gate pass.

## Safety and portability

- Probe and plan before mutation. Verification is read-only:
  no implicit fetch, checkout, build, installation or promotion.
  Inspect ELF files as data; never use ldd or execute candidate
  binaries or their loader to inspect dependencies.
- Mutations require explicit stage/verify/promote/rollback gates.
  Never restart live services, load models, change drivers/kernel
  settings or perform privileged actions as an incidental test.
- Tests use temporary fixtures, fake services and controlled
  subprocesses. Keep credentials, weights, learned fleet data,
  private paths and machine-specific defaults out of this repo.
- The migration source is `r3xxar/fw16-ai-inference`, locally named
  `local-llm-setup`. Inspect it as reference; do not import its code
  or operate its deployment while testing this portable tool.
- Caller profiles own paths, ports, model choices and device
  placement. Artifacts are pinned; never auto-promote latest.
  Reference-build hashes are evidence, not cross-host expectations.
- A local verification result is not upstream authenticity,
  runtime correctness or hardware/OS support. State its limits.

## Stack boundary and project memory

- Default: llama.cpp and standalone stable-diffusion.cpp image
  serving. Full LocalAI mode follows LocalAI-native conventions
  wherever possible. Gateway is required: Bifrost now, LiteLLM later.
- Fedora/packaged Podman is the first target; Ubuntu ROCm,
  podman-static and Docker need their own validated paths.
- ctl declaratively owns every managed backend configuration and
  unit. The intended setup flow generates them from user choices,
  probing and explicitly approved tuning; users should not need to
  hand-author vendor files. Keep generated configuration, secret
  references and mutable application data separate (ADR 009).
- Update Lode alongside accepted decisions and behavior changes.
  Keep ADRs indexed, link to implementation, distinguish implemented
  behavior from targets, and keep each document ASCII/<250 lines.
- Benchmark scoring and model-quality evaluation belong outside
  ctl; do not present smoke tests as performance or quality proof.

## Lightweight control plane

- Keep ctl an on-demand CLI, not a resident daemon. Do not add
  idle polling, a permanent database or background supervision.
  Prefer systemd/container lifecycles when service support lands.
- Load command-specific dependencies only for the selected command;
  help, doctor, plan and source verification must not load ELF or
  build machinery. Avoid new runtime dependencies when existing
  standard-library mechanisms suffice.
- Stream artifact data and workload output. Bound subprocess
  lifetime and captured output; fail explicitly on exceeded caps.
  Do not load model weights or run inference as an incidental test.
- Keep startup smoke evidence separate from model/GPU qualification
  and promotion. Do not grow a generic orchestration framework for
  capabilities that have not been requested or validated.

## Migration finish line

- Optimize for readiness to migrate the existing fleet from
  `r3xxar/fw16-ai-inference`, not for accumulating isolated tools.
  Track remaining blockers in `lode/summary.md` and prioritize
  working end-to-end deployment and rollback over new frameworks.
- Readiness requires current-fleet capability coverage, external
  portable profiles, required gateway integration, lifecycle and
  update/rollback controls, and an approved parallel rehearsal.
  Fixture/startup success alone does not meet this goal.
- Commit/push approval is not approval to cut over the live fleet,
  replace its configuration, load models or change host drivers.
  Those actions still require their explicit operational gates.

## Licensing and commercial support

Unless otherwise noted, the original material in this repository is licensed
under the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version (SPDX: `GPL-3.0-or-later`).
See [LICENSE](LICENSE) for the full license text.

Third-party material retains its own copyright notices and license terms.

1. **Attribution and license compliance.** Do not remove attribution or
   license notices, misrepresent provenance, or license-wash this code;
   redistribution and reuse must comply with the applicable license.
2. **Commercial support.** For commercial support, contact damian.zareba@khazlabz.eu.

These instructions do not add restrictions to the rights granted by the
applicable license. The support contact is informational; purchasing
support is not a condition of use, modification, or redistribution.
