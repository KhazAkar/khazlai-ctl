# 011 - Generated configuration and unit contract

Status: accepted; implemented as pure text generation (preview)
covered by fixture tests including offline
systemd-analyze/Quadlet syntax checks. Session activation is covered
by ADR 014. llama.cpp, FLUX.2 stable-diffusion.cpp, Bifrost and
the fixed LocalAI utility adapter (ADR 017) are the supported
generators; nothing here is runtime qualification.

## Context

ADR 009 requires generated backend configuration and units. This
slice adds the typed intermediate input (`local_ai_setup`) and
pure renderers. Backend sources consulted during design (not
fetched at generation time):

- llama.cpp [presets](https://github.com/ggml-org/llama.cpp/blob/master/docs/preset.md)
  and [server options](https://github.com/ggml-org/llama.cpp/blob/873c825611d9cb76427931b5e74642bade4853dd/tools/server/README.md).
- stable-diffusion.cpp [server](https://github.com/leejet/stable-diffusion.cpp/blob/master/examples/server/README.md)
  and [API](https://github.com/leejet/stable-diffusion.cpp/blob/97d29908/examples/server/api.md).
- Bifrost [providers](https://docs.getbifrost.ai/quickstart/gateway/provider-configuration),
  [custom providers](https://docs.getbifrost.ai/providers/custom-providers),
  [config](https://docs.getbifrost.ai/deployment-guides/config-json),
  [stores](https://docs.getbifrost.ai/deployment-guides/config-json/storage),
  [runtime](https://docs.getbifrost.ai/deployment-guides/runtime-contract).
- [Quadlet](https://man.archlinux.org/man/quadlet.5.en.txt).
  On 5.8.7, raw EnvironmentFile paths with spaces split; quote them.

## Input contract

`local_ai_setup` (schema_version 1) shares the ADR 008 shape
except services replace `config` with `settings`, and native
payloads pin their artifact manifest:

- Native `payload` is exactly `executable`, `artifact_manifest`
  and `artifact_manifest_sha256` (64 lowercase hex; a declared
  pin, not observed or verified content). The exported v1
  `resolved_profile` strips it back to the ADR 008 shape.
- `llama_cpp.settings`: exactly `models_max` (integer
  1..assigned-model-count), `autoload` (bool), `library_path`
  (unique absolute normalized directories, no `:`), `models`
  keyed exactly by assigned model ids; each value is exactly
  `context_size`, `gpu_layers`, `parallel`, `threads` (integers
  <= 2147483647; `gpu_layers` allows 0 and must be 0 on CPU,
  others >= 1).
- `stable_diffusion_cpp.settings`: exactly `pipeline` (== `flux2`),
  `offload_to_cpu`, `diffusion_flash_attention`, `vae_tiling`
  (bools), `library_path` (same rules).
- `bifrost` settings are `{}` or exactly `file_only_startup`
  (bool): `true` renders `BIFROST_SKIP_WRITE_CHECK=1` plus a bounded
  restart burst, keeping read-only root/config and both DB stores
  disabled; the FW16 producer selects it. Renderer 2 keeps absent
  as `false` (legacy bytes); renderer 3 defaults absent to `true`
  (ADR 016).
- `localai` utility settings are typed per ADR 017; `{}` is parsed
  but blocked as incomplete. `valkey` stays `{}` and unsupported.

Example (fixture values, not tuning recommendations or runtime
qualification; replace fake pins with trusted values):

```toml
schema_version = 1
kind = "local_ai_setup"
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

[[models.files]]
name = "weights"
path = "/srv/example/models/chat.gguf"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

[[models]]
id = "image"
api_name = "sd-cpp-local"
kind = "image"

[[models.files]]
name = "diffusion"
path = "/srv/example/models/diffusion.gguf"
sha256 = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"

[[models.files]]
name = "vae"
path = "/srv/example/models/vae.safetensors"
sha256 = "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"

[[models.files]]
name = "text_encoder"
path = "/srv/example/models/encoder.gguf"
sha256 = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"

[[services]]
id = "worker"
component = "llama_cpp"
listen = { host = "127.0.0.1", port = 19001 }
device = "gpu-a"
models = ["chat"]
depends_on = []
environment_files = []
admission = { required = false }

[services.payload]
executable = "/srv/example/bin/llama-server"
artifact_manifest = "/srv/example/pins/worker.toml"
artifact_manifest_sha256 = "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"

[services.settings]
models_max = 1
autoload = false
library_path = []

[services.settings.models.chat]
context_size = 4096
gpu_layers = 0
parallel = 1
threads = 2

[[services]]
id = "image-service"
component = "stable_diffusion_cpp"
listen = { host = "127.0.0.1", port = 19004 }
device = "gpu-a"
models = ["image"]
depends_on = []
environment_files = []
admission = { required = false }

[services.payload]
executable = "/srv/example/bin/sd-server"
artifact_manifest = "/srv/example/pins/image.toml"
artifact_manifest_sha256 = "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"

[services.settings]
pipeline = "flux2"
offload_to_cpu = true
diffusion_flash_attention = true
vae_tiling = true
library_path = []

[[services]]
id = "gateway"
component = "bifrost"
listen = { host = "127.0.0.1", port = 19005 }
device = "cpu"
models = []
depends_on = []
environment_files = ["/srv/example/secrets/gateway.env"]
payload = { image = "registry.example.invalid/bifrost@sha256:2222222222222222222222222222222222222222222222222222222222222222" }
admission = { required = false }
settings = { file_only_startup = true }

[[routes]]
name = "assistant"
service = "worker"
model = "chat"
via = "gateway"

[[routes]]
name = "generate-image"
service = "image-service"
model = "image"
via = "gateway"
```


(This is the full test fixture `setup_profile()` shape; a fixture
test parses and generates this exact document.)

## Generation

`generate --setup PATH --store-root ABS [--json]` validates then
renders pure text: `status` is `generated_unverified` or
`blocked` (whole bundle; files empty), exit 0/1, invalid input
exit 2. Blocked reasons: guards, Valkey, incomplete LocalAI
settings/env files/assets, non-loopback listeners, native env files,
CPU SD, non-decimal Vulkan selectors, reserved `default` api_name,
unexpected model assets, or references under `store/services/` and
`store/stacks/`.
Plain output is a file index; `--json` carries full contents.

Rendering (backend_config.py, unit_text.py):

- llama.cpp: `models.ini` named presets plus a native unit
  running `env -i` with a controlled environment and
  --models-preset/--models-max/--(no-)models-autoload/
  --models-dir ""/--offline/--device none (CPU).
- stable-diffusion.cpp: argv in the unit (`--listen-ip`/`--listen-port`,
  assets, `--offload-to-cpu`/`--diffusion-fa`/`--vae-tiling`);
  no vendor config file.
- Bifrost: `config.json` (file-only stores, `khazlai-<service>`
  openai-compatible providers, `dummy` key, allowed_requests from
  routed model kinds) plus a `.container` Quadlet unit (host
  network, Pull=never, `Mount=` config bind, quoted
  `EnvironmentFile=`).
- Units lack `[Install]`; `khazlai-<stack>.target` owns startup.
  Native units require user/mount namespace support; this remains
  a host qualification gate.

Stable revisions: a per-service recipe digest (renderer version,
store root, node declaration with *effective* dependencies,
settings, own models, gateway's generated provider wiring) forms
`store/services/<stack>/<id>/<revision>/...`; the stack target
lives at `store/stacks/<stack>/<generation_id>/...` with
`generation_id` hashed from name/target/revisions/routes/target
text. Unchanged services keep identical paths across
generations. Recipe digests are content identity, not payload
verification or reproducible-build claims.

Resolved documents are emitted: `resolved_setup` (normalized
`local_ai_setup` incl. pins) and `resolved_profile` (v1 shape
with generated `config` paths), so `compare` sees config-path
changes without reading file content.

Implementation: `validate_setup` in `src/khazlai_ctl/setup_schema.py`,
`generate_stack` in `src/khazlai_ctl/generation.py`,
`src/khazlai_ctl/backend_config.py`, `src/khazlai_ctl/unit_text.py`,
`src/khazlai_ctl/generation_checks.py`, `cli.py` `_generate`.

## Consequences

- Deterministic preview enables per-service updates without
  touching unrelated service files.
- The manifest pin makes artifact-manifest identity part of a
  service revision; it is a syntax pin, not verified content or
  authenticity.
- Runtime wiring (Quadlet drop-in locations, systemctl) remains a
  later slice.

## Alternatives considered

- Rendering from ADR 008 `config` references: rejected (opaque
  reads, not write destinations).
- Trusting observed artifact hashes: rejected; declared pins only.
