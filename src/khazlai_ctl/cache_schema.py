"""Fixed Valkey cache and gateway response-cache validation.

Deliberately narrow: ephemeral-only storage, explicit budgets and no
inferred threshold or dimension. Specified by ADR 018.
"""

import math
import re
from copy import deepcopy

from .stack_schema import _exact_keys, _fail, _identifier, _path

_MAX_INT = 2147483647
_MODULE_PATH = re.compile(r"/[A-Za-z0-9_./-]+\.so")

_VALKEY_KEYS = {
    "storage",
    "maxmemory_mib",
    "memory_max_mib",
    "eviction_policy",
    "scratch_size_mib",
    "search_module",
}


def _int_range(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an integer")
    if not low <= value <= high:
        _fail(f"{label} out of range")


def valkey_settings(service_id, settings):
    if settings == {}:
        return {}
    _exact_keys(settings, _VALKEY_KEYS, f"service {service_id} settings")
    storage = settings["storage"]
    if not isinstance(storage, dict):
        raise TypeError("storage must be an object")
    _exact_keys(storage, {"mode"}, "storage")
    if storage["mode"] != "ephemeral":
        raise ValueError("only ephemeral cache storage is supported")
    for key in ("maxmemory_mib", "memory_max_mib", "scratch_size_mib"):
        _int_range(settings[key], key, 1, _MAX_INT)
    if (
        settings["memory_max_mib"]
        <= settings["maxmemory_mib"] + settings["scratch_size_mib"]
    ):
        _fail("memory_max_mib must exceed maxmemory_mib + scratch_size_mib")
    if settings["eviction_policy"] not in ("allkeys-lru", "noeviction"):
        _fail("unsupported eviction_policy")
    module = settings["search_module"]
    if not isinstance(module, str):
        raise TypeError("search_module must be a string")
    _path(module, "search_module")
    if not _MODULE_PATH.fullmatch(module):
        _fail("search_module must be an absolute .so path")
    for char in ("%", "'", '"', " "):
        if char in module:
            _fail("search_module contains unsupported characters")
    return deepcopy(settings)


def bifrost_settings(service_id, settings):
    if settings == {}:
        return {}
    if not isinstance(settings, dict):
        raise TypeError(f"service {service_id} settings must be an object")
    if not set(settings) <= {"file_only_startup", "response_cache"}:
        _fail(f"service {service_id} settings keys mismatch")
    if "file_only_startup" in settings and not isinstance(
        settings["file_only_startup"], bool
    ):
        raise TypeError("file_only_startup must be a boolean")
    if "response_cache" not in settings:
        return deepcopy(settings)
    cache = settings["response_cache"]
    if not isinstance(cache, dict):
        raise TypeError("response_cache must be an object")
    mode = cache.get("mode")
    if not isinstance(mode, str):
        raise TypeError("response_cache mode must be a string")
    if mode == "off":
        _exact_keys(cache, {"mode"}, "response_cache")
        return deepcopy(settings)
    if mode not in ("direct", "semantic"):
        _fail("unsupported response_cache mode")
    keys = {
        "mode",
        "service",
        "ttl_seconds",
        "conversation_history_threshold",
        "epoch",
    }
    if mode == "semantic":
        keys |= {"embedding_service", "embedding_model", "dimension", "threshold"}
    _exact_keys(cache, keys, "response_cache")
    _identifier(cache["service"], "response_cache service")
    _identifier(cache["epoch"], "response_cache epoch")
    _int_range(cache["ttl_seconds"], "ttl_seconds", 1, _MAX_INT)
    _int_range(
        cache["conversation_history_threshold"],
        "conversation_history_threshold",
        1,
        _MAX_INT,
    )
    if mode == "semantic":
        _identifier(cache["embedding_service"], "embedding_service")
        _identifier(cache["embedding_model"], "embedding_model")
        _int_range(cache["dimension"], "dimension", 2, _MAX_INT)
        threshold = cache["threshold"]
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise TypeError("threshold must be a number")
        if not 0 < threshold <= 1 or not math.isfinite(threshold):
            _fail("threshold must be finite within (0, 1]")
    return deepcopy(settings)


def validate_cache_links(services, models_by_id, routes):
    gateway = next(s for s in services if s["component"] == "bifrost")
    caches = [s for s in services if s["component"] == "valkey"]
    declared = "response_cache" in gateway["settings"]
    policy = gateway["settings"].get("response_cache", {"mode": "off"})
    mode = policy["mode"]
    if declared:
        # an explicit cache policy - even mode "off" - pins file-only
        # startup and forbids environment files that could override it
        if gateway["environment_files"]:
            _fail("response_cache gateway requires no environment files")
        if gateway["settings"].get("file_only_startup") is False:
            _fail("response_cache gateway requires file-only startup")
    if mode == "off":
        return
    if policy["service"] not in {cache["id"] for cache in caches}:
        _fail("response_cache service must be a valkey cache")
    if policy["service"] not in gateway["depends_on"]:
        _fail("response_cache requires an explicit gateway dependency")
    if mode != "semantic":
        return
    target = next((s for s in services if s["id"] == policy["embedding_service"]), None)
    if target is None:
        _fail("embedding_service does not exist")
    if policy["embedding_model"] not in target["models"]:
        _fail("embedding_model is not assigned to embedding_service")
    model = models_by_id[policy["embedding_model"]]
    if model["kind"] != "embedding":
        _fail("response_cache embedding_model must be an embedding model")
    if not any(
        route["via"] == "gateway"
        and route["service"] == target["id"]
        and route["model"] == policy["embedding_model"]
        for route in routes
    ):
        _fail("response_cache embedding model lacks a gateway route")
