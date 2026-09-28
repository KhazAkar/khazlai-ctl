import ipaddress
import posixpath
import re
from copy import deepcopy
from typing import NoReturn

_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
_ASSET_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,255}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ROCM = re.compile(r"[0-9]+(?:\.[0-9]+){0,2}")
_SELECTOR = re.compile(r"[A-Za-z0-9_.:-]+")
_REPO_PART = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

TOP_KEYS = {
    "schema_version",
    "kind",
    "name",
    "mode",
    "target",
    "devices",
    "models",
    "services",
    "routes",
}
TARGET_KEYS = {"os", "container_runtime", "service_scope", "rocm_version"}
DEVICE_KEYS = {"id", "backend", "selector"}
MODEL_KEYS = {"id", "api_name", "kind", "files"}
FILE_KEYS = {"name", "path", "sha256"}
SERVICE_KEYS = {
    "id",
    "component",
    "listen",
    "device",
    "models",
    "depends_on",
    "environment_files",
    "config",
    "payload",
    "admission",
}
LISTEN_KEYS = {"host", "port"}
NATIVE_PAYLOAD_KEYS = {"executable", "artifact_manifest"}
CONTAINER_PAYLOAD_KEYS = {"image"}
ROUTE_KEYS = {"name", "service", "model", "via"}

MODEL_KINDS = {
    "chat",
    "vision",
    "embedding",
    "rerank",
    "stt",
    "tts",
    "image",
}

COMPONENTS = {
    "llama_cpp": (
        "inference",
        "native_systemd",
        {"chat", "vision", "embedding", "rerank"},
    ),
    "stable_diffusion_cpp": (
        "image",
        "native_systemd",
        {"image"},
    ),
    "localai": (
        "utility",
        "podman_quadlet",
        {"chat", "embedding", "rerank", "stt", "tts"},
    ),
    "bifrost": ("gateway", "podman_quadlet", set()),
    "valkey": ("cache", "podman_quadlet", set()),
}

REQUIRED_ASSETS = {
    "image": {"diffusion", "vae", "text_encoder"},
    "vision": {"weights", "projector"},
}


def _fail(message) -> NoReturn:
    raise ValueError(message)


def _exact_keys(item, keys, label):
    if not isinstance(item, dict):
        raise TypeError(f"{label} must be an object")
    if set(item) != keys:
        _fail(f"{label} keys mismatch")


def _identifier(value, label):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        _fail(f"{label} must be a lowercase identifier")


def _catalog_name(value, label):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        _fail(f"{label} must be a catalog-safe name")


def _unique_strings(value, label):
    if not isinstance(value, list):
        raise TypeError(f"{label} must be a list")
    if any(not isinstance(item, str) for item in value):
        _fail(f"{label} entries must be strings")
    if len(set(value)) != len(value):
        _fail(f"{label} entries must be unique")
    return list(value)


def _path(value, label):
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if (
        not value.startswith("/")
        or value == "/"
        or value.startswith("//")
        or posixpath.normpath(value) != value
        or any(ord(char) < 32 or ord(char) == 127 or char in "$%" for char in value)
    ):
        _fail(f"{label} must be an absolute normalized path")


def _listener(value, label):
    _exact_keys(value, LISTEN_KEYS, label)
    host = value["host"]
    port = value["port"]
    if not isinstance(host, str) or "%" in host:
        _fail(f"{label} host must be a numeric IP address")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        _fail(f"{label} host must be a numeric IP address")
    if getattr(address, "ipv4_mapped", None) is not None:
        _fail(f"{label} host must not be an IPv4-mapped IPv6 address")
    if isinstance(port, bool) or not isinstance(port, int):
        raise TypeError(f"{label} port must be an integer")
    if not 1 <= port <= 65535:
        _fail(f"{label} port out of range")
    return {"host": str(address), "port": port}


