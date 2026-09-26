# khazlai-ctl terminology

- **doctor**: read-only host capability probe (GPU arch, driver,
  ROCm level, memory/PSI headroom).
- **plan**: the diff between probed capability and a target
  profile; never mutates.
- **stage**: fetch/build a pinned artifact set into a new slot
  without touching the active one.
- **promote**: atomically switch the active pointer after
  validation; the previous slot stays as rollback.
- **rollback**: restore the previous pinned slot.
- **manifest**: versioned, caller-supplied profile describing
  models, caps, device placement and timeouts. khazlai-ctl reads
  it; it does not contain host secrets.
- **pinned build**: server binary plus hashed linked libraries,
  addressed by exact tag/commit and SHA-256.
- **canary**: a bounded, reversible production trial of a
  candidate runtime, with pre-authorized rollback.
- **Quadlet**: systemd unit generation for Podman containers;
  the primary service adapter on Fedora.
