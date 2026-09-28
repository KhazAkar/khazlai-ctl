"""Strict LocalAI utility-service settings validation.

Only a fixed, typed subset of LocalAI tuning is accepted; everything else
is rejected so generated units stay reviewable and reproducible.
"""

import math
from copy import deepcopy

from .stack_schema import _exact_keys, _path

_MAX_INT = 2147483647
_ROLE_BACKENDS = {
    "chat": "llama_cpp",
    "embedding": "llama_cpp",
    "rerank": "llama_cpp",
    "stt": "faster_whisper",
    "tts": "piper",
}
_CACHE_TYPES = {"f16", "q8_0", "q4_0"}
_CHAT_KEYS = {
    "context_size",
    "cache_type_k",
    "cache_type_v",
    "flash_attention",
    "use_tokenizer_template",
    "speculation",
    "sampling",
}
_SETTINGS_KEYS = {
    "threads",
    "max_active_backends",
    "scratch_size_mib",
    "backend_paths",
    "models",
}
_BACKEND_PATH_FORBIDDEN = ("\\", '"', "'", ":", ",", "%")


def _strict_int(value, label, low=1, high=_MAX_INT):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an integer")
    if not low <= value <= high:
        raise ValueError(f"{label} out of range")
    return value


def _strict_bool(value, label):
    if not isinstance(value, bool):
        raise TypeError(f"{label} must be a boolean")
    return value


def _bounded_number(value, label, low, high):
    # check range before isfinite so oversized ints cannot overflow float math
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{label} out of range")
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    return value


def _speculation(value):
    if not isinstance(value, dict):
        raise TypeError("speculation must be an object")
    if value == {"type": "none"}:
        return deepcopy(value)
    _exact_keys(value, {"type", "min", "max"}, "speculation")
    if value["type"] != "ngram_mod":
        raise ValueError("speculation type must be 'none' or 'ngram_mod'")
    _strict_int(value["min"], "speculation.min")
    _strict_int(value["max"], "speculation.max")
    if value["min"] > value["max"]:
        raise ValueError("speculation.min exceeds speculation.max")
    return deepcopy(value)


def _sampling(value):
    if not isinstance(value, dict):
        raise TypeError("sampling must be an object")
    _exact_keys(value, {"temperature", "top_p", "top_k"}, "sampling")
    _bounded_number(value["temperature"], "sampling.temperature", 0, 2)
    _bounded_number(value["top_p"], "sampling.top_p", 0, 1)
    if value["top_p"] == 0:
        raise ValueError("sampling.top_p must be greater than 0")
    _strict_int(value["top_k"], "sampling.top_k", low=0)
    return deepcopy(value)


def _chat_settings(knobs):
    _exact_keys(knobs, _CHAT_KEYS, "chat model settings")
    _strict_int(knobs["context_size"], "context_size")
    for key in ("cache_type_k", "cache_type_v"):
        if knobs[key] not in _CACHE_TYPES:
            raise ValueError(f"{key} must be one of {sorted(_CACHE_TYPES)}")
    _strict_bool(knobs["flash_attention"], "flash_attention")
    _strict_bool(knobs["use_tokenizer_template"], "use_tokenizer_template")
    _speculation(knobs["speculation"])
    _sampling(knobs["sampling"])
    return deepcopy(knobs)


def _backend_path(value, label):
    _path(value, label)
    if not value.startswith("/opt/khazlai/backends/") or not value.endswith("/run.sh"):
        raise ValueError(f"{label} must be /opt/khazlai/backends/<name>/run.sh")
    if any(char in value for char in _BACKEND_PATH_FORBIDDEN):
        raise ValueError(f"{label} contains an unsafe character")
    return value


def localai_settings(service_id, settings, assigned, models_by_id):
    """Validate LocalAI utility settings; `{}` is incomplete (blocked later)."""
    if not isinstance(settings, dict):
        raise TypeError(f"service {service_id} settings must be an object")
    if settings == {}:
        return {}
    _exact_keys(settings, _SETTINGS_KEYS, f"service {service_id} settings")
    _strict_int(settings["threads"], "threads")
    _strict_int(settings["scratch_size_mib"], "scratch_size_mib")
    _strict_int(
        settings["max_active_backends"], "max_active_backends", 1, len(assigned)
    )
    used_roles = {models_by_id[m]["kind"] for m in assigned}
    paths = settings["backend_paths"]
    if not isinstance(paths, dict):
        raise TypeError("backend_paths must be an object")
    _exact_keys(paths, {_ROLE_BACKENDS[r] for r in used_roles}, "backend_paths")
    for backend, path in paths.items():
        _backend_path(path, f"backend_paths.{backend}")
    models = settings["models"]
    if not isinstance(models, dict):
        raise TypeError("models must be an object")
    _exact_keys(models, set(assigned), "models settings")
    for model_id in assigned:
        kind = models_by_id[model_id]["kind"]
        knobs = models[model_id]
        if not isinstance(knobs, dict):
            raise TypeError(f"model {model_id} settings must be an object")
        if kind == "chat":
            _chat_settings(knobs)
        elif kind in ("embedding", "rerank"):
            _exact_keys(knobs, {"context_size"}, f"model {model_id} settings")
            _strict_int(knobs["context_size"], "context_size")
        else:
            _exact_keys(knobs, set(), f"model {model_id} settings")
    return deepcopy(settings)
