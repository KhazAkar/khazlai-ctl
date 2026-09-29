"""Fixed LocalAI utility adapter: model document and asset mounts.

The mapping is deliberately small and mechanical. Model paths and
usecases follow the pinned LocalAI source (v4.7.1, commit
b224c96db6f4b87306a33a808650bfce63b12588): FasterWhisper consumes a
relative directory from the prepared launcher's /models cwd;
GGUF/Piper use relative weight paths.
"""

import json

BACKEND_NAMES = {
    "llama_cpp": "llama-cpp",
    "faster_whisper": "faster-whisper",
    "piper": "piper",
}
MODEL_BACKENDS = {
    "chat": "llama_cpp",
    "embedding": "llama_cpp",
    "rerank": "llama_cpp",
    "stt": "faster_whisper",
    "tts": "piper",
}
ASSET_NAMES = {
    "chat": {"weights": "weights.gguf"},
    "embedding": {"weights": "weights.gguf"},
    "rerank": {"weights": "weights.gguf"},
    "stt": {
        "weights": "model.bin",
        "config": "config.json",
        "tokenizer": "tokenizer.json",
        "vocabulary": "vocabulary.json",
        "preprocessor": "preprocessor_config.json",
    },
    "tts": {"weights": "voice.onnx", "config": "voice.onnx.json"},
}
_USECASES = {
    "chat": "chat",
    "embedding": "embeddings",
    "rerank": "rerank",
    "stt": "transcript",
    "tts": "tts",
}


def asset_mounts(models):
    """Sorted (host source path, container destination) pairs."""
    mounts = []
    for model in models:
        files_by_name = {entry["name"]: entry["path"] for entry in model["files"]}
        for role, filename in ASSET_NAMES[model["kind"]].items():
            mounts.append(
                (files_by_name[role], "/models/" + model["id"] + "/" + filename)
            )
    return sorted(mounts)


def model_document(record, models, *, legacy_absolute_stt=False):
    """Return the YAML-compatible JSON model list for one service."""
    items = []
    for model in sorted(models, key=lambda m: m["id"]):
        kind = model["kind"]
        knobs = record["settings"]["models"][model["id"]]
        relative = model["id"] + "/" + ASSET_NAMES[kind]["weights"]
        model_path = relative
        if kind == "stt":
            # faster-whisper resolves request.Model relative to the launcher
            # cwd (/models); loader rejects absolute paths upstream.
            model_path = ("/models/" if legacy_absolute_stt else "") + model["id"]
        item = {
            "name": model["api_name"],
            "backend": BACKEND_NAMES[MODEL_BACKENDS[kind]],
            "parameters": {"model": model_path},
            "threads": record["settings"]["threads"],
            "gpu_layers": 0,
            "f16": False,
            "known_usecases": [_USECASES[kind]],
        }
        if kind in ("chat", "embedding", "rerank"):
            item["context_size"] = knobs["context_size"]
        if kind == "embedding":
            item["embeddings"] = True
        if kind == "rerank":
            item["reranking"] = True
        if kind == "chat":
            item.update(
                {
                    "cache_type_k": knobs["cache_type_k"],
                    "cache_type_v": knobs["cache_type_v"],
                    "flash_attention": str(knobs["flash_attention"]).lower(),
                    "template": {
                        "use_tokenizer_template": knobs["use_tokenizer_template"]
                    },
                }
            )
            item["parameters"].update(knobs["sampling"])
            item["options"] = [
                "use_jinja:" + str(knobs["use_tokenizer_template"]).lower()
            ]
            spec = knobs["speculation"]
            if spec["type"] == "ngram_mod":
                item["options"] += [
                    "spec_type:ngram-mod",
                    "spec_ngram_mod_n_min:" + str(spec["min"]),
                    "spec_ngram_mod_n_max:" + str(spec["max"]),
                ]
        items.append(item)
    return json.dumps(items, sort_keys=True, indent=2, allow_nan=False) + "\n"
