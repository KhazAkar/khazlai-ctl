"""Response-cache identity and generated documents (ADR 018).

The cache namespace is a configuration identity: it covers the whole
canonical resolved setup, store root and renderer versions, so any
serving change alters the gateway revision and namespace. Cache data
is ephemeral and never snapshotted.
"""

import hashlib
import json
from copy import deepcopy


def cache_contract(resolved_setup, store_root, renderer_versions):
    gateway = next(s for s in resolved_setup["services"] if s["component"] == "bifrost")
    policy = gateway["settings"].get("response_cache", {"mode": "off"})
    result = {
        "mode": policy["mode"],
        "gateway_runtime_verified": False,
        "benchmark_policy": "cache_off_generation_or_explicit_direct_route",
    }
    if policy["mode"] == "off":
        return result
    document = {
        "setup": resolved_setup,
        "store_root": store_root,
        "renderer_versions": renderer_versions,
    }
    digest = hashlib.sha256(
        json.dumps(
            document,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    result.update(
        {
            "service": policy["service"],
            "namespace": "khazlai_" + digest,
            "policy": deepcopy(policy),
            "storage": "ephemeral",
            "cache_data_rollback": False,
        }
    )
    return result


def bifrost_cache_fields(
    contract, services, models_by_id, *, legacy_disabled_store=False
):
    if contract["mode"] == "off":
        if legacy_disabled_store:
            return {"plugins": [], "vector_store": {"enabled": False}}
        # the pinned gateway rejects a vector_store block without a
        # concrete type even when disabled; omit it instead
        return {"plugins": []}
    policy = contract["policy"]
    cache = next(s for s in services if s["id"] == policy["service"])
    address = cache["listen"]["host"]
    address = ("[" + address + "]") if ":" in address else address
    config = {
        "provider": "",
        "dimension": 1,
        "ttl": str(policy["ttl_seconds"]) + "s",
        "conversation_history_threshold": policy["conversation_history_threshold"],
        "vector_store_namespace": contract["namespace"],
        "default_cache_key": contract["namespace"],
        "cache_by_model": True,
        "cache_by_provider": True,
        "exclude_system_prompt": False,
    }
    if contract["mode"] == "semantic":
        config.update(
            {
                "provider": "khazlai-" + policy["embedding_service"],
                "embedding_model": models_by_id[policy["embedding_model"]]["api_name"],
                "dimension": policy["dimension"],
                "threshold": policy["threshold"],
            }
        )
    return {
        "vector_store": {
            "enabled": True,
            "type": "redis",
            "config": {
                "addr": address + ":" + str(cache["listen"]["port"]),
                "db": 0,
                "use_tls": False,
                "cluster_mode": False,
            },
        },
        "plugins": [{"name": "semantic_cache", "enabled": True, "config": config}],
    }


def valkey_expected_settings(record):
    return {
        "bind": record["listen"]["host"],
        "port": str(record["listen"]["port"]),
        "protected-mode": "yes",
        "save": "",
        "appendonly": "no",
        "dir": "/data",
        "maxmemory": str(record["settings"]["maxmemory_mib"] * 1024 * 1024),
        "maxmemory-policy": record["settings"]["eviction_policy"],
        "unixsocket": "/data/valkey.sock",
        "unixsocketperm": "700",
    }


def valkey_config_document(record):
    settings = valkey_expected_settings(record)
    lines = [
        key + " " + ('""' if value == "" else value) for key, value in settings.items()
    ]
    lines += [
        "daemonize no",
        'logfile ""',
        "pidfile /data/valkey.pid",
        "loadmodule " + record["settings"]["search_module"],
    ]
    return "\n".join(lines) + "\n"
