# 017 - CPU LocalAI utility adapter

Status: a bounded approved rehearsal passed all five utility APIs
(embedding, rerank, speech, transcription, chat), a utility-only
context switch and rollback on a prepared four-service stack.
Remaining before migration/cutover: the gateway speech response
carries a valid WAV body under an `audio/mpeg` Content-Type -
client compatibility unresolved - plus model fit, performance and
concurrency qualification.

## Context

The migration needs LocalAI utility capabilities (CPU chat,
embeddings, rerank, STT, TTS) beside the standalone trio. Source was
pinned to LocalAI `b224c96db6f4b87306a33a808650bfce63b12588`
(core `cli/run.go`, `core/config/model_config.go`,
`model_config_loader.go`, `backend/python/faster-whisper/backend.py`,
`core/backend/options.go`, `core/backend/tts.go`). Backends are
separate packages; nothing assumes the base image ships them.

## Decision

- `localai` gains the `chat` kind (still CPU-only). The payload image
  accepts a bare `sha256:<64-hex>` local image ID in addition to the
  existing `repo@sha256:digest` form. A local ID adopts an already
  cached image only; it never pulls. The registry digest remains the
  preferred portable reference. The cached-ID check proves presence,
  not path/ABI or API readiness; the image must still provide
  `/local-ai`, `/usr/bin/env` and the selected `run.sh` backends.
- Typed settings only: `threads`, `max_active_backends`,
  `scratch_size_mib`, `backend_paths` (exactly the used roles mapped
  to `/opt/khazlai/backends/<name>/run.sh`) and per-model `models`
  knobs (`context_size`; chat adds `cache_type_k/v`, the typed
  `flash_attention` boolean rendered as the LocalAI `"true"`/`"false"`
  string field, `use_tokenizer_template`, `speculation` none or
  ngram_mod min<=max, `sampling` temperature/top_p/top_k). Empty `{}`
  is parsed but blocked by generation checks as incomplete.
- Fixed model package per kind (no external directory mounts):
  chat/embedding/rerank use `<id>/weights.gguf`; STT uses
  `model.bin`+`config.json`+`tokenizer.json`+`vocabulary.json`+
  `preprocessor_config.json`; TTS uses `voice.onnx`+`voice.onnx.json`.
  Only model assets are bind-mounted; backends live inside the image.
  The generated models directory contains an empty placeholder at each
  mount destination so the leaf exists below the read-only /models
  bind; the real asset mounts mask it read-only.
- The unit runs `/usr/bin/env -i` with a fixed clean environment
  (offline flags, `LOCALAI_DISABLE_ASSISTANT=true`, PATH/HOME/TMPDIR
  only), read-only root, a bounded `/tmp` tmpfs (`noexec`, sized by
  `scratch_size_mib`), read-only model mounts, no GPU,
  no env files, `--disable-*` flags for galleries/webui/agents/MCP,
  and `--external-grpc-backends` sorted by role. The kong flag name
  for the assistant flag was not verified offline, so the environment
  variable form is used instead.
- Renderer: `localai` version 3 is current. Versions 1 and 2 remain
  byte-exact for retained generations (ADR 016). Version 1 has the
  known-invalid `--disable-webui` flag; version 2 fixes
  `--disable-web-ui` and explicitly sets `User=%U`/`Group=%G` under
  keep-id. Both retain the absolute STT path rejected by pinned
  LocalAI `ModelConfig.Validate`. Version 3 uses a relative STT
  directory; prepared faster-whisper launchers must change cwd to
  `/models` because that backend consumes `request.Model` rather than
  joined `ModelFile`. New candidates use v3; historical generations
  are never rewritten.
- Lifecycle treats both supported container components (bifrost,
  localai; valkey stays unsupported) uniformly: each
  gets its own `zz-khazlai.conf` safety override, ownership check,
  Quadlet dry-run membership and container-ID-only cleanup.
- Bifrost exposes `speech`/`transcription` for TTS/STT models;
  rerank stays a direct route. No streaming claims are added.

## Consequences

Utility services are declaratively generated and lifecycle-managed
like the gateway. Model/file pins do not establish model fit; CPU
utility is not admission; the tmpfs is stateless across restarts.
Image preparation, offline startup/mount checks, real-input preflight
and the bounded five-API/utility-switch/rollback rehearsal passed in
the FW16 integration (FW ADR 032). Speech Content-Type compatibility
and broader co-residency qualification remain open.

Implementation: `src/khazlai_ctl/localai_schema.py`,
`localai_config.py`, `unit_text.py` (`localai_container`), wired in
`generation.py`/`setup_schema.py`/`stack_schema.py`; container
generalization in `lifecycle.py`, `session_io.py`, `preflight.py`,
`backend_config.py` (speech/transcription). Source:
<https://github.com/mudler/LocalAI/tree/b224c96db6f4b87306a33a808650bfce63b12588>
(cli/run.go, core/config, faster-whisper backend, backend options).
Coverage: `tests/test_localai.py`, `tests/test_lifecycle.py`
(FakeManager container generalization).
