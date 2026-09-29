import hashlib
import os
import stat

from . import generation_archive as archive
from . import generation_native, generation_stage, host

MODEL_CHUNK = 1 << 20
MAX_QUADLET_ENTRIES = 4096
QUADLET_USERS_ROOT = "/etc/containers/systemd/users"
_NATIVE_COMPONENTS = ("llama_cpp", "stable_diffusion_cpp")


def _role_paths(normalized, *, include_models=True):
    paths = []
    for record in normalized["services"]:
        paths.extend(record["environment_files"])
        if record["component"] in _NATIVE_COMPONENTS:
            paths.append(record["payload"]["executable"])
            paths.append(record["payload"]["artifact_manifest"])
            paths.extend(record["settings"]["library_path"])
    if include_models:
        for model in normalized["models_by_id"].values():
            paths.extend(entry["path"] for entry in model["files"])
    return paths


def _protected_index(bundle, *, include_models=True):
    normalized = generation_stage._normalized_setup(bundle)
    lexical = set(_role_paths(normalized, include_models=include_models))
    canonical = set()
    ids = set()
    for ref in lexical:
        try:
            entry = os.stat(ref, follow_symlinks=False)
        except OSError:
            entry = None
        canonical.add(os.path.normpath(os.path.realpath(ref)))
        if entry is not None:
            ids.add((entry.st_dev, entry.st_ino))
    return lexical, canonical, ids


def _model_files(bundle):
    files = {}
    for model in bundle["resolved_setup"]["models"]:
        for entry in model["files"]:
            existing = files.get(entry["path"])
            if existing is not None and existing != entry["sha256"]:
                raise archive.ArchiveError(f"conflicting pins for {entry['path']}")
            files[entry["path"]] = entry["sha256"]
    return files


def _lstat_nofollow(path):
    return os.stat(path, follow_symlinks=False)


def _stream_model(path, expected_sha, proofs):
    parent, _, leaf = path.rpartition("/")
    dir_fd = archive.open_dir(parent or "/")
    parent_fp = archive.fingerprint(os.fstat(dir_fd))
    try:
        entry = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode):
            raise archive.ArchiveError(f"{path} is not a regular file")
        before = archive.fingerprint(entry)
        fd = os.open(leaf, archive._READ_FLAGS, dir_fd=dir_fd)
        try:
            if archive.fingerprint(os.fstat(fd)) != before:
                raise archive.ArchiveError(f"{path} changed before open")
            digest = hashlib.sha256()
            remaining = entry.st_size
            while remaining > 0:
                chunk = os.read(fd, min(MODEL_CHUNK, remaining))
                if not chunk:
                    raise archive.ArchiveError(f"{path} truncated during read")
                digest.update(chunk)
                remaining -= len(chunk)
            if os.read(fd, 1):
                raise archive.ArchiveError(f"{path} grew during read")
            if digest.hexdigest() != expected_sha:
                raise archive.ArchiveError(f"{path} sha256 mismatch")
            if archive.fingerprint(os.fstat(fd)) != before:
                raise archive.ArchiveError(f"{path} changed during read")
            archive.restat(dir_fd, leaf, before)
        finally:
            os.close(fd)
        if archive.fingerprint(os.fstat(dir_fd)) != parent_fp:
            raise archive.ArchiveError(f"{path} parent changed")
    finally:
        os.close(dir_fd)
    reopened = archive.open_dir(parent or "/")
    try:
        if archive.fingerprint(os.fstat(reopened)) != parent_fp:
            raise archive.ArchiveError(f"{path} parent binding changed")
    finally:
        os.close(reopened)
    proofs.append((path, before))


def _check_env_file(path, proofs):
    parent, _, leaf = path.rpartition("/")
    dir_fd = archive.open_dir(parent or "/")
    try:
        try:
            entry = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise archive.ArchiveError(f"{path} not found") from exc
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(entry.st_mode):
        raise archive.ArchiveError(f"{path} is not a regular file")
    if entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != 0o600:
        raise archive.ArchiveError(f"{path} has wrong owner or mode")
    if not os.access(path, os.R_OK):
        raise archive.ArchiveError(f"{path} is not readable")
    proofs.append((path, archive.fingerprint(entry)))


