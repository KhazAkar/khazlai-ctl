import re
from copy import deepcopy

from .stack_schema import (
    TOP_KEYS,
    _exact_keys,
    _fail,
    _identifier,
    _path,
    validate_stack_profile,
)

_SHA256 = re.compile(r"[0-9a-f]{64}")
NATIVE_COMPONENTS = {"llama_cpp", "stable_diffusion_cpp"}

SETUP_SERVICE_KEYS = {
    "id",
    "component",
    "listen",
    "device",
    "models",
    "depends_on",
    "environment_files",
    "settings",
    "payload",
    "admission",
}

LLAMA_SETTINGS_KEYS = {"models_max", "autoload", "library_path", "models"}
SD_SETTINGS_KEYS = {
    "pipeline",
    "offload_to_cpu",
    "diffusion_flash_attention",
    "vae_tiling",
    "library_path",
}
EMPTY_SETTINGS_COMPONENTS = {"valkey"}

MODEL_SETTING_KEYS = {"context_size", "gpu_layers", "parallel", "threads"}

_MAX_INT = 2147483647


def _int_range(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an integer")
    if not low <= value <= high:
        _fail(f"{label} out of range")


def _library_path(value, label):
    if not isinstance(value, list):
        raise TypeError(f"{label} must be a list")
    if any(not isinstance(item, str) for item in value):
        _fail(f"{label} entries must be strings")
    if len(set(value)) != len(value):
        _fail(f"{label} entries must be unique")
    for directory in value:
        _path(directory, label)
        if ":" in directory:
            _fail(f"{label} entries cannot contain a colon")
    return list(value)


def _strict_bool(value, label):
    if not isinstance(value, bool):
        raise TypeError(f"{label} must be a boolean")
    return value


def _llama_settings(service_id, settings, assigned, device):
    _exact_keys(settings, LLAMA_SETTINGS_KEYS, f"service {service_id} settings")
    _int_range(settings["models_max"], "models_max", 1, len(assigned))
    _strict_bool(settings["autoload"], "autoload")
    _library_path(settings["library_path"], "library_path")
    model_settings = settings["models"]
    if not isinstance(model_settings, dict):
        raise TypeError("service models settings must be an object")
    if set(model_settings) != set(assigned):
        _fail("service model settings must cover assigned models exactly")
    for model_id, knobs in model_settings.items():
        _exact_keys(knobs, MODEL_SETTING_KEYS, f"model {model_id} settings")
        _int_range(knobs["context_size"], "context_size", 1, _MAX_INT)
        _int_range(knobs["gpu_layers"], "gpu_layers", 0, _MAX_INT)
        _int_range(knobs["parallel"], "parallel", 1, _MAX_INT)
        _int_range(knobs["threads"], "threads", 1, _MAX_INT)
        if device == "cpu" and knobs["gpu_layers"] != 0:
            _fail("cpu services require gpu_layers=0")
    return deepcopy(settings)


def _sd_settings(service_id, settings):
    _exact_keys(settings, SD_SETTINGS_KEYS, f"service {service_id} settings")
    if settings["pipeline"] != "flux2":
        _fail("unsupported image pipeline")
    for key in (
        "offload_to_cpu",
        "diffusion_flash_attention",
        "vae_tiling",
    ):
        _strict_bool(settings[key], key)
    _library_path(settings["library_path"], "library_path")
    return deepcopy(settings)


def _settings(service_id, component, settings, assigned, device, models_by_id):
    if component == "localai":
        from .localai_schema import localai_settings

        return localai_settings(service_id, settings, assigned, models_by_id)
    if component == "llama_cpp":
        return _llama_settings(service_id, settings, assigned, device)
    if component == "stable_diffusion_cpp":
        return _sd_settings(service_id, settings)
    if component == "bifrost":
        if settings == {}:
            return {}
        _exact_keys(settings, {"file_only_startup"}, f"service {service_id} settings")
        _strict_bool(settings["file_only_startup"], "file_only_startup")
        return deepcopy(settings)
    if component in EMPTY_SETTINGS_COMPONENTS:
        _exact_keys(settings, set(), f"service {service_id} settings")
        return {}
    raise TypeError(f"service {service_id} settings must be an object")


def validate_setup(setup: dict) -> dict:
    _exact_keys(setup, TOP_KEYS, "setup")
    version = setup["schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise TypeError("schema_version must be an integer")
    if version != 1:
        _fail("unsupported schema_version")
    if setup["kind"] != "local_ai_setup":
        _fail("kind must be local_ai_setup")
    _identifier(setup["name"], "stack name")
    services = setup["services"]
    if not isinstance(services, list) or not services:
        _fail("services must be a nonempty list")
    settings_by_id = {}
    manifest_pins = {}
    for service in services:
        _exact_keys(service, SETUP_SERVICE_KEYS, "service")
        _identifier(service["id"], "service id")
        payload = service["payload"]
        label = f"service {service['id']} payload"
        if service["component"] in NATIVE_COMPONENTS:
            if not isinstance(payload, dict):
                raise TypeError(f"{label} must be an object")
            _exact_keys(
                payload,
                {"executable", "artifact_manifest", "artifact_manifest_sha256"},
                label,
            )
            pin = payload["artifact_manifest_sha256"]
            if isinstance(pin, bool) or not isinstance(pin, str):
                raise TypeError("artifact_manifest_sha256 must be a string")
            if not _SHA256.fullmatch(pin):
                _fail("artifact_manifest_sha256 must be 64 lowercase hex")
            manifest_pins[service["id"]] = pin
        elif isinstance(payload, dict) and ("artifact_manifest_sha256" in payload):
            _fail("container payload has no artifact manifest pin")
        settings_by_id[service["id"]] = service["settings"]
    profile = deepcopy(setup)
    profile["kind"] = "local_ai_stack"
    for service in profile["services"]:
        service.pop("settings")
        if service["component"] in NATIVE_COMPONENTS:
            service["payload"].pop("artifact_manifest_sha256")
        service["config"] = "/__khazlai_generated__/" + service["id"]
    validated = validate_stack_profile(profile)
    for record in validated["services"]:
        record["settings"] = _settings(
            record["id"],
            record["component"],
            settings_by_id[record["id"]],
            record["models"],
            record["device"],
            validated["models_by_id"],
        )
        if record["component"] in NATIVE_COMPONENTS:
            record["payload"]["artifact_manifest_sha256"] = manifest_pins[record["id"]]
    return {
        "name": validated["name"],
        "mode": validated["mode"],
        "target": validated["target"],
        "devices_by_id": validated["devices_by_id"],
        "models_by_id": validated["models_by_id"],
        "services": validated["services"],
        "routes": validated["routes"],
        "profile": profile,
    }
