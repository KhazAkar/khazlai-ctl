import hashlib
import json
import os
from contextlib import ExitStack
from copy import deepcopy

from . import generation_archive as archive
from .generation import generate_stack
from .generation_checks import _utf8
from .stack_schema import _fail, _path

ARCHIVE_LIMITATIONS = [
    "The staged archive is inert metadata, not runnable units; nothing is registered or activated.",
    "Default verification reads only archive contents addressed by the supplied setup; payloads, secrets and models are not opened.",
    "Permissions, SELinux labels, unit registration, backend CLI compatibility, containers, models and GPU readiness remain unqualified.",
    "The current renderer must regenerate the same expected bytes; older archives are not forward-compatible evidence.",
    "Archive files are private to the caller, not immutable against the owning user or a hostile root.",
    "The files index lists planned logical paths, not proof that promotion completed.",
]

_NATIVE_FAILURES = (OSError, ValueError, TypeError, RuntimeError, archive.ArchiveError)


def _expected_manifest(bundle):
    record = {
        "schema_version": 1,
        "kind": "staged_ai_configuration",
        "store_root": bundle["store_root"],
        "generation_id": bundle["generation_id"],
        "resolved_setup": bundle["resolved_setup"],
        "files": [
            {
                "path": entry["path"],
                "sha256": entry["sha256"],
                "mode": entry["mode"],
            }
            for entry in bundle["files"]
        ],
    }
    content = (
        json.dumps(
            record,
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    return content, hashlib.sha256(content).hexdigest()


def _overlap(a, b):
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _reference_paths(normalized):
    paths = []
    for model in normalized["models_by_id"].values():
        paths.extend(entry["path"] for entry in model["files"])
    for record in normalized["services"]:
        paths.extend(record["environment_files"])
        if record["component"] in ("llama_cpp", "stable_diffusion_cpp"):
            paths.append(record["payload"]["executable"])
            paths.append(record["payload"]["artifact_manifest"])
            paths.extend(record["settings"]["library_path"])
    return paths


def _check_overlap(stage_dir, store_root, references):
    if _overlap(stage_dir, store_root):
        _fail("stage_dir overlaps store_root")
    for path in references:
        if _overlap(stage_dir, path):
            _fail("stage_dir overlaps a declared reference path")


def _normalized_setup(bundle):
    setup = bundle["resolved_setup"]
    return {
        "models_by_id": {m["id"]: m for m in setup["models"]},
        "services": setup["services"],
    }


def _files_index(stage_dir, bundle):
    return [
        {
            "path": entry["path"],
            "blob": stage_dir + "/blobs/" + entry["sha256"],
            "sha256": entry["sha256"],
            "mode": entry["mode"],
        }
        for entry in bundle["files"]
    ]


def _report(operation, store_root, stage_dir, bundle, execute, manifest_sha):
    generation_id = bundle["generation_id"]
    if bundle["status"] == "generated_unverified":
        index = _files_index(stage_dir, bundle)
    else:
        manifest_sha = None
        index = []
    blockers = list(bundle["blockers"])
    limitations = list(bundle["limitations"])
    report = {
        "schema_version": 1,
        "operation": operation,
        "status": "pending",
        "stage_dir": stage_dir,
        "store_root": store_root,
        "generation_id": generation_id,
        "expected_manifest_sha256": manifest_sha,
        "execute": execute,
        "stage_created": False,
        "writes_files": False,
        "configuration_verified": False,
        "native_artifacts_checked": False,
        "native_artifacts_verified": False,
        "native_verification": [],
        "files": index,
        "errors": [],
        "runtime_verified": False,
        "payloads_verified": False,
        "deployment_ready": False,
        "promotes": False,
        "blockers": blockers,
        "limitations": deepcopy(ARCHIVE_LIMITATIONS) + limitations,
    }
    return report


def _stage_paths(stage_dir):
    parent, _, leaf = stage_dir.rpartition("/")
    return parent or "/", leaf


def _leaf_available(parent_fd, leaf):
    try:
        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _precondition_error(report, path, message):
    report["status"] = "blocked"
    report["errors"].append({"path": path, "message": message})
    return report


def _fail_report(report, path, message):
    report["status"] = "failed"
    report["errors"].append({"path": path, "message": message})
    return report


def _blobs(bundle):
    blobs = {}
    for entry in bundle["files"]:
        content = entry["content"].encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()
        if digest != entry["sha256"]:
            raise ValueError("generated file hash mismatch")
        blobs[digest] = content
    return blobs


def _verify_archive(stage_dir, manifest_bytes, blobs):
    identities = set()
    root_fd = archive.open_dir(stage_dir)
    try:
        root_fp = archive.fingerprint(os.fstat(root_fd))
        identities.add((root_fp[0], root_fp[1]))
        archive.check_dir(root_fd, "stage root")
        archive.check_names(root_fd, {"blobs", "manifest.json"}, "stage root")
        blobs_fp_entry = os.stat("blobs", dir_fd=root_fd, follow_symlinks=False)
        blobs_fp = archive.fingerprint(blobs_fp_entry)
        blobs_fd = os.open("blobs", archive._DIR_FLAGS, dir_fd=root_fd)
        try:
            blobs_open_fp = archive.fingerprint(os.fstat(blobs_fd))
            if blobs_open_fp != blobs_fp:
                raise archive.ArchiveError("blobs changed during open")
            archive.check_dir(blobs_fd, "blobs")
            archive.check_names(blobs_fd, set(blobs), "blobs")
            content, manifest_fp = archive.read_blob(
                root_fd, "manifest.json", len(manifest_bytes)
            )
            if content != manifest_bytes:
                raise archive.ArchiveError("manifest.json content mismatch")
            identities.add((manifest_fp[0], manifest_fp[1]))
            blob_fps = []
            for sha, expected in sorted(blobs.items()):
                content, fp = archive.read_blob(blobs_fd, sha, len(expected))
                if content != expected:
                    raise archive.ArchiveError(f"blob {sha} content mismatch")
                blob_fps.append((sha, fp))
                identities.add((fp[0], fp[1]))
            for sha, fp in blob_fps:
                archive.restat(blobs_fd, sha, fp)
            archive.check_names(blobs_fd, set(blobs), "blobs")
            archive.check_names(root_fd, {"blobs", "manifest.json"}, "stage root")
            archive.restat(root_fd, "blobs", blobs_fp)
            archive.restat(root_fd, "manifest.json", manifest_fp)
            if archive.fingerprint(os.fstat(blobs_fd)) != blobs_fp:
                raise archive.ArchiveError("blobs dir changed")
            if archive.fingerprint(os.fstat(root_fd)) != root_fp:
                raise archive.ArchiveError("stage root changed")
        finally:
            os.close(blobs_fd)
        again = archive.open_dir(stage_dir)
        try:
            if archive.fingerprint(os.fstat(again)) != root_fp:
                raise archive.ArchiveError("stage root identity changed")
        finally:
            os.close(again)
    finally:
        os.close(root_fd)
    return identities


def _write_archive(stage_dir, manifest_bytes, blobs, report):
    parent, leaf = _stage_paths(stage_dir)
    with archive.managed_dir(parent) as parent_fd:
        os.mkdir(leaf, 0o700, dir_fd=parent_fd)
        report["stage_created"] = True
        report["writes_files"] = True
        root_fd = os.open(leaf, archive._DIR_FLAGS, dir_fd=parent_fd)
        with ExitStack() as stack:
            stack.callback(os.close, root_fd)
            os.fchmod(root_fd, 0o700)
            archive.check_dir(root_fd, "stage root")
            blobs_fd = archive.mkdir_child(root_fd, "blobs")
            stack.callback(os.close, blobs_fd)
            for sha, content in sorted(blobs.items()):
                archive.write_blob(blobs_fd, sha, content)
            os.fsync(blobs_fd)
            archive.write_blob(root_fd, "manifest.json", manifest_bytes)
            os.fsync(root_fd)
            os.fsync(parent_fd)


def _precheck_leaf(report, stage_dir):
    parent, leaf = _stage_paths(stage_dir)
    try:
        with archive.managed_dir(parent) as parent_fd:
            if not _leaf_available(parent_fd, leaf):
                return _precondition_error(
                    report, stage_dir, "stage leaf already exists"
                )
    except FileNotFoundError:
        return _precondition_error(report, parent, "stage parent does not exist")
    except OSError as exc:
        return _precondition_error(report, parent, str(exc))
    return None


def _prepare(setup, store_root, stage_dir, operation, execute):
    bundle = generate_stack(setup, store_root)
    manifest_bytes = None
    manifest_sha = None
    if bundle["status"] == "generated_unverified":
        manifest_bytes, manifest_sha = _expected_manifest(bundle)
    report = _report(
        operation,
        store_root,
        stage_dir,
        bundle,
        execute,
        manifest_sha,
    )
    if manifest_bytes is None:
        report["status"] = "blocked"
        return report, bundle, None, None
    normalized = _normalized_setup(bundle)
    _check_overlap(stage_dir, store_root, _reference_paths(normalized))
    return report, bundle, manifest_bytes, _blobs(bundle)


def stage_generation(
    setup: dict, store_root: str, stage_dir: str, *, execute: bool = False
) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _path(store_root, "store_root")
    _path(stage_dir, "stage_dir")
    _utf8(store_root, "store_root")
    _utf8(stage_dir, "stage_dir")
    report = None
    try:
        report, _bundle, manifest_bytes, blobs = _prepare(
            setup, store_root, stage_dir, "stage_generation", execute
        )
        if report["status"] == "blocked":
            return report
        blocked = _precheck_leaf(report, stage_dir)
        if blocked is not None:
            return blocked
        if not execute:
            report["status"] = "planned"
            return report
        try:
            _write_archive(stage_dir, manifest_bytes, blobs, report)
        except (archive.ArchiveError, OSError) as exc:
            if report["stage_created"]:
                return _fail_report(report, stage_dir, str(exc))
            return _precondition_error(report, stage_dir, str(exc))
        try:
            _verify_archive(stage_dir, manifest_bytes, blobs)
        except _NATIVE_FAILURES as exc:
            return _fail_report(report, stage_dir, str(exc))
        report["status"] = "staged_configuration"
        report["configuration_verified"] = True
        return report
    except KeyboardInterrupt:
        if report is None:
            raise
        report["status"] = "interrupted"
        report["errors"].append({"path": stage_dir, "message": "interrupted"})
        report["configuration_verified"] = False
        return report


def verify_generation(
    setup: dict,
    store_root: str,
    stage_dir: str,
    *,
    verify_native: bool = False,
) -> dict:
    if not isinstance(verify_native, bool):
        raise TypeError("verify_native must be a boolean")
    _path(store_root, "store_root")
    _path(stage_dir, "stage_dir")
    _utf8(store_root, "store_root")
    _utf8(stage_dir, "stage_dir")
    report = None
    try:
        report, bundle, manifest_bytes, blobs = _prepare(
            setup, store_root, stage_dir, "verify_generation", False
        )
        if report["status"] == "blocked":
            return report
        try:
            archive_ids = _verify_archive(stage_dir, manifest_bytes, blobs)
        except _NATIVE_FAILURES as exc:
            return _fail_report(report, stage_dir, str(exc))
        report["configuration_verified"] = True
        report["status"] = "configuration_verified"
        if verify_native:
            from . import generation_native

            report["native_artifacts_checked"] = True
            try:
                report["native_verification"] = (
                    generation_native.verify_native_services(
                        bundle["resolved_setup"],
                        archive_identities=archive_ids,
                        stage_dir=stage_dir,
                    )
                )
            except _NATIVE_FAILURES as exc:
                report["errors"].append({"path": stage_dir, "message": str(exc)})
            try:
                _verify_archive(stage_dir, manifest_bytes, blobs)
            except _NATIVE_FAILURES as exc:
                report["configuration_verified"] = False
                return _fail_report(report, stage_dir, str(exc))
            report["native_artifacts_verified"] = bool(
                report["native_verification"]
            ) and all(
                entry["status"] == "verified" for entry in report["native_verification"]
            )
            report["status"] = (
                "native_artifacts_verified"
                if report["native_artifacts_verified"]
                else "failed"
            )
        return report
    except KeyboardInterrupt:
        if report is None:
            raise
        report["status"] = "interrupted"
        report["errors"].append({"path": stage_dir, "message": "interrupted"})
        report["configuration_verified"] = False
        return report
