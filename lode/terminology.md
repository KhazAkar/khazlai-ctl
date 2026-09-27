# khazlai-ctl terminology

These terms describe the target lifecycle; current commands
implement only parts of it.

- **doctor**: read-only host probe; today reports OS, kernel and
  executable presence. Richer GPU/ROCm/memory probing is planned.
- **intent**: user choices and operating constraints.
- **resolved setup**: intent plus approved probe/tuning evidence,
  fixed for rendering.
- **plan**: the diff between probed capability and a target
  profile; never mutates.
- **stage**: fetch/build a pinned artifact set into a new slot
  without touching the active one.
- **promote**: atomically switch the active pointer after
  validation; the previous slot stays as rollback.
- **rollback**: restore the previous qualified generation; does
  not implicitly restore mutable application data.
- **manifest**: a versioned record of the resolved desired state.
  The target experience generates it from choices and probes;
  current commands still require a supplied document. It does not
  contain host secrets.
- **generation**: a recorded deployment candidate containing the
  resolved inputs, pinned artifact references and generated
  configuration/units; not edited in place.
- **drift**: managed output diverging from the recorded
  generation.
- **pinned build**: server binary plus hashed linked libraries,
  addressed by exact tag/commit and SHA-256.
- **canary**: a bounded, reversible production trial of a
  candidate runtime, with pre-authorized rollback.
- **Quadlet**: systemd unit generation for Podman containers;
  the primary service adapter on Fedora.