def listeners_conflict(first, second):
    if first["port"] != second["port"]:
        return False
    if first["host"] == second["host"]:
        return True
    left = ipaddress.ip_address(first["host"])
    right = ipaddress.ip_address(second["host"])
    if (left.version == 6 and left.is_unspecified) or (
        right.version == 6 and right.is_unspecified
    ):
        return True
    return left.version == right.version and (
        left.is_unspecified or right.is_unspecified
    )


def _image(value):
    if isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        return
    if not isinstance(value, str) or "://" in value or value.count("@") != 1:
        _fail("payload image must be registry/repo@sha256:digest")
    repo, _, digest = value.partition("@")
    if not digest.startswith("sha256:") or not _SHA256.fullmatch(
        digest[len("sha256:") :]
    ):
        _fail("payload image digest must be a lowercase sha256 pin")
    parts = repo.split("/")
    if len(parts) < 2 or any(not part for part in parts):
        _fail("payload image must be fully qualified")
    host, separator, port = parts[0].partition(":")
    if "[" in host or "]" in host:
        _fail("IPv6 registries are not supported")
    if separator and (
        not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
    ):
        _fail("invalid registry port")
    try:
        ipaddress.IPv4Address(host)
        is_ipv4 = True
    except ValueError:
        is_ipv4 = False
    if not (separator or "." in host or host == "localhost" or is_ipv4):
        _fail("image registry must be a qualified host")
    if (
        not is_ipv4
        and host != "localhost"
        and not all(_DNS_LABEL.fullmatch(label) for label in host.split("."))
    ):
        _fail("invalid image registry host")
    for part in parts[1:]:
        if not _REPO_PART.fullmatch(part):
            _fail("invalid image repository name")


def _payload(service_id, component, payload):
    manager = COMPONENTS[component][1]
    if manager == "native_systemd":
        _exact_keys(payload, NATIVE_PAYLOAD_KEYS, "service payload")
        _path(payload["executable"], "payload executable")
        _path(payload["artifact_manifest"], "payload manifest")
        return deepcopy(payload)
    _exact_keys(payload, CONTAINER_PAYLOAD_KEYS, "service payload")
    _image(payload["image"])
    return deepcopy(payload)


def _devices(items):
    if not isinstance(items, list):
        raise TypeError("devices must be a list")
    devices_by_id = {}
    seen_selectors = set()
    for device in items:
        _exact_keys(device, DEVICE_KEYS, "device")
        _identifier(device["id"], "device id")
        if device["id"] == "cpu":
            _fail("device id 'cpu' is reserved")
        if device["id"] in devices_by_id:
            _fail("duplicate device id")
        if device["backend"] not in ("hip", "vulkan"):
            _fail("unsupported device backend")
        if not isinstance(device["selector"], str) or not _SELECTOR.fullmatch(
            device["selector"]
        ):
            _fail("device selector must be a single runtime selector")
        key = (device["backend"], device["selector"])
        if key in seen_selectors:
            _fail("duplicate device selector")
        seen_selectors.add(key)
        devices_by_id[device["id"]] = deepcopy(device)
    return devices_by_id


def _models(items):
    if not isinstance(items, list) or not items:
        _fail("models must be a nonempty list")
    models_by_id = {}
    asset_pins = {}
    for model in items:
        _exact_keys(model, MODEL_KEYS, "model")
        _identifier(model["id"], "model id")
        if model["id"] in models_by_id:
            _fail("duplicate model id")
        _catalog_name(model["api_name"], "model api_name")
        if model["kind"] not in MODEL_KINDS:
            _fail("unsupported model kind")
        files = model["files"]
        if not isinstance(files, list) or not files:
            _fail("model files must be a nonempty list")
        names = set()
        for entry in files:
            _exact_keys(entry, FILE_KEYS, "model file")
            if not isinstance(entry["name"], str) or not _ASSET_ID.fullmatch(
                entry["name"]
            ):
                _fail("invalid asset name")
            if entry["name"] in names:
                _fail("duplicate asset name in model")
            names.add(entry["name"])
            _path(entry["path"], "model asset path")
            if not isinstance(entry["sha256"], str) or not _SHA256.fullmatch(
                entry["sha256"]
            ):
                _fail("asset sha256 must be lowercase 64-hex")
            if entry["path"] in asset_pins:
                if asset_pins[entry["path"]] != entry["sha256"]:
                    _fail("conflicting pin for shared asset path")
            else:
                asset_pins[entry["path"]] = entry["sha256"]
        required = REQUIRED_ASSETS.get(model["kind"], {"weights"})
        if not required <= names:
            _fail("model is missing required assets")
        models_by_id[model["id"]] = model
    return models_by_id


