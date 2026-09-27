# 010 - Scoped stack change previews

Status: accepted; implemented as read-only comparison and covered
by fixture tests.

## Context

Applying ADR 009 needs a way to preview what a candidate stack
profile would change - per service or across the whole stack -
before any rendering or switching exists. `plan-stack` already
produces a pure plan; comparing two plans gives the change
boundary without touching services, files or payloads.

## Decision

`compare --current CURRENT --candidate CANDIDATE [--service ID
...] [--json]` builds both plans (existing strict validation) and
adds a `transition` section to the candidate report
(`operation: compare_stack`; `plan-stack` stays single-input and
rejects `--against`/`--service` - comparison is a separate
responsibility, the earlier combined form was removed without an
alias):

```sh
uv run --locked khazlai compare \
  --current /path/to/stack-old.toml \
  --candidate /path/to/stack-new.toml \
  --service worker --json
```

Entry points: `stack_changes.compare_stack_profiles`
(`src/khazlai_ctl/stack_changes.py:168`) and the `compare` handler
(`src/khazlai_ctl/cli.py:176`).

- Comparison is declared settings only (`basis:
  declared_profiles_only`); both profiles must name the same
  logical stack and mode. Host-target differences are reported
  separately as `host_changes` and always require whole-stack
  scope.
- Each node's comparison spec covers its declaration fields plus
  the full model records it references (so a shared model pin
  propagates to every consumer), its admission listener owned by
  the parent worker, and its routes: the gateway tracks full
  gateway-route records plus the model `kind` (a kind change at the
  same `api_name` changes the exposed catalog); compute services
  track `name`, `service`, `model` and `via` of their own routes;
  guards track none and instead track `upstream` (their worker's
  endpoint).
- `--service` selects logical services; ownership covers the union
  of both plans, so a node id repurposed from a declared service
  to a derived guard (or vice versa) requires both logical owners
  in the selection; a guard belongs to its
  worker's scope. Changed nodes outside the selection appear in
  `outside_scope` and flip the transition to
  `scope_expansion_required` (still exit 0 - a preview, not a
  failure).
- `availability_impacts` lists unchanged nodes that transitively
  depend on changed ones, computed on the old and new graphs
  independently (the union of two DAGs may cycle, so each is
  traversed separately; traversal still passes through other
  changed nodes, excluding them only as impact targets). These
  nodes may lose availability but have no declared configuration
  difference; the preview does not request restarts.
- `changed_stop_order`/`changed_start_order` are the existing
  topological orders filtered to changed nodes - topology, not
  commands.
- The transition always reports `external_content_checked: false`,
  `running_state_checked: false`, `activation_ready: false` and
  `requires_approval: true`; scope satisfaction is never approval.

## Consequences

- A worker's internal listener change touches only that worker and
  its guard's `upstream`; an admission listener change also
  touches `gateway.routes`; a shared device selector change marks
  every consumer service.
- Removing a service shows `removed` plus the gateway's route and
  dependency changes; the reverse comparison shows `added`, which
  is planning input for rollback, not a rollback.
- Unrelated services stay out of every order and change list, so
  recording a new generation does not imply restarting them.
- Same-path content changes are invisible by design;
  `external_content_checked` says so.

## Alternatives considered

- Field-level diff of rendered unit text: impossible - rendering
  is not implemented and must not be faked.
- Hash-based snapshots of managed files: deferred (that is drift
  detection, a different mechanism requiring filesystem reads).
- Auto-selecting the scope from the diff: rejected; the caller
  declares intent and the preview reports expansion needs.
