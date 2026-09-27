# 008 - Whole-stack profile and pure deployment plan

Status: accepted; implemented as pure planning and covered by
fixture tests. The v1 profile remains a low-level read-only
mechanism under ADR 009: its external `config` references stay
reference-only and a future generator must not repurpose them as
write paths.

## Context

`stage-build`/`check-startup` provide source, static and
startup evidence, not runtime qualification. But
migrating the fleet needs one profile describing the whole stack:
devices, model catalog, services, admission guards, routes and a
gateway. This checkpoint plans that integration intent only: it
renders no unit text, fetches nothing, reads nothing outside the
caller-supplied profile, and never executes.

## Decision

`khazlai plan-stack --profile PATH [--json]` loads a raw
JSON/TOML `local_ai_stack` profile (schema_version 1,
`mode: standalone` only) and returns a deterministic plan:
normalized listeners and endpoints, namespaced names
(`khazlai-<stack>.<node>`) where `unit` is always the systemd
`.service` name and `definition` is the Quadlet `.container`/
native `.service` input file (admission guards get `None`), a
sorted dependency graph (`start_order`, `stop_order`) including derived
`admission_guard` nodes for guarded llama.cpp workers, gateway
dependency wiring for `via: gateway` routes, route records with
upstream/entrypoint URLs, pending `verification_steps`, and fixed
blockers/preconditions. Every report is `status: unverified`,
`executes: false`, `promotes: false`, `deployment_ready: false`.

`stack_schema.py` validates strictly: exact key sets at every
level; kebab ids, `[A-Za-z0-9._:/+-]` catalog/route names, 64-hex
SHA-256 pins, absolute normalized POSIX paths with no `$`/`%`/
control characters; device selectors are single opaque runtime
strings; container payloads require a fully qualified
`registry/repo@sha256:digest` (tags and implicit registries
rejected); listeners are numeric IPs (scoped/mapped IPv6
rejected) with conservative dual-stack port-collision rules;
external configuration, environment file and native artifact
manifest references are never opened.
Component map:

| component             | role     | manager          | model kinds                |
|-----------------------|----------|------------------|----------------------------|
| llama_cpp             | inference| native_systemd   | chat vision embedding rerank |
| stable_diffusion_cpp  | image    | native_systemd   | image                      |
| localai               | utility  | podman_quadlet   | embedding rerank stt tts   |
| bifrost               | gateway  | podman_quadlet   | none (exactly one, CPU)    |
| valkey                | cache    | podman_quadlet   | none (at most one, CPU)    |

Required: >=1 llama_cpp, >=1 stable_diffusion_cpp, exactly one
bifrost, at most one valkey (explicit gateway dependency when
present). Rerank routes must be `direct`; all other kinds must go
`via: gateway`. Models require `weights` for chat/embedding/rerank/stt/tts,
`weights`+`projector` for vision, and `diffusion`+`vae`+`text_encoder`
for image (image assets INSTEAD of weights); shared asset paths must
agree on pins and dedupe into one pending check.

Schematic (every `<sha256>` placeholder must be replaced with an
independently trusted pin; paths and references are examples only
and are never read by the planner - this is not a deployment
recipe):

```toml
schema_version = 1
kind = "local_ai_stack"
name = "example"
mode = "standalone"

[target]
os = "fedora"
container_runtime = "podman"
service_scope = "user"
rocm_version = "7.1.1"

[[devices]]
id = "gpu-a"
backend = "hip"
selector = "0"

[[models]]
id = "chat"
api_name = "chat-model"
kind = "chat"
files = [{ name = "weights", path = "/srv/example/models/chat.gguf", sha256 = "<sha256>" }]

[[models]]
id = "speech"
api_name = "speech-model"
kind = "stt"
files = [{ name = "weights", path = "/srv/example/models/speech.bin", sha256 = "<sha256>" }]

[[models]]
id = "image"
api_name = "image-model"
kind = "image"
files = [
  { name = "diffusion", path = "/srv/example/models/diffusion.gguf", sha256 = "<sha256>" },
  { name = "vae", path = "/srv/example/models/vae.safetensors", sha256 = "<sha256>" },
  { name = "text_encoder", path = "/srv/example/models/encoder.gguf", sha256 = "<sha256>" },
]

[[services]]
id = "worker"
component = "llama_cpp"
listen = { host = "127.0.0.1", port = 19001 }
device = "gpu-a"
models = ["chat"]
depends_on = []
environment_files = []
config = "/srv/example/config/worker.ini"
admission = { required = true, listen = { host = "127.0.0.1", port = 19002 } }
[services.payload]
executable = "/srv/example/bin/llama-server"
artifact_manifest = "/srv/example/pins/worker.toml"

[[services]]
id = "utility"
component = "localai"
listen = { host = "127.0.0.1", port = 19003 }
device = "cpu"
models = ["speech"]
depends_on = []
environment_files = []
config = "/srv/example/config/utility"
admission = { required = false }
[services.payload]
image = "registry.example.invalid/localai@sha256:<sha256>"

[[services]]
id = "image-service"
component = "stable_diffusion_cpp"
listen = { host = "127.0.0.1", port = 19004 }
device = "gpu-a"
models = ["image"]
depends_on = []
environment_files = []
config = "/srv/example/config/image.json"
admission = { required = false }
[services.payload]
executable = "/srv/example/bin/sd-server"
artifact_manifest = "/srv/example/pins/image.toml"

[[services]]
id = "gateway"
component = "bifrost"
listen = { host = "127.0.0.1", port = 19005 }
device = "cpu"
models = []
depends_on = []
environment_files = ["/srv/example/secrets/gateway.env"]
config = "/srv/example/config/bifrost.json"
admission = { required = false }
[services.payload]
image = "registry.example.invalid/bifrost@sha256:<sha256>"

[[routes]]
name = "assistant"
service = "worker"
model = "chat"
via = "gateway"

[[routes]]
name = "transcribe"
service = "utility"
model = "speech"
via = "gateway"

[[routes]]
name = "generate-image"
service = "image-service"
model = "image"
via = "gateway"
```

## Consequences

Planned but unimplemented: unit/Quadlet rendering, image digest
fetch verification, model/config/env-file inspection, admission
controller, host prerequisite probing, runtime qualification, activation and rollback. Secret references
remain paths only; the planner never opens env files or embeds
secret values, and service `config` values are opaque external
references whose vendor formats are unvalidated. Planned guard and
upstream URLs record intent only - nothing is reachable or
rendered yet. `planned` topology is ordering, not health or
readiness proof. The buggy current-fleet guard is modeled as a
named pending node, never copied or bypassed silently.

## Alternatives considered

- Rendering systemd/Quadlet units directly from this checkpoint:
  deferred (the contract must settle before adapters exist).
- Auto-deriving fleet defaults inside ctl: rejected (all
  machine-specific values stay in caller-owned profiles).
- A generic service framework: rejected (fixed component table
  covers the approved stack only).
