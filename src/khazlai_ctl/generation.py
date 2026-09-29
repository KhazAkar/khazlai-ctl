import hashlib
import json
from copy import deepcopy

from . import cache_config
from .backend_config import (
    bifrost_config_document,
    bifrost_providers,
    llama_argv,
    llama_preset,
    sd_argv,
)
from .generation_checks import (
    check_model_assets,
    check_path_constraints,
    unsupported_blockers,
)
from .localai_config import (
    asset_mounts as localai_asset_mounts,
)
from .localai_config import (
    model_document as localai_model_document,
)
from .setup_schema import validate_setup
from .stack_plan import build_stack_plan
from .stack_schema import _fail, _path
from .unit_text import (
    BIFROST_SERVICE_OVERRIDE,
    bifrost_container,
    localai_container,
    native_unit,
    stack_target,
    valkey_container,
)

RENDERER_VERSIONS = {
    "generation": 1,
    "llama_cpp": 1,
    "stable_diffusion_cpp": 1,
    "bifrost": 5,
    "localai": 3,
    "valkey": 2,
}
LEGACY_RENDERER_VERSIONS = {
    "generation": 1,
    "llama_cpp": 1,
    "stable_diffusion_cpp": 1,
    "bifrost": 2,
}
_SUPPORTED_RENDERER_VERSIONS = {
    "generation": {1},
    "llama_cpp": {1},
    "stable_diffusion_cpp": {1},
    "bifrost": {2, 3, 4, 5},
    "localai": {1, 2, 3},
    "valkey": {1, 2},
}


def select_renderer_versions(components, requested=None):
    keys = {"generation", *components}
    if requested is None:
        requested = {key: RENDERER_VERSIONS[key] for key in keys}
    if not isinstance(requested, dict) or set(requested) != keys:
        raise ValueError(
            "renderer versions must cover the generation and used components exactly"
        )
    for key, value in requested.items():
        if type(value) is not int or value not in _SUPPORTED_RENDERER_VERSIONS.get(
            key, set()
        ):
            raise ValueError(f"unsupported renderer version for {key}")
    return dict(sorted(requested.items()))


ONGOING_BLOCKERS = [
    "session_apply_unqualified_on_live_host",
    "host_and_payload_verification_required",
    "model_gpu_gateway_qualification_not_implemented",
    "persistent_activation_not_implemented",
]

GENERATION_LIMITATIONS = [
    "Generated output is text only; no payload, configuration, secret or environment file content was read or verified.",
    "Payload and SDK compatibility with the declared selectors and settings is unverified.",
    "Parameter choices are explicit caller values, not measured tuning.",
    "No CPU/RAM quota, health or readiness guarantee is implied.",
    "Environment file references are passed through unread; their runtime effects are unverified.",
    "Multi-service activation is not atomic by file hash alone.",
    "Legacy configuration import is not performed.",
]

_BASE_KEYS = {
    "schema_version": 1,
    "operation": "generate_stack",
    "executes": False,
    "writes_files": False,
    "promotes": False,
    "runtime_verified": False,
    "deployment_ready": False,
    "limitations": GENERATION_LIMITATIONS,
}