def check_inputs(bundle, store_root, runtime, env):
    store_abs = os.path.normpath(os.path.realpath(store_root))
    lexical, canonical, protected_ids = _protected_index(bundle, include_models=False)
    models = _model_files(bundle)
    for ref in (
        lexical
        | canonical
        | set(models)
        | {os.path.normpath(os.path.realpath(p)) for p in models}
    ):
        for root in (store_abs, runtime):
            if ref == root or ref.startswith(root + "/") or root.startswith(ref + "/"):
                raise archive.ArchiveError(
                    f"declared input {ref} overlaps store/runtime"
                )
    proofs = []
    for service in bundle["resolved_setup"]["services"]:
        for env_file in service["environment_files"]:
            _check_env_file(env_file, proofs)
    for path in models:
        real = os.path.normpath(os.path.realpath(path))
        if real != os.path.normpath(path):
            raise archive.ArchiveError(f"{path} does not resolve to itself")
        if real in lexical or real in canonical:
            raise archive.ArchiveError(f"{path} aliases a protected input")
    for path, sha in models.items():
        entry = _lstat_nofollow(path)
        if (entry.st_dev, entry.st_ino) in protected_ids:
            raise archive.ArchiveError(f"{path} aliases a protected input")
        _stream_model(path, sha, proofs)
    for record in bundle["resolved_setup"]["services"]:
        if record["component"] not in _NATIVE_COMPONENTS:
            continue
        executable = record["payload"]["executable"]
        entry = _lstat_nofollow(executable)
        if not stat.S_ISREG(entry.st_mode) or not os.access(executable, os.X_OK):
            raise archive.ArchiveError(
                f"{executable} is not an executable regular file"
            )
        proofs.append((executable, archive.fingerprint(entry)))
        manifest = record["payload"]["artifact_manifest"]
        try:
            proofs.append((manifest, archive.fingerprint(_lstat_nofollow(manifest))))
        except FileNotFoundError as exc:
            raise archive.ArchiveError(f"{manifest} not found") from exc
    native_reports = generation_native.verify_native_services(
        bundle["resolved_setup"],
        archive_identities=set(),
        stage_dir=store_root,
    )
    for native in native_reports:
        if native["status"] != "verified":
            raise archive.ArchiveError(
                f"native verification failed: {native.get('service')}"
            )
    for service in bundle["services"]:
        if service["component"] not in ("bifrost", "localai", "valkey"):
            continue
        record = next(
            r for r in bundle["resolved_setup"]["services"] if r["id"] == service["id"]
        )
        image = record["payload"]["image"]
        if image not in host.image_digests(image, env):
            raise archive.ArchiveError(f"pinned image digest not cached: {image}")
    for path, expected_fp in proofs:
        entry = _lstat_nofollow(path)
        if archive.fingerprint(entry) != expected_fp:
            raise archive.ArchiveError(f"{path} changed during checks")


def _quadlet_roots(runtime, home):
    return [
        f"{runtime}/containers/systemd",
        f"{home}/.config/containers/systemd",
        f"{QUADLET_USERS_ROOT}/{os.geteuid()}",
        QUADLET_USERS_ROOT,
    ]


def _quadlet_prefixes(container_name):
    base = container_name.removesuffix(".container")
    prefixes = {container_name + ".d", "container.d"}
    for i, ch in enumerate(base):
        if ch == "-":
            prefixes.add(base[: i + 1] + ".container.d")
    return prefixes


def _walk_quadlet_dir(root, prefixes, budget, *, users_root=False):
    hits = []
    stack = [root]
    seen = set()
    while stack:
        current = stack.pop()
        try:
            entry = os.stat(current)
        except FileNotFoundError:
            continue
        dev_ino = (entry.st_dev, entry.st_ino)
        if dev_ino in seen:
            continue
        seen.add(dev_ino)
        if not stat.S_ISDIR(entry.st_mode):
            continue
        try:
            with os.scandir(current) as scan:
                for item in scan:
                    budget[0] -= 1
                    if budget[0] <= 0:
                        raise archive.ArchiveError("quadlet root exceeds entry budget")
                    if (
                        users_root
                        and current == QUADLET_USERS_ROOT
                        and item.name.isdigit()
                        and int(item.name) != os.geteuid()
                    ):
                        continue
                    if item.name in prefixes:
                        hits.append(item.path)
                    if item.is_dir():
                        stack.append(item.path)
        except PermissionError as exc:
            raise archive.ArchiveError(f"quadlet root {current} unreadable") from exc
    return hits


def check_quadlet_conflicts(runtime, home, container_name):
    managed_link = os.path.join(runtime, "containers", "systemd", container_name)
    prefixes = _quadlet_prefixes(container_name)
    names = prefixes | {container_name}
    budget = [MAX_QUADLET_ENTRIES]
    for root in _quadlet_roots(runtime, home):
        try:
            os.stat(root, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (
            root.startswith("/etc/containers/systemd/users/")
            and os.path.basename(root).isdigit()
            and int(os.path.basename(root)) != os.geteuid()
        ):
            continue
        for hit in _walk_quadlet_dir(
            root,
            names,
            budget,
            users_root=(os.path.normpath(root) == os.path.normpath(QUADLET_USERS_ROOT)),
        ):
            if os.path.normpath(hit) == os.path.normpath(managed_link):
                continue
            raise archive.ArchiveError(f"foreign quadlet material: {hit}")
