# 017 - CPU LocalAI utility adapter

Status: implemented with fixture and offline-parser coverage.
Prepared image, actual model assets and an approved endpoint
rehearsal remain pending; this is not parity or readiness.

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
- Renderer: `localai` version 2 is current; version 1 is retained
  byte-exact with the known-incorrect `--disable-webui` flag (an
  offline help probe on the prepared candidate image reported
  `unknown flag --disable-webui, did you mean "--disable-web-ui"?`).
  v2 also sets `User=%U`/`Group=%G`, running the service as the
  operator under keep-id so private config and asset mounts are
  readable regardless of the image's build-time `USER` (the prepared
  image intentionally bakes `USER 0`). New candidates use v2;
  existing v1 stages must be regenerated before activation. Legacy
  maps stay frozen (ADR 016).
  Lifecycle treats both supported container components (bifrost,
  localai; valkey stays unsupported) uniformly: each
  gets its own `zz-khazlai.conf` safety override, ownership check,
  Quadlet dry-run membership and container-ID-only cleanup.
- Bifrost exposes `speech`/`transcription` for TTS/STT models;
  rerank stays a direct route. No streaming claims are added.

## Consequences

Utility services are declaratively generated and lifecycle-managed
like the gateway. Model/file pins do not establish model fit; CPU
utility is not admission; the tmpfs is stateless across restarts.
Image preparation, offline startup/mount checks and real-input
preflight passed in the FW16 integration (FW ADR 032). Approved
live endpoint qualification remains the next gate.

Implementation: `src/khazlai_ctl/localai_schema.py`,
`localai_config.py`, `unit_text.py` (`localai_container`), wired in
`generation.py`/`setup_schema.py`/`stack_schema.py`; container
generalization in `lifecycle.py`, `session_io.py`, `preflight.py`,
`backend_config.py` (speech/transcription). Source:
<https://github.com/mudler/LocalAI/tree/b224c96db6f4b87306a33a808650bfce63b12588>
(cli/run.go, core/config, faster-whisper backend, backend options).
Coverage: `tests/test_localai.py`, `tests/test_lifecycle.py`
(FakeManager container generalization).