def _document_digest(document):
    return hashlib.sha256(
        json.dumps(
            document,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def _device_record(record, devices_by_id):
    if record["device"] == "cpu":
        return {"id": "cpu", "backend": "cpu", "selector": None}
    return deepcopy(devices_by_id[record["device"]])


def _sorted_models(record, models_by_id):
    models = []
    for model_id in sorted(record["models"]):
        model = deepcopy(models_by_id[model_id])
        model["files"] = sorted(model["files"], key=lambda item: item["name"])
        models.append(model)
    return models


def _recipe(
    store_root, name, record, plan_node, device, models, extra, *, renderer_version
):
    return {
        "renderer_version": renderer_version,
        "store_root": store_root,
        "stack": name,
        "node": {
            "id": record["id"],
            "component": record["component"],
            "manager": plan_node["manager"],
            "listen": deepcopy(record["listen"]),
            "device": deepcopy(device),
            "payload": deepcopy(record["payload"]),
            "environment_files": list(record["environment_files"]),
            "dependencies": sorted(plan_node["dependencies"]),
            "unit": plan_node["unit"],
            "definition": plan_node["definition"],
        },
        "settings": deepcopy(record["settings"]),
        "models": deepcopy(models),
        **extra,
    }


def _service_bundle(
    name,
    store_root,
    record,
    plan_node,
    device,
    models,
    plan_routes,
    models_by_id,
    *,
    renderer_version,
    cache_contract=None,
    cache_fields=None,
):
    component = record["component"]
    if component == "bifrost":
        extra = {
            "generated_config": bifrost_providers(plan_routes, models_by_id),
            "session_service_override": BIFROST_SERVICE_OVERRIDE,
        }
        if cache_fields is not None:
            extra["cache_fields"] = cache_fields
    elif component in ("localai", "valkey"):
        extra = {"session_service_override": BIFROST_SERVICE_OVERRIDE}
    else:
        extra = {}
    recipe = _recipe(
        store_root,
        name,
        record,
        plan_node,
        device,
        models,
        extra,
        renderer_version=renderer_version,
    )
    revision = _document_digest(recipe)
    root = f"{store_root}/services/{name}/{record['id']}/{revision}"
    deps = plan_node["dependencies"]
    definition_path = root + "/" + plan_node["definition"]
    files = []
    if component == "llama_cpp":
        config_path = root + "/models.ini"
        files.append((config_path, llama_preset(record, models)))
        argv = llama_argv(record, config_path)
        unit_text = native_unit(
            name,
            record["id"],
            deps,
            device,
            record["settings"]["library_path"],
            argv,
            llama=True,
        )
    elif component == "stable_diffusion_cpp":
        argv = sd_argv(record, models[0])
        config_path = definition_path
        unit_text = native_unit(
            name,
            record["id"],
            deps,
            device,
            record["settings"]["library_path"],
            argv,
            llama=False,
        )
    elif component == "localai":
        models_dir = root + "/models"
        mounts = localai_asset_mounts(models)
        config_path = models_dir + "/models.yaml"
        files.append(
            (
                config_path,
                localai_model_document(
                    record, models, legacy_absolute_stt=renderer_version < 3
                ),
            )
        )
        # empty placeholder per mounted asset destination so every mount
        # leaf exists below the read-only /models bind
        for _, destination in mounts:
            files.append((root + destination, ""))
        unit_text, argv = localai_container(
            name,
            record["id"],
            deps,
            record["payload"]["image"],
            record["listen"],
            record["settings"],
            models_dir,
            mounts,
            legacy_webui_flag=renderer_version == 1,
            use_host_user=renderer_version >= 2,
        )
    elif component == "valkey":
        config_path = root + "/valkey.conf"
        files.append((config_path, cache_config.valkey_config_document(record)))
        unit_text, argv = valkey_container(
            name,
            record["id"],
            deps,
            record["payload"]["image"],
            record["listen"],
            record["settings"],
            config_path,
            legacy_tmpfs_ownership=renderer_version < 2,
        )
    else:
        argv = []
        config_path = root + "/config.json"
        files.append(
            (
                config_path,
                bifrost_config_document(
                    extra["generated_config"],
                    cache_fields=extra.get("cache_fields"),
                ),
            )
        )
        unit_text = bifrost_container(
            name,
            record["id"],
            deps,
            record["payload"]["image"],
            record["listen"],
            record["environment_files"],
            config_path,
            file_only_startup=record["settings"].get(
                "file_only_startup", renderer_version >= 3
            ),
        )
    files.append((definition_path, unit_text))
    entry = {
        "id": record["id"],
        "component": component,
        "revision": revision,
        "unit": plan_node["unit"],
        "definition": definition_path,
        "config": config_path,
        "argv": argv,
    }
    if component in ("bifrost", "localai", "valkey"):
        entry["service_override"] = BIFROST_SERVICE_OVERRIDE
    if component == "bifrost" and cache_contract is not None:
        entry["cache_contract"] = cache_contract
    return entry, files


def _route_catalog(plan_routes, plan_nodes, gateway_id):
    routes = []
    for route in sorted(plan_routes, key=lambda r: r["name"]):
        if route["via"] == "gateway":
            provider = f"khazlai-{route['service']}"
            request_model = provider + "/" + route["upstream_model"]
            endpoint = plan_nodes[gateway_id]["endpoint"]
        else:
            provider = None
            request_model = route["upstream_model"]
            endpoint = route["upstream_url"]
        routes.append(
            {
                "name": route["name"],
                "service": route["service"],
                "model": route["model"],
                "via": route["via"],
                "endpoint": endpoint,
                "request_model": request_model,
                "provider": provider,
            }
        )
    return routes


def _resolved_setup(normalized):
    services = []
    for record in sorted(normalized["services"], key=lambda r: r["id"]):
        entry = {
            key: deepcopy(record[key])
            for key in (
                "id",
                "component",
                "listen",
                "device",
                "models",
                "depends_on",
                "environment_files",
                "payload",
                "admission",
                "settings",
            )
        }
        entry["models"] = sorted(entry["models"])
        entry["depends_on"] = sorted(entry["depends_on"])
        services.append(entry)
    models = []
    for model in sorted(normalized["models_by_id"].values(), key=lambda m: m["id"]):
        entry = deepcopy(model)
        entry["files"] = sorted(entry["files"], key=lambda item: item["name"])
        models.append(entry)
    return {
        "schema_version": 1,
        "kind": "local_ai_setup",
        "name": normalized["name"],
        "mode": normalized["mode"],
        "target": deepcopy(normalized["target"]),
        "devices": [
            deepcopy(normalized["devices_by_id"][key])
            for key in sorted(normalized["devices_by_id"])
        ],
        "models": models,
        "services": services,
        "routes": sorted(
            deepcopy(normalized["routes"]),
            key=lambda route: route["name"],
        ),
    }


def _resolved_profile(resolved_setup, service_entries):
    profile = deepcopy(resolved_setup)
    profile["kind"] = "local_ai_stack"
    config_by_id = {entry["id"]: entry["config"] for entry in service_entries}
    for service in profile["services"]:
        service.pop("settings")
        service["payload"].pop("artifact_manifest_sha256", None)
        service["config"] = config_by_id[service["id"]]
    return profile


def _blocked_report(name, store_root, blockers):
    return {
        **deepcopy(_BASE_KEYS),
        "status": "blocked",
        "name": name,
        "store_root": store_root,
        "generation_id": None,
        "resolved_setup": None,
        "resolved_profile": None,
        "services": [],
        "routes": [],
        "files": [],
        "blockers": blockers + list(ONGOING_BLOCKERS),
    }


def generate_stack(setup: dict, store_root: str, *, renderer_versions=None) -> dict:
    _path(store_root, "store_root")
    if any(char in store_root for char in ("\\", '"', "'", ",")):
        _fail("store_root contains unsupported characters")
    try:
        store_root.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("store_root is not valid UTF-8") from exc
    normalized = validate_setup(setup)
    name = normalized["name"]
    plan = build_stack_plan(normalized["profile"])
    plan_nodes = {entry["id"]: entry for entry in plan["services"]}
    blockers = unsupported_blockers(normalized, store_root)
    blockers += check_path_constraints(normalized, store_root)
    blockers += check_model_assets(normalized)
    if blockers:
        return _blocked_report(name, store_root, blockers)
    selected = select_renderer_versions(
        {record["component"] for record in normalized["services"]},
        renderer_versions,
    )
    gateway_record = next(
        r for r in normalized["services"] if r["component"] == "bifrost"
    )
    if selected["bifrost"] < 4 and "response_cache" in gateway_record["settings"]:
        return _blocked_report(
            name, store_root, ["cache policy requires bifrost renderer 4"]
        )
    resolved_setup = _resolved_setup(normalized)
    contract = None
    cache_fields = None
    if selected["bifrost"] >= 4:
        contract = cache_config.cache_contract(resolved_setup, store_root, selected)
        cache_fields = cache_config.bifrost_cache_fields(
            contract,
            resolved_setup["services"],
            normalized["models_by_id"],
            legacy_disabled_store=selected["bifrost"] < 5,
        )
    devices_by_id = normalized["devices_by_id"]
    service_entries = []
    files = []
    for record in sorted(normalized["services"], key=lambda r: r["id"]):
        plan_node = plan_nodes[record["id"]]
        device = _device_record(record, devices_by_id)
        models = _sorted_models(record, normalized["models_by_id"])
        entry, unit_files = _service_bundle(
            name,
            store_root,
            record,
            plan_node,
            device,
            models,
            plan["routes"],
            normalized["models_by_id"],
            renderer_version=selected[record["component"]],
            cache_contract=contract,
            cache_fields=cache_fields,
        )
        service_entries.append(entry)
        files.extend(unit_files)
    gateway_id = next(
        record["id"]
        for record in normalized["services"]
        if record["component"] == "bifrost"
    )
    routes = _route_catalog(plan["routes"], plan_nodes, gateway_id)
    target_text = stack_target(name, [entry["unit"] for entry in service_entries])
    generation_id = _document_digest(
        {
            "schema_version": selected["generation"],
            "name": name,
            "target": normalized["target"],
            "revisions": {entry["id"]: entry["revision"] for entry in service_entries},
            "routes": routes,
            "target_content": target_text,
        }
    )
    target_path = f"{store_root}/stacks/{name}/{generation_id}/khazlai-{name}.target"
    files.append((target_path, target_text))
    resolved_profile = _resolved_profile(resolved_setup, service_entries)
    return {
        **deepcopy(_BASE_KEYS),
        "status": "generated_unverified",
        "name": name,
        "store_root": store_root,
        "generation_id": generation_id,
        "renderer_versions": selected,
        "resolved_setup": resolved_setup,
        "resolved_profile": resolved_profile,
        "services": service_entries,
        "routes": routes,
        "files": [
            {
                "path": path,
                "content": content,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "mode": "0644",
            }
            for path, content in sorted(files)
        ],
        "blockers": list(ONGOING_BLOCKERS),
    }