def _admission(value, component):
    if not isinstance(value, dict):
        raise TypeError("admission must be an object")
    if set(value) == {"required"}:
        if value["required"] is False:
            return {"required": False}
        if isinstance(value["required"], bool):
            _fail("admission listener is required when required=true")
        raise TypeError("admission required must be a boolean")
    if set(value) == {"required", "listen"}:
        if value["required"] is not True:
            raise TypeError("admission required must be a boolean")
        if component != "llama_cpp":
            _fail("admission guard is only supported for llama_cpp")
        return {
            "required": True,
            "listen": _listener(value["listen"], "admission listen"),
        }
    _fail("admission keys mismatch")


def _service(item, declared_ids, devices_by_id, models_by_id):
    _exact_keys(item, SERVICE_KEYS, "service")
    component = item["component"]
    if component not in COMPONENTS:
        _fail("unsupported service component")
    role = COMPONENTS[component][0]
    if component in ("bifrost", "valkey", "localai") and item["device"] != "cpu":
        _fail(f"component {component} must use the implicit cpu device")
    if item["device"] != "cpu" and item["device"] not in devices_by_id:
        _fail("service device must be 'cpu' or a declared device")
    _path(item["config"], "service config")
    models = _unique_strings(item["models"], "service models")
    depends_on = _unique_strings(item["depends_on"], "depends_on")
    environment_files = _unique_strings(item["environment_files"], "environment_files")
    for env_path in environment_files:
        _path(env_path, "environment file")
    allowed = COMPONENTS[component][2]
    api_names = set()
    for model_id in models:
        if model_id not in models_by_id:
            _fail("service assigns unknown model")
        model = models_by_id[model_id]
        if model["kind"] not in allowed:
            _fail("model kind not supported by component")
        if model["api_name"] in api_names:
            _fail("duplicate api_name within service")
        api_names.add(model["api_name"])
    if role not in ("gateway", "cache") and not models:
        _fail("compute services require at least one model")
    if role in ("gateway", "cache") and models:
        _fail("gateway and cache services must not assign models")
    for dep in depends_on:
        if dep not in declared_ids:
            _fail("depends_on must reference declared services")
        if dep == item["id"]:
            _fail("service cannot depend on itself")
    return {
        "id": item["id"],
        "component": component,
        "listen": _listener(item["listen"], "service listen"),
        "device": item["device"],
        "payload": _payload(item["id"], component, item["payload"]),
        "config": item["config"],
        "environment_files": environment_files,
        "models": models,
        "depends_on": depends_on,
        "admission": _admission(item["admission"], component),
    }


def _check_listeners(listeners):
    for index, first in enumerate(listeners):
        for second in listeners[index + 1 :]:
            if listeners_conflict(first, second):
                _fail("listener address or port collision")


