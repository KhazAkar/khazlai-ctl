import hashlib
import json
import os
import tomllib

from . import generation_archive as archive

_MAX_MANIFEST = 4 * 1024 * 1024
_NATIVE = {"llama_cpp", "stable_diffusion_cpp"}


def _canonical(path):
    return os.path.normpath(path)


def _protected_index(resolved_setup, stage_dir):
    declared = []
    for model in resolved_setup["models"]:
        declared.extend(entry["path"] for entry in model["files"])
    for record in resolved_setup["services"]:
        declared.extend(record["environment_files"])
    lexical = {_canonical(path) for path in declared}
    canonical = {os.path.realpath(path) for path in declared}
    identities = set()
    for path in declared:
        try:
            entry = os.stat(path, follow_symlinks=True)
        except FileNotFoundError:
            continue
        identities.add((entry.st_dev, entry.st_ino))
    return lexical, canonical, identities, os.path.realpath(stage_dir)


def _protected(path, lexical, canonical, identities, stage_root):
    if _canonical(path) in lexical:
        return True
    real = os.path.realpath(path)
    if real in canonical:
        return True
    if real == stage_root or real.startswith(stage_root + "/"):
        return True
    try:
        entry = os.stat(path, follow_symlinks=True)
    except FileNotFoundError:
        return False
    return (entry.st_dev, entry.st_ino) in identities


def _manifest_bytes(path):
    parent, _, name = path.rpartition("/")
    parent = parent or "/"
    dir_fd = archive.open_dir(parent)
    try:
        parent_fp = archive.fingerprint(os.fstat(dir_fd))
        data, _ = archive.read_regular(dir_fd, name, max_size=_MAX_MANIFEST)
        if archive.fingerprint(os.fstat(dir_fd)) != parent_fp:
            raise archive.ArchiveError("manifest parent directory changed during read")
    finally:
        os.close(dir_fd)
    if archive.dir_identity(parent) != parent_fp:
        raise archive.ArchiveError("manifest parent directory changed identity")
    return data


def _verify_one(
    record,
    result,
    resolved_setup,
    stage_dir,
    archive_ids,
):
    lexical, canonical, identities, stage_root = _protected_index(
        resolved_setup, stage_dir
    )
    identities.update(archive_ids)
    manifest_path = record["payload"]["artifact_manifest"]
    if not manifest_path.endswith((".json", ".toml")):
        result["errors"].append("artifact manifest is not JSON or TOML")
        return
    if _protected(manifest_path, lexical, canonical, identities, stage_root):
        result["errors"].append("manifest path aliases a protected reference")
        return
    raw = _manifest_bytes(manifest_path)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != record["payload"]["artifact_manifest_sha256"]:
        result["errors"].append("artifact manifest sha256 mismatch")
        return
    result["manifest_sha256_verified"] = True
    if manifest_path.endswith(".json"):
        manifest = json.loads(raw.decode("utf-8"))
    else:
        manifest = tomllib.loads(raw.decode("utf-8"))
    from .artifact_manifest import validate_artifact_manifest

    validate_artifact_manifest(manifest)
    if record["payload"]["executable"] not in manifest["entrypoints"]:
        result["errors"].append("service executable is not a manifest entrypoint")
        return
    if manifest["library_path"] != record["settings"]["library_path"]:
        result["errors"].append("manifest library_path does not match settings")
        return
    result["manifest_binding_verified"] = True
    for entry_file in manifest["files"]:
        if _protected(
            entry_file["path"],
            lexical,
            canonical,
            identities,
            stage_root,
        ):
            result["errors"].append("manifest file aliases a protected reference")
            return
    from . import artifacts

    verification = artifacts.verify_artifacts(manifest)
    result["artifact_verification"] = verification
    if verification["status"] != "verified":
        result["errors"].append("artifact verification failed")
        return
    lexical, canonical, identities, stage_root = _protected_index(
        resolved_setup, stage_dir
    )
    identities |= set(archive_ids)
    if _protected(manifest_path, lexical, canonical, identities, stage_root):
        result["errors"].append("manifest path became a protected reference")
        return
    again = _manifest_bytes(manifest_path)
    if hashlib.sha256(again).hexdigest() != digest:
        result["errors"].append("artifact manifest changed during verification")
        return
    result["status"] = "verified"


def verify_native_services(
    resolved_setup: dict, *, archive_identities: set, stage_dir: str
) -> list:
    reports = []
    for record in sorted(resolved_setup["services"], key=lambda item: item["id"]):
        if record["component"] not in _NATIVE:
            continue
        result = {
            "service": record["id"],
            "status": "failed",
            "manifest_sha256_verified": False,
            "manifest_binding_verified": False,
            "artifact_verification": None,
            "errors": [],
        }
        try:
            _verify_one(
                record,
                result,
                resolved_setup,
                stage_dir,
                archive_identities,
            )
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            archive.ArchiveError,
        ) as exc:
            result["status"] = "failed"
            result["errors"].append(str(exc))
        reports.append(result)
    return reports
