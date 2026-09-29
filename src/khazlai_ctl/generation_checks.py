import ipaddress
import re

from .stack_schema import _fail

_INI_FORBIDDEN = ("\\", '"', "'", ";", "#", "=")
_ENVFILE_FORBIDDEN = ("\\", '"', "'")
_NATIVE = {"llama_cpp", "stable_diffusion_cpp"}


def _utf8(path, label):
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8") from exc


def unsupported_blockers(normalized, store_root):
    blockers = []
    devices = normalized["devices_by_id"]
    for record in normalized["services"]:
        service_id = record["id"]
        if not ipaddress.ip_address(record["listen"]["host"]).is_loopback:
            blockers.append(f"non-loopback listener: {service_id}")
        if record["admission"]["required"]:
            blockers.append(f"admission guard not implemented: {service_id}")
        if record["component"] == "valkey":
            if not record["settings"]:
                blockers.append("incomplete valkey settings: " + service_id)
            if record["environment_files"]:
                blockers.append(
                    "environment files unsupported for valkey: " + service_id
                )
        if record["component"] == "localai":
            if not record["settings"]:
                blockers.append("incomplete localai settings: " + service_id)
            if record["environment_files"]:
                blockers.append(
                    "environment files unsupported for localai: " + service_id
                )
        if record["component"] in _NATIVE and record["environment_files"]:
            blockers.append(
                "environment files unsupported for native services: " + service_id
            )
        if record["component"] in _NATIVE and record["device"] != "cpu":
            device = devices[record["device"]]
            if device["backend"] == "vulkan" and not re.fullmatch(
                r"[0-9]+", device["selector"]
            ):
                blockers.append(
                    f"vulkan selector must be a decimal index: {service_id}"
                )
        if record["component"] == "stable_diffusion_cpp" and record["device"] == "cpu":
            blockers.append(f"cpu image service not qualified: {service_id}")
    for model_id, model in normalized["models_by_id"].items():
        if model["api_name"] == "default":
            blockers.append(f"reserved api_name 'default': {model_id}")
    return blockers


def _reference_paths(normalized):
    paths = []
    for model in normalized["models_by_id"].values():
        paths.extend(entry["path"] for entry in model["files"])
    for record in normalized["services"]:
        payload = record["payload"]
        if record["component"] in _NATIVE:
            paths.append(payload["executable"])
            paths.append(payload["artifact_manifest"])
            paths.extend(record["settings"]["library_path"])
        paths.extend(record["environment_files"])
    return paths


def check_path_constraints(normalized, store_root):
    blockers = []
    reserved = (f"{store_root}/services", f"{store_root}/stacks")
    for path in _reference_paths(normalized):
        _utf8(path, "referenced path")
        if any(path == root or path.startswith(root + "/") for root in reserved):
            blockers.append(f"path under generated namespace: {path}")
    for record in normalized["services"]:
        if record["component"] == "bifrost":
            for env_file in record["environment_files"]:
                if any(char in env_file for char in _ENVFILE_FORBIDDEN):
                    blockers.append(
                        "unsupported environment file encoding: " + record["id"]
                    )
        if record["component"] == "localai":
            for model_id in record["models"]:
                model = normalized["models_by_id"][model_id]
                for entry in model["files"]:
                    path = entry["path"]
                    _utf8(path, "model asset path")
                    if any(char in path for char in ("\\", '"', "'", ",", ":")):
                        blockers.append(
                            "mount-unsafe model asset path: " + record["id"]
                        )
        if record["component"] == "llama_cpp":
            for model_id in record["models"]:
                model = normalized["models_by_id"][model_id]
                for entry in model["files"]:
                    path = entry["path"]
                    _utf8(path, "model asset path")
                    if path != path.rstrip():
                        _fail("model asset path has trailing whitespace")
                    if any(char in path for char in _INI_FORBIDDEN):
                        _fail("INI-unsafe character in model asset path")
    return blockers


def check_model_assets(normalized):
    models = normalized["models_by_id"]
    blockers = []
    for record in normalized["services"]:
        if record["component"] == "llama_cpp":
            for model_id in record["models"]:
                names = {entry["name"] for entry in models[model_id]["files"]}
                expected = (
                    {"weights", "projector"}
                    if models[model_id]["kind"] == "vision"
                    else {"weights"}
                )
                if names != expected:
                    blockers.append(f"unsupported model asset set: {model_id}")
        elif record["component"] == "localai":
            from .localai_config import ASSET_NAMES

            for model_id in record["models"]:
                model = models[model_id]
                expected = set(ASSET_NAMES[model["kind"]])
                names = {entry["name"] for entry in model["files"]}
                if names != expected:
                    blockers.append(
                        f"localai model requires {sorted(expected)} assets: " + model_id
                    )
        elif record["component"] == "stable_diffusion_cpp":
            if len(record["models"]) != 1:
                blockers.append(
                    "image service requires exactly one image model: " + record["id"]
                )
                continue
            model = models[record["models"][0]]
            if model["api_name"] != "sd-cpp-local":
                blockers.append(
                    "image service requires api_name sd-cpp-local: " + record["id"]
                )
            if {entry["name"] for entry in model["files"]} != {
                "diffusion",
                "vae",
                "text_encoder",
            }:
                blockers.append(
                    "image model requires diffusion/vae/text_encoder"
                    f" assets: {record['id']}"
                )
    return blockers