def _services(items, devices_by_id, models_by_id):
    if not isinstance(items, list) or not items:
        _fail("services must be a nonempty list")
    declared = set()
    for item in items:
        if not isinstance(item, dict):
            raise TypeError("service must be an object")
        _identifier(item.get("id"), "service id")
        if item["id"] in declared:
            _fail("duplicate service id")
        declared.add(item["id"])
    counts = {component: 0 for component in COMPONENTS}
    records = []
    listeners = []
    assigned = set()
    for item in items:
        record = _service(item, declared, devices_by_id, models_by_id)
        counts[record["component"]] += 1
        listeners.append(record["listen"])
        if record["admission"]["required"]:
            listeners.append(record["admission"]["listen"])
        assigned.update(record["models"])
        records.append(record)
    if counts["llama_cpp"] < 1:
        _fail("at least one llama_cpp service is required")
    if counts["stable_diffusion_cpp"] < 1:
        _fail("at least one stable_diffusion_cpp service is required")
    if counts["bifrost"] != 1:
        _fail("exactly one bifrost gateway is required")
    if counts["valkey"] > 1:
        _fail("at most one valkey cache is supported")
    if assigned != set(models_by_id):
        _fail("every model must be assigned to a service")
    if counts["valkey"]:
        gateway = next(record for record in records if record["component"] == "bifrost")
        cache = next(record for record in records if record["component"] == "valkey")
        if cache["id"] not in gateway["depends_on"]:
            _fail("a declared cache must be an explicit gateway dependency")
    _check_listeners(listeners)
    return records


def _routes(items, records, models_by_id):
    if not isinstance(items, list) or not items:
        _fail("routes must be a nonempty list")
    names = set()
    routed = set()
    by_id = {record["id"]: record for record in records}
    for route in items:
        _exact_keys(route, ROUTE_KEYS, "route")
        _catalog_name(route["name"], "route name")
        if route["name"] in names:
            _fail("duplicate route name")
        names.add(route["name"])
        if route["service"] not in by_id:
            _fail("route references unknown service")
        service = by_id[route["service"]]
        if service["component"] in ("bifrost", "valkey"):
            _fail("route must target a compute service")
        if route["model"] not in service["models"]:
            _fail("route model must be assigned to the service")
        if route["via"] not in ("gateway", "direct"):
            _fail("route via must be gateway or direct")
        kind = models_by_id[route["model"]]["kind"]
        if kind == "rerank" and route["via"] != "direct":
            _fail("rerank routes must be direct")
        if kind != "rerank" and route["via"] != "gateway":
            _fail("non-rerank routes must go via the gateway")
        routed.add((route["service"], route["model"]))
    for record in records:
        for model_id in record["models"]:
            if (record["id"], model_id) not in routed:
                _fail("every service model assignment must be routed")
    return deepcopy(items)


def validate_stack_profile(profile):
    _exact_keys(profile, TOP_KEYS, "profile")
    version = profile["schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise TypeError("schema_version must be an integer")
    if version != 1:
        _fail("unsupported schema_version")
    if profile["kind"] != "local_ai_stack":
        _fail("kind must be local_ai_stack")
    if profile["mode"] != "standalone":
        _fail("unsupported mode; only standalone is supported")
    _identifier(profile["name"], "stack name")
    target = profile["target"]
    _exact_keys(target, TARGET_KEYS, "target")
    if target["os"] != "fedora":
        _fail("unsupported target os; only fedora is supported")
    if target["container_runtime"] != "podman":
        _fail("unsupported container runtime; only podman is supported")
    if target["service_scope"] != "user":
        _fail("unsupported service scope; only user is supported")
    if not isinstance(target["rocm_version"], str) or not _ROCM.fullmatch(
        target["rocm_version"]
    ):
        _fail("rocm_version must be a numeric version")
    devices_by_id = _devices(profile["devices"])
    models_by_id = _models(profile["models"])
    records = _services(profile["services"], devices_by_id, models_by_id)
    routes = _routes(profile["routes"], records, models_by_id)
    return {
        "name": profile["name"],
        "mode": profile["mode"],
        "target": deepcopy(target),
        "models": deepcopy(profile["models"]),
        "services": records,
        "routes": routes,
        "devices_by_id": devices_by_id,
        "models_by_id": models_by_id,
    }
