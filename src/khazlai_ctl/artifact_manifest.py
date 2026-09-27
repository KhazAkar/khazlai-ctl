import posixpath
import re

TOP_KEYS = {"schema_version", "kind", "entrypoints", "library_path", "files"}
FILE_KEYS = {"path", "sha256"}
SHA256 = re.compile(r"[0-9a-f]{64}")


def _absolute(value):
    return (
        isinstance(value, str)
        and value.startswith("/")
        and value == posixpath.normpath(value)
        and not any(char in value for char in ("\0", "\n", "\r", ":", "$"))
    )


def _check_path(name, value, allow_root=False):
    if not _absolute(value):
        raise ValueError(f"{name} must be an absolute normalized path")
    if not allow_root and value == "/":
        raise ValueError(f"{name} must not be the filesystem root")


def validate_artifact_manifest(manifest):
    if not isinstance(manifest, dict) or set(manifest) != TOP_KEYS:
        raise ValueError("top-level keys mismatch")
    if (
        manifest["schema_version"] != 1
        or not isinstance(manifest["schema_version"], int)
        or isinstance(manifest["schema_version"], bool)
    ):
        raise ValueError("schema_version must be integer 1")
    if manifest["kind"] != "elf_artifact_set":
        raise ValueError("unsupported kind")
    entrypoints = manifest["entrypoints"]
    library_path = manifest["library_path"]
    files = manifest["files"]
    for name, values in (
        ("entrypoints", entrypoints),
        ("library_path", library_path),
        ("files", files),
    ):
        if not isinstance(values, list):
            raise TypeError(f"{name} must be a list")
    for value in entrypoints:
        _check_path("entrypoints", value)
    for value in library_path:
        _check_path("library_path", value, allow_root=True)
    seen = set()
    for record in files:
        if not isinstance(record, dict) or set(record) != FILE_KEYS:
            raise ValueError("files keys mismatch")
        _check_path("files.path", record["path"])
        if record["path"] in seen:
            raise ValueError("duplicate pinned path")
        seen.add(record["path"])
        digest = record["sha256"]
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError("sha256 must be 64 lowercase hex")
    if not entrypoints:
        raise ValueError("entrypoints must be nonempty")
    if len(set(entrypoints)) != len(entrypoints):
        raise ValueError("duplicate entrypoint")
    if len(set(library_path)) != len(library_path):
        raise ValueError("duplicate library_path entry")
    if not files:
        raise ValueError("files must be nonempty")
    pinned = {record["path"] for record in files}
    for entrypoint in entrypoints:
        if entrypoint not in pinned:
            raise ValueError("entrypoint is not pinned in files")
